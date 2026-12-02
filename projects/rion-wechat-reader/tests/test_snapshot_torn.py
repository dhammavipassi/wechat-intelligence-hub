"""Snapshot 隔离与撕裂重拍测试：
1. 仅克隆/复制 .db + 可选 -wal，绝不触碰或复制 -shm；
2. macOS APFS clonefile(2) 可读出未 checkpoint 的 WAL 行，且 EXDEV/ENOTSUP 回退 shutil.copy2；
3. (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns) + 32 字节 WAL 头捕获固定大小 WAL 回绕；
4. 撕裂耗尽重试后必须抛出 ReaderError(code='snapshot_torn') 并清理临时目录，绝不静默返回撕裂副本。
"""

import ctypes
import errno
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rion_wechat_reader as reader


class TornSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "message_2.db"
        self.db.write_bytes(b"sqlite-page-1")
        self.wal = Path(str(self.db) + "-wal")
        self.wal.write_bytes(b"W" * 32 + b"wal-bytes")
        self.shm = Path(str(self.db) + "-shm")
        self.shm.write_bytes(b"shm-bytes")

    def tearDown(self):
        self.temp.cleanup()

    def test_snapshot_never_copies_shm_and_uses_clonefile_on_macos(self):
        shm_before = self.shm.stat()
        clone_calls: list[bool] = []
        real_clone = reader._clone_or_copy

        def spy_clone(src: Path, dst: Path) -> bool:
            self.assertFalse(src.name.endswith("-shm"), "must never clone/copy -shm")
            used_clone = real_clone(src, dst)
            clone_calls.append(used_clone)
            return used_clone

        snap_dir: Path | None = None
        with mock.patch.object(reader, "_clone_or_copy", side_effect=spy_clone):
            with reader.Snapshot(self.db) as snap:
                snap_dir = snap.parent
                self.assertTrue(snap.is_file())
                self.assertNotEqual(snap.stat().st_ino, self.db.stat().st_ino)
                self.assertTrue(Path(str(snap) + "-wal").is_file())
                self.assertFalse(Path(str(snap) + "-shm").exists(), "snapshot must not contain copied -shm")

        self.assertIsNotNone(snap_dir)
        self.assertFalse(snap_dir.exists())
        if sys.platform == "darwin":
            self.assertEqual(clone_calls, [True, True])
        shm_after = self.shm.stat()
        self.assertEqual(
            (shm_before.st_ino, shm_before.st_size, shm_before.st_mtime_ns, shm_before.st_ctime_ns),
            (shm_after.st_ino, shm_after.st_size, shm_after.st_mtime_ns, shm_after.st_ctime_ns),
        )

    def test_clonefile_snapshot_reads_uncheckpointed_wal_without_shm(self):
        live_db = self.root / "live_wal.db"
        writer = sqlite3.connect(live_db)
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("CREATE TABLE msgs (id INTEGER PRIMARY KEY, body TEXT)")
            writer.execute("INSERT INTO msgs VALUES (1, 'checkpointed')")
            writer.commit()
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            writer.execute("INSERT INTO msgs VALUES (2, 'uncheckpointed-wal-row')")
            writer.commit()

            src_wal = Path(str(live_db) + "-wal")
            src_shm = Path(str(live_db) + "-shm")
            self.assertTrue(src_wal.is_file() and src_wal.stat().st_size > 0)
            self.assertTrue(src_shm.is_file())
            shm_before = src_shm.stat()

            with reader.Snapshot(live_db) as snap:
                self.assertFalse(Path(str(snap) + "-shm").exists())
                ro = sqlite3.connect(snap.resolve().as_uri() + "?mode=ro", uri=True)
                try:
                    rows = ro.execute("SELECT id, body FROM msgs ORDER BY id").fetchall()
                finally:
                    ro.close()
                self.assertEqual(rows, [(1, "checkpointed"), (2, "uncheckpointed-wal-row")])

            shm_after = src_shm.stat()
            self.assertEqual(
                (shm_before.st_ino, shm_before.st_size, shm_before.st_mtime_ns, shm_before.st_ctime_ns),
                (shm_after.st_ino, shm_after.st_size, shm_after.st_mtime_ns, shm_after.st_ctime_ns),
            )
        finally:
            writer.close()

    def test_clonefile_falls_back_to_copy2_only_on_exdev_and_enotsup(self):
        for fallback_errno in (errno.EXDEV, errno.ENOTSUP):
            def fake_clone(_src, _dst, _flags, _err=fallback_errno):
                ctypes.set_errno(_err)
                return -1

            dst = self.root / f"copy_{fallback_errno}.db"
            with mock.patch.object(reader, "_darwin_clonefile", return_value=fake_clone):
                with mock.patch.object(reader.sys, "platform", "darwin"):
                    used_clone = reader._clone_or_copy(self.db, dst)
            self.assertFalse(used_clone)
            self.assertEqual(dst.read_bytes(), self.db.read_bytes())

    def test_consistent_sources_take_snapshot_once(self):
        calls: list[int] = []

        def collect(snapshot_self, target_dir):
            calls.append(1)
            shutil.copy2(self.db, Path(target_dir) / self.db.name)
            shutil.copy2(self.wal, Path(target_dir) / self.wal.name)
            return Path(target_dir) / snapshot_self.source.name

        with mock.patch.object(reader.Snapshot, "_collect", autospec=True, side_effect=collect):
            with reader.Snapshot(self.db) as snap:
                self.assertTrue(snap.exists())
        self.assertEqual(len(calls), 1)

    def test_torn_first_copy_is_recaptured(self):
        calls: list[int] = []

        def collect(snapshot_self, target_dir):
            calls.append(1)
            target_dir = Path(target_dir)
            shutil.copy2(self.db, target_dir / self.db.name)
            if len(calls) == 1:
                # 首拍撕裂：-wal 落地后源被微信继续写入 → 快照 -wal 指纹落后
                (target_dir / self.wal.name).write_bytes(b"partial")
                os.utime(target_dir / self.wal.name, (0, 0))
            else:
                shutil.copy2(self.wal, target_dir / self.wal.name)
            return target_dir / snapshot_self.source.name

        with mock.patch.object(reader.Snapshot, "_collect", autospec=True, side_effect=collect):
            with mock.patch.object(reader.time, "sleep"):
                with reader.Snapshot(self.db) as snap:
                    self.assertTrue(snap.exists())
        self.assertEqual(len(calls), 2, "撕裂后应整组重拍一次")

    def test_fixed_size_wal_32byte_header_wraparound_triggers_retry(self):
        """4MB 固定大小 WAL 回绕时 size 与 mtime 可相同，但前 32 字节头变化必须被检出并重拍。"""
        initial = b"A" * 32 + b"X" * 64
        wrapped = b"B" * 32 + b"X" * 64
        self.wal.write_bytes(initial)
        orig_st = self.wal.stat()

        calls: list[int] = []
        real_collect = reader.Snapshot._collect

        def mutating_collect(snapshot_self, target_dir):
            calls.append(1)
            target = real_collect(snapshot_self, target_dir)
            if len(calls) == 1:
                self.wal.write_bytes(wrapped)
                os.utime(self.wal, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            return target

        with mock.patch.object(reader.Snapshot, "_collect", autospec=True, side_effect=mutating_collect):
            with mock.patch.object(reader.time, "sleep"):
                with reader.Snapshot(self.db, max_retries=3) as snap:
                    self.assertEqual(Path(str(snap) + "-wal").read_bytes(), wrapped)
        self.assertEqual(len(calls), 2)

    def test_endlessly_torn_raises_reader_error_and_cleans_temp(self):
        calls: list[int] = []
        seen_temp_dirs: list[Path] = []

        def collect(snapshot_self, target_dir):
            calls.append(1)
            target_dir = Path(target_dir)
            seen_temp_dirs.append(target_dir)
            shutil.copy2(self.db, target_dir / self.db.name)
            (target_dir / self.wal.name).write_bytes(b"stale")
            os.utime(target_dir / self.wal.name, (0, 0))
            return target_dir / snapshot_self.source.name

        with mock.patch.object(reader.Snapshot, "_collect", autospec=True, side_effect=collect):
            with mock.patch.object(reader.time, "sleep") as sleep_mock:
                with self.assertRaises(reader.ReaderError) as ctx:
                    with reader.Snapshot(self.db, max_retries=5):
                        self.fail("must never yield a torn snapshot")
        self.assertEqual(ctx.exception.code, "snapshot_torn")
        self.assertEqual(len(calls), 5)
        self.assertEqual(sleep_mock.call_count, 4)
        self.assertTrue(seen_temp_dirs)
        self.assertTrue(all(not d.exists() for d in seen_temp_dirs))

    def test_absent_wal_is_consistent(self):
        self.wal.unlink()
        self.shm.unlink()
        calls: list[int] = []

        def collect(snapshot_self, target_dir):
            calls.append(1)
            shutil.copy2(self.db, Path(target_dir) / self.db.name)
            return Path(target_dir) / snapshot_self.source.name

        with mock.patch.object(reader.Snapshot, "_collect", autospec=True, side_effect=collect):
            with reader.Snapshot(self.db):
                pass
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
