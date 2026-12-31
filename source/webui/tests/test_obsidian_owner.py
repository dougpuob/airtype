"""Server-mode Obsidian saves inherit the vault root's owner."""

from contextlib import ExitStack
from datetime import datetime
import errno
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from app import clip_requests, obsidian_exports, obsidian_server


class _Stat:
    def __init__(self, info, owner):
        self._info = info
        self.st_uid, self.st_gid = owner

    def __getattr__(self, name):
        return getattr(self._info, name)


class ObsidianOwnerTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.stack.enter_context(mock.patch.object(clip_requests, "_directory", clip_requests._directory))
        self.stack.enter_context(mock.patch.object(obsidian_exports, "_directory", obsidian_exports._directory))
        clip_requests.configure(str(self.root / "data"))
        obsidian_exports.configure(str(self.root / "data"))
        self.owners = {self.root: (1000, 1001), self.vault: (1000, 1001)}
        self.euid = 0
        self.failure = None

        real_stat = os.stat
        real_lstat = os.lstat
        real_path_stat = Path.stat

        def simulated(path, info):
            if isinstance(path, int):
                return info
            p = Path(os.fspath(path))
            if p == self.root or self.root in p.parents:
                return _Stat(info, self.owners.get(p, (0, 0)))
            return info

        def fake_chown(path, uid, gid, **kwargs):
            if self.failure:
                raise self.failure
            self.owners[Path(path)] = (uid, gid)

        self.stack.enter_context(mock.patch.object(os, "stat", side_effect=lambda p, *a, **k: simulated(p, real_stat(p, *a, **k))))
        self.stack.enter_context(mock.patch.object(Path, "stat", autospec=True,
            side_effect=lambda self_, **k: simulated(self_, real_path_stat(self_, **k))))
        self.stack.enter_context(mock.patch.object(os, "lstat", side_effect=lambda p, *a, **k: simulated(p, real_lstat(p, *a, **k))))
        self.stack.enter_context(mock.patch.object(os, "geteuid", side_effect=lambda: self.euid, create=True))
        self.chown = self.stack.enter_context(mock.patch.object(os, "chown", side_effect=fake_chown))
        self.log = self.stack.enter_context(mock.patch.object(obsidian_server, "append_service_log"))

    def settings(self, path=None):
        return {"save_mode": "server", "server_vault_path": str(path or self.vault)}

    def changed(self):
        return [Path(call.args[0]) for call in self.chown.call_args_list]

    def assert_vault_owner(self, path):
        self.chown.assert_any_call(path, 1000, 1001, follow_symlinks=False)

    def test_root_chowns_new_directory_and_file(self):
        # Existing parent directories supply the owner of a newly created vault folder.
        new = self.vault / "New"
        result = obsidian_server.save_draft(self.settings(new), "2026-12-29 T2320 One", "# One\n")
        note = Path(result["saved_files"][0]["path"])
        self.assertEqual(self.changed(), [new, note])
        self.assert_vault_owner(new)
        self.assert_vault_owner(note)
        self.assertEqual(note.read_text(), "# One\n")

    def test_existing_directories_and_reused_notes_are_not_chowned(self):
        existing = self.vault / "2026-12-29 T2320 Existing.md"
        existing.write_text("# Existing\n")
        self.owners[existing] = (0, 0)

        reused = obsidian_server.save_draft(self.settings(), "2026-12-29 T2320 Existing", "# Existing\n")
        self.assertTrue(reused["saved_files"][0]["reused"])
        self.chown.assert_not_called()

        request_id = clip_requests.create(kind="article", source="https://example.com/a", now=datetime.now().astimezone())
        request_id = request_id["id"]
        clip_requests.update(request_id, status="completed", note="# New\n", note_title="2026-12-29 T2321 New", title="New", published=True)
        result = obsidian_server.save_all(self.settings(), ids=[request_id])
        self.assertTrue(result["ok"], result)
        note = Path(result["saved_files"][0]["path"])
        self.assertEqual(self.changed(), [note])
        self.assert_vault_owner(note)
        self.assertEqual(self.owners[existing], (0, 0))

        self.assertEqual(stat.S_IMODE(note.stat().st_mode), 0o600)

    def test_same_owner_does_nothing(self):
        self.owners[self.vault] = (0, 0)
        obsidian_server.save_draft(self.settings(), "2026-12-29 T2320 Same", "# Same\n")
        self.chown.assert_not_called()

    def test_non_root_does_nothing(self):
        self.euid = 501
        new = self.vault / "New"
        result = obsidian_server.save_draft(self.settings(new), "2026-12-29 T2320 User", "# User\n")
        self.chown.assert_not_called()
        self.assertTrue(Path(result["saved_files"][0]["path"]).is_file())

    def test_chown_failure_only_logs_warning(self):
        self.failure = PermissionError(errno.EPERM, "Operation not permitted")
        result = obsidian_server.save_draft(self.settings(), "2026-12-29 T2320 Fail", "# Still saved\n")
        note = Path(result["saved_files"][0]["path"])
        self.assertEqual(note.read_text(), "# Still saved\n")

        new = obsidian_server.prepare_directory(str(self.vault / "New"))
        self.assertTrue(new.is_dir())
        self.assertEqual(self.changed(), [note, new])
        self.assertEqual(self.log.call_count, 2)
        for call in self.log.call_args_list:
            self.assertIn("WARNING", call.args[1])
            self.assertIn("Operation not permitted", call.args[1])


class ObsidianPermissionTests(unittest.TestCase):
    def setUp(self):
        if os.geteuid() == 0:
            self.skipTest("Run this permission test as a non-root user")
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()

    def mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)

    def settings(self, path):
        return {"save_mode": "server", "server_vault_path": str(path)}

    def test_new_note_and_directory_permissions_ignore_umask(self):
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        for mask in (0o000, 0o022, 0o077, 0o777):
            with self.subTest(umask=oct(mask)):
                os.umask(mask)
                new = self.root / f"vault-{mask:o}"
                result = obsidian_server.save_draft(self.settings(new), "2026-12-29 T2320 New", "# New\n")
                note = Path(result["saved_files"][0]["path"])
                self.assertEqual(self.mode(new), 0o700)
                self.assertEqual(self.mode(note), 0o600)
                self.assertEqual(note.read_text(), "# New\n")
                self.assertEqual(new.stat().st_uid, os.geteuid())
                self.assertEqual(note.stat().st_uid, os.geteuid())

    def test_existing_entries_and_reused_notes_keep_permissions(self):
        vault = self.root / "vault"
        vault.mkdir()
        vault.chmod(0o755)
        existing = vault / "2026-12-29 T2320 Existing.md"
        existing.write_text("# Existing\n")
        existing.chmod(0o644)
        other = vault / "other.md"
        other.write_text("# Other\n")
        other.chmod(0o640)

        reused = obsidian_server.save_draft(self.settings(vault), "2026-12-29 T2320 Existing", "# Existing\n")
        self.assertTrue(reused["saved_files"][0]["reused"])
        self.assertEqual(Path(reused["saved_files"][0]["path"]), existing)

        different = obsidian_server.save_draft(self.settings(vault), "2026-12-29 T2320 Existing", "# Different\n")
        self.assertFalse(different["saved_files"][0]["reused"])
        self.assertEqual(self.mode(Path(different["saved_files"][0]["path"])), 0o600)
        obsidian_server.prepare_directory(str(vault))

        self.assertEqual(self.mode(vault), 0o755)
        self.assertEqual(self.mode(existing), 0o644)
        self.assertEqual(self.mode(other), 0o640)
        self.assertEqual(existing.read_text(), "# Existing\n")


if __name__ == "__main__":
    unittest.main()
