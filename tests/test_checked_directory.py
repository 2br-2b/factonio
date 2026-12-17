"""The Harness's shared checked directory open (`harness.checked_directory`): the `owned_dir` decision and the
`open_checked_dir` descriptor lifecycle both private stores (failure logs, throwaway checkout roots) go through."""

from __future__ import annotations

import errno
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests._env import isolated_hermes_home

from factonio.harness import checked_directory as cd

_ERR = "rejected by policy"


def _stat(mode: int, uid: int | None = None, dev: int = 1, ino: int = 2) -> os.stat_result:
    """A synthetic ``stat`` result: (mode, ino, dev, nlink, uid, gid, size, atime, mtime, ctime)."""
    return os.stat_result((mode, ino, dev, 1, os.getuid() if uid is None else uid, 0, 0, 0, 0, 0))


class TestOwnedDir(unittest.TestCase):
    """The pure decision on ``stat`` metadata."""

    def test_accepts_an_owned_directory_meeting_every_requirement(self):
        st = _stat(stat.S_IFDIR | 0o755)
        self.assertTrue(cd.owned_dir(st, 0o022, None))
        self.assertTrue(cd.owned_dir(st, 0o022, (1, 2), 0o700))
        self.assertTrue(cd.owned_dir(_stat(stat.S_IFDIR | 0o500), 0, None))

    def test_rejects_each_unmet_requirement(self):
        cases = {
            "not a directory": (_stat(stat.S_IFREG | 0o700), 0, None, 0),
            "symlink": (_stat(stat.S_IFLNK | 0o700), 0, None, 0),
            "foreign uid": (_stat(stat.S_IFDIR | 0o700, uid=os.getuid() + 1), 0, None, 0),
            "forbidden bit": (_stat(stat.S_IFDIR | 0o750), 0o077, None, 0),
            "missing required bit": (_stat(stat.S_IFDIR | 0o500), 0, None, 0o700),
            "identity mismatch (inode)": (_stat(stat.S_IFDIR | 0o700), 0, (1, 3), 0),
            "identity mismatch (device)": (_stat(stat.S_IFDIR | 0o700), 0, (9, 2), 0),
        }
        for label, (st, forbidden, ident, need) in cases.items():
            with self.subTest(label):
                self.assertFalse(cd.owned_dir(st, forbidden, ident, need))


class TestOpenCheckedDir(unittest.TestCase):
    """One ``O_NOFOLLOW`` open, the decision on that descriptor's ``fstat``, and descriptor ownership."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="factonio-checked-dir-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dir = self.root / "d"
        self.dir.mkdir(mode=0o700)
        self.dir.chmod(0o700)

    def _open(self, name: str | Path, forbidden: int = 0o077, ident: cd.Ident | None = None, need: int = 0,
              parent: int | None = None) -> int:
        fd = cd.open_checked_dir(parent, name, forbidden, ident, need, _ERR)
        self.addCleanup(os.close, fd)
        return fd

    def _ident(self, path: Path) -> cd.Ident:
        st = os.lstat(path)
        return st.st_dev, st.st_ino

    def test_success_returns_the_live_descriptor_of_that_directory(self):
        fd = self._open(self.dir)
        held = os.fstat(fd)
        self.assertEqual((held.st_dev, held.st_ino), self._ident(self.dir))
        self.assertFalse(os.get_inheritable(fd), "opened close-on-exec")
        self.assertIn("d", os.listdir(self.root))
        self.assertEqual(os.listdir(fd), [])

    def test_success_with_a_matching_identity_and_relative_to_a_parent(self):
        parent = self._open(self.root, forbidden=0)
        fd = self._open("d", ident=self._ident(self.dir), need=0o700, parent=parent)
        self.assertEqual((os.fstat(fd).st_dev, os.fstat(fd).st_ino), self._ident(self.dir))

    def test_masks_and_owner_requirements_are_the_callers(self):
        self.dir.chmod(0o755)
        self._open(self.dir, forbidden=0o022, need=0o700)
        with self.assertRaisesRegex(PermissionError, f"^{_ERR}$"):
            self._open(self.dir, forbidden=0o077)
        self.dir.chmod(0o500)
        self.addCleanup(self.dir.chmod, 0o700)
        self._open(self.dir, need=0)
        with self.assertRaisesRegex(PermissionError, f"^{_ERR}$"):
            self._open(self.dir, need=0o700)

    def test_policy_rejections_raise_the_callers_text(self):
        dev, ino = self._ident(self.dir)
        with self.assertRaisesRegex(PermissionError, f"^{_ERR}$"):
            self._open(self.dir, ident=(dev, ino + 1))
        with mock.patch.object(cd.os, "getuid", return_value=os.getuid() + 1), \
                self.assertRaisesRegex(PermissionError, f"^{_ERR}$"):
            self._open(self.dir)

    def test_native_open_errors_propagate_unrelabelled(self):
        (self.root / "file").write_text("x")
        (self.root / "link").symlink_to(self.dir)
        cases = {"file": {errno.ENOTDIR}, "link": {errno.ELOOP, errno.ENOTDIR}, "missing": {errno.ENOENT}}
        for name, codes in cases.items():
            with self.subTest(name), self.assertRaises(OSError) as raised:
                self._open(self.root / name, forbidden=0)
            self.assertNotIsInstance(raised.exception, PermissionError)
            self.assertIn(raised.exception.errno, codes)
            self.assertNotEqual(str(raised.exception), _ERR)

    def test_rejected_opens_close_their_descriptor(self):
        self.dir.chmod(0o750)
        before = _live_fds()
        with self.assertRaisesRegex(PermissionError, f"^{_ERR}$"):
            self._open(self.dir)
        self.assertEqual(_live_fds(), before)

    def test_a_failed_fstat_closes_the_descriptor_and_propagates(self):
        before = _live_fds()
        with mock.patch.object(cd.os, "fstat", side_effect=OSError(errno.EIO, "boom")), \
                self.assertRaises(OSError) as raised:
            self._open(self.dir)
        self.assertEqual(raised.exception.errno, errno.EIO)
        self.assertEqual(_live_fds(), before)


def _live_fds() -> list[str]:
    """Every live descriptor of this process (the listing's own descriptor is opened and closed both times)."""
    return sorted(os.listdir("/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"))


class TestCallerMessages(unittest.TestCase):
    """Each store keeps its own rejection text through the shared open."""

    def test_work_root_component_text(self):
        from factonio.harness import work_root

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp).chmod(0o750)
            with self.assertRaisesRegex(PermissionError,
                                        f"^unusable throwaway checkout slot component: {Path(tmp).name}$"):
                work_root._open_dir_at(None, Path(tmp), 0o077, None)

    def test_failure_log_store_text_and_no_fallback(self):
        from factonio.foundation.vocabulary import FAILURE_LOG_UNAVAILABLE
        from factonio.harness import failure_log

        with isolated_hermes_home():
            store = failure_log.failure_log_dir()
            store.mkdir(parents=True, mode=0o700)
            store.chmod(0o740)
            with self.assertRaisesRegex(PermissionError, "^unusable private failure log directory$"):
                failure_log._open_store()
            self.assertEqual(failure_log.publish_failure_log("0" * 40, []), FAILURE_LOG_UNAVAILABLE)
            self.assertEqual(os.listdir(store), [])
            store.chmod(0o700)
            fd = failure_log._open_store()
            try:
                self.assertEqual(os.fstat(fd).st_ino, os.lstat(store).st_ino)
            finally:
                os.close(fd)

if __name__ == "__main__":
    unittest.main()
