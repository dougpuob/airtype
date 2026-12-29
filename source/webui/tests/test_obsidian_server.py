"""Dual-mode Obsidian saving: Local App handoff and direct server writes."""

from contextlib import ExitStack
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from app import clip_requests, main, obsidian_exports, obsidian_server
from app.config_schema import normalize_app_settings


class ObsidianServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.data = self.root / "data"
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.stack.enter_context(mock.patch.object(clip_requests, "_directory", clip_requests._directory))
        self.stack.enter_context(mock.patch.object(obsidian_exports, "_directory", obsidian_exports._directory))
        clip_requests.configure(str(self.data))
        obsidian_exports.configure(str(self.data))
        self.config = self.root / "config.json"
        self.stack.enter_context(mock.patch.object(main, "CONFIG_PATH", str(self.config)))
        self.stack.enter_context(mock.patch.object(main, "_webui_auth_enabled", return_value=False))
        self.client = TestClient(main.app)
        self.set_obsidian({})

    def set_obsidian(self, obsidian: dict) -> None:
        self.config.write_text(json.dumps({
            "webui": {"obsidian": obsidian},
            "localapp": {"obsidian": {"vault_path": "/local/vault"}},
        }), encoding="utf-8")

    def server(self, path: Path | None = None) -> None:
        self.set_obsidian({
            "vault_name": "airtype",
            "default_folder": "LocalOnly",
            "save_mode": "server",
            "server_vault_path": str(path or self.vault),
        })

    def note(self, source: str = "a", title: str = "2026-12-18T231020 Title text", markdown: str = "# Hello\n") -> str:
        created = clip_requests.create(kind="article", source=f"https://example.com/{source}", now=datetime(2026, 12, 18, 23, 10, 20).astimezone())
        clip_requests.update(created["id"], status="completed", note=markdown, note_title=title, title="Title text", published=True)
        return created["id"]

    def test_old_config_defaults_to_localapp_and_returns_manifest(self) -> None:
        self.set_obsidian({"vault_name": "airtype", "default_folder": "Inbox"})
        request_id = self.note()
        response = self.client.post("/api/obsidian-exports", json={})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(set(result), {"export_id", "download_url", "open_url", "note_count", "note_ids"})
        self.assertTrue(result["open_url"].startswith("airtype://obsidian-import?url="))
        self.assertEqual(result["note_count"], 1)
        self.assertEqual((clip_requests.get(request_id) or {}).get("obsidian_save"), "pending")
        self.assertEqual(list(self.vault.iterdir()), [])
        settings = self.client.get("/api/settings").json()["settings"]["obsidian"]
        self.assertEqual(settings["save_mode"], "localapp")
        self.assertEqual(settings["server_vault_path"], "/mnt/obsidian/airtype")

    def test_server_save_all_writes_and_marks_notes(self) -> None:
        self.server()
        first = self.note("a")
        second = self.note("b", title="2026-12-18T231021 Bad/Name: test", markdown="# Two\n")
        pending = clip_requests.create(kind="article", source="https://example.com/pending")
        response = self.client.post("/api/obsidian-exports", json={})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["mode"], "server")
        self.assertEqual(result["note_count"], 2)
        self.assertEqual(result["saved_dir"], str(self.vault))
        self.assertNotIn("open_url", result)
        expected = {
            self.vault / "2026-12-18T231020 Title text.md",
            self.vault / "2026-12-18T231021 Bad Name test.md",
        }
        self.assertEqual({Path(item["path"]) for item in result["saved_files"]}, expected)
        self.assertEqual((self.vault / "2026-12-18T231020 Title text.md").read_text(encoding="utf-8"), "# Hello\n")
        for request_id in (first, second):
            self.assertEqual((clip_requests.get(request_id) or {}).get("obsidian_save"), "complete")
        self.assertNotEqual((clip_requests.get(pending["id"]) or {}).get("obsidian_save"), "complete")
        self.assertEqual(self.client.post("/api/obsidian-exports", json={}).status_code, 400)

    def test_collisions_do_not_overwrite(self) -> None:
        self.server()
        existing = self.vault / "2026-12-18T231020 Title text.md"
        existing.write_text("existing", encoding="utf-8")
        self.note("a")
        result = self.client.post("/api/obsidian-exports", json={}).json()
        self.assertEqual(existing.read_text(encoding="utf-8"), "existing")
        self.assertEqual(result["saved_files"][0]["path"], str(self.vault / "2026-12-18T231020 Title text 2.md"))

        self.note("b")
        retry = self.client.post("/api/obsidian-exports", json={}).json()
        self.assertTrue(retry["saved_files"][0]["reused"])
        self.assertEqual(len(list(self.vault.iterdir())), 2)

    def test_creates_subfolder_but_not_missing_parent(self) -> None:
        sub = self.vault / "New"
        self.server(sub)
        request_id = self.note()
        self.server(self.root / "missing" / "New")
        failed = self.client.post("/api/obsidian-exports", json={})
        self.assertEqual(failed.status_code, 400)
        self.assertEqual((clip_requests.get(request_id) or {}).get("obsidian_save"), "pending")
        self.assertFalse((self.root / "missing").exists())

        self.server(sub)
        saved = self.client.post("/api/obsidian-exports", json={})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertTrue((sub / "2026-12-18T231020 Title text.md").is_file())

    def test_write_failure_leaves_note_pending(self) -> None:
        self.server()
        request_id = self.note()
        with mock.patch.object(obsidian_server, "write_note", side_effect=PermissionError(13, "Permission denied")):
            result = self.client.post("/api/obsidian-exports", json={}).json()
        self.assertFalse(result["ok"])
        self.assertEqual(result["note_count"], 0)
        self.assertEqual(result["failed"], 1)
        self.assertEqual((clip_requests.get(request_id) or {}).get("obsidian_save"), "pending")

    def test_single_note_and_mode_override(self) -> None:
        self.server()
        first = self.note("a")
        second = self.note("b", title="2026-12-18T231022 Second")
        local = self.client.post("/api/obsidian-exports", json={"mode": "localapp"}).json()
        self.assertTrue(local["open_url"].startswith("airtype://obsidian-import?url="))
        single = self.client.post("/api/obsidian-exports", json={"ids": [first]}).json()
        self.assertEqual(single["note_ids"], [first])
        self.assertEqual((clip_requests.get(second) or {}).get("obsidian_save"), "pending")
        self.set_obsidian({"save_mode": "localapp", "server_vault_path": str(self.vault)})
        override = self.client.post("/api/obsidian-exports", json={"ids": [second], "mode": "server"}).json()
        self.assertEqual(override["mode"], "server")
        self.assertEqual(self.client.post("/api/obsidian-exports", json={"mode": "bad"}).status_code, 400)

    def test_settings_persist_and_preserve_local_fields(self) -> None:
        self.set_obsidian({"vault_name": "airtype", "default_folder": "Inbox"})
        response = self.client.put("/api/settings", json={"settings": {"obsidian": {
            "save_mode": "server", "server_vault_path": str(self.vault),
        }}})
        self.assertEqual(response.status_code, 200, response.text)
        stored = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(stored["webui"]["obsidian"], {
            "vault_name": "airtype",
            "default_folder": "Inbox",
            "save_mode": "server",
            "server_vault_path": str(self.vault),
        })
        self.assertEqual(stored["localapp"], {"obsidian": {"vault_path": "/local/vault"}})

        # An older client that only sends the previous fields keeps the new ones.
        response = self.client.put("/api/settings", json={"settings": {"obsidian": {"vault_name": "dougpuob"}}})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["settings"]["obsidian"]["save_mode"], "server")
        self.assertEqual(response.json()["settings"]["obsidian"]["server_vault_path"], str(self.vault))

        for bad in ({"save_mode": "bad"}, {"server_vault_path": "relative/path"}):
            response = self.client.put("/api/settings", json={"settings": {"obsidian": bad}})
            self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(normalize_app_settings({})["obsidian"]["save_mode"], "localapp")

    def test_browse_lists_directories_and_reports_status(self) -> None:
        self.server()
        (self.vault / "zeta").mkdir()
        (self.vault / "Alpha").mkdir()
        (self.vault / ".obsidian").mkdir()
        (self.vault / "note.md").write_text("note", encoding="utf-8")

        response = self.client.get("/api/obsidian/browse")
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["path"], str(self.vault))
        self.assertEqual(result["parent"], str(self.root))
        self.assertEqual([item["name"] for item in result["directories"]], ["Alpha", "zeta"])
        self.assertTrue(result["exists"])
        self.assertTrue(result["is_dir"])
        self.assertTrue(result["writable"])
        self.assertIn(str(self.vault), [item["path"] for item in result["roots"]])

        link = self.root / "link"
        link.symlink_to(self.vault, target_is_directory=True)
        self.assertEqual(self.client.get("/api/obsidian/browse", params={"path": str(link)}).json()["path"], str(self.vault))

        missing = self.client.get("/api/obsidian/browse", params={"path": str(self.vault / "missing")}).json()
        self.assertFalse(missing["exists"])
        self.assertFalse(missing["writable"])

        file = self.client.get("/api/obsidian/browse", params={"path": str(self.vault / "note.md")}).json()
        self.assertTrue(file["exists"])
        self.assertFalse(file["is_dir"])
        self.assertFalse(file["writable"])

        with mock.patch.object(obsidian_server.os, "access", return_value=False):
            readonly = self.client.get("/api/obsidian/browse", params={"path": str(self.vault)}).json()
        self.assertFalse(readonly["writable"])

        with mock.patch.object(obsidian_server.os, "scandir", side_effect=PermissionError(13, "Permission denied")):
            unreadable = self.client.get("/api/obsidian/browse", params={"path": str(self.vault)})
        self.assertEqual(unreadable.status_code, 200)
        self.assertIn("Permission denied", unreadable.json()["error"])
        self.assertEqual(unreadable.json()["directories"], [])

        self.assertEqual(self.client.get("/api/obsidian/browse", params={"path": "relative"}).status_code, 400)
        self.assertEqual(self.client.get("/api/obsidian/browse", params={"path": "/tmp/\x00bad"}).status_code, 400)

    def test_browse_requires_authentication(self) -> None:
        with mock.patch.object(main, "_webui_auth_enabled", return_value=True), \
             mock.patch.object(main, "_request_has_valid_auth", return_value=False):
            self.assertEqual(self.client.get("/api/obsidian/browse").status_code, 401)
            self.assertEqual(self.client.post("/api/obsidian/draft", json={"title": "x", "markdown": "x"}).status_code, 401)

    def test_save_draft(self) -> None:
        self.server()
        response = self.client.post("/api/obsidian/draft", json={"title": "2026-12-18 Draft", "markdown": "# Draft\n"})
        self.assertEqual(response.status_code, 200, response.text)
        path = Path(response.json()["saved_files"][0]["path"])
        self.assertEqual(path.parent, self.vault)
        self.assertRegex(path.name, r"^\d{4}-\d{2}-\d{2} T\d{4} Draft\.md$")
        self.assertEqual(path.read_text(encoding="utf-8"), "# Draft\n")

    def test_save_draft_uses_date_and_minute_format(self) -> None:
        from datetime import timedelta, timezone

        self.server()
        fixed = datetime(2026, 12, 29, 23, 20, 1, tzinfo=timezone(timedelta(hours=8)))

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed

        cases = [
            ("TITLE", "2026-12-29 T2320 TITLE.md"),
            ("2026-12-29 TITLE", "2026-12-29 T2320 TITLE.md"),
            ("2026-12-29 T0905 TITLE", "2026-12-29 T0905 TITLE.md"),
            ("2026-12-18T231020 Legacy", "2026-12-18T231020 Legacy.md"),
        ]
        with mock.patch.object(obsidian_server, "datetime", FixedDatetime):
            for title, expected in cases:
                with self.subTest(title=title):
                    response = self.client.post("/api/obsidian/draft", json={"title": title, "markdown": "# Draft\n"})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(Path(response.json()["saved_files"][0]["path"]).name, expected)
        self.assertEqual(len(list(self.vault.glob("*.md"))), 3)

    def test_missing_mount_prevents_writing_to_local_disk(self) -> None:
        with mock.patch.object(obsidian_server, "MOUNT_ROOT", self.vault), \
             mock.patch.object(obsidian_server.sys, "platform", "linux"), \
             mock.patch.object(obsidian_server.os.path, "ismount", return_value=False):
            with self.assertRaisesRegex(ValueError, "not mounted"):
                obsidian_server.prepare_directory(str(self.vault / "New"))
        self.assertFalse((self.vault / "New").exists())


    def test_subdirectory_mount_allows_save_and_browse(self) -> None:
        mount_root = self.root / "mnt-obsidian"
        mounted = mount_root / "airtype"
        mounted.mkdir(parents=True)
        (mounted / "2026").mkdir()
        self.server(mounted)
        with mock.patch.object(obsidian_server, "MOUNT_ROOT", mount_root), \
             mock.patch.object(obsidian_server, "DEFAULT_SERVER_PATH", str(mounted)), \
             mock.patch.object(obsidian_server.sys, "platform", "linux"), \
             mock.patch.object(obsidian_server.os.path, "ismount", side_effect=lambda p: Path(p) == mounted):
            self.assertIsNone(obsidian_server._mount_error(mounted))
            self.assertIsNone(obsidian_server._mount_error(mounted / "2026"))
            self.assertIsNotNone(obsidian_server._mount_error(mount_root))
            self.assertIsNotNone(obsidian_server._mount_error(mount_root / "other"))
            self.assertEqual(obsidian_server.prepare_directory(str(mounted)), mounted)

            browsed = self.client.get("/api/obsidian/browse", params={"path": str(mounted)}).json()
            self.assertIsNone(browsed["error"])
            self.assertTrue(browsed["writable"])
            self.assertEqual([d["name"] for d in browsed["directories"]], ["2026"])
            self.assertEqual(browsed["roots"][0]["path"], str(mounted))

            parent = self.client.get("/api/obsidian/browse", params={"path": str(mount_root)}).json()
            self.assertIsNone(parent["error"])
            self.assertFalse(parent["writable"])
            self.assertEqual([d["name"] for d in parent["directories"]], ["airtype"])

            request_id = self.note()
            saved = self.client.post("/api/obsidian-exports", json={})
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["saved_dir"], str(mounted))
            self.assertTrue((mounted / "2026-12-18T231020 Title text.md").is_file())
            self.assertEqual((clip_requests.get(request_id) or {}).get("obsidian_save"), "complete")

            with mock.patch.object(obsidian_server.os.path, "ismount", side_effect=lambda p: Path(p) == mount_root):
                self.assertIsNone(obsidian_server._mount_error(mounted))

    def _run_clip(self, kind: str = "article") -> str:
        created = clip_requests.create(kind=kind, source=f"https://example.com/auto-{kind}")
        request_id = created["id"]

        def finish(rid, *args, **kwargs):
            clip_requests.update(
                rid, status="completed", note="# Automatic\n",
                note_title="2026-12-28T145700 Automatic", title="Automatic", published=True,
            )

        with mock.patch.object(main.clip_pipeline, f"run_{kind}", side_effect=finish):
            getattr(main, f"_run_{kind}_clip")(request_id, "https://example.com/auto")
        return request_id

    def test_server_mode_autosaves_completed_clips(self) -> None:
        self.server()
        for kind in ("article", "post"):
            request_id = self._run_clip(kind)
            record = clip_requests.get(request_id) or {}
            self.assertEqual(record.get("status"), "completed")
            self.assertEqual(record.get("obsidian_save"), "complete")
            self.assertNotIn(request_id, {item["id"] for item in clip_requests.list_pending()})
        self.assertEqual((self.vault / "2026-12-28T145700 Automatic.md").read_text(encoding="utf-8"), "# Automatic\n")

    def test_server_mode_autosaves_completed_voice_clip(self) -> None:
        self.server()
        created = clip_requests.create(kind="voice", source="voice.wav")
        request_id = created["id"]
        job = {"clip_request_id": request_id, "status": "completed", "title": "Voice", "article": {"text": "Article"}, "ai_tags": "tag"}
        with mock.patch.dict(main.transcription_jobs, {"job-auto": job}), \
             mock.patch.object(main, "_record_data", return_value={}), \
             mock.patch.object(main, "_record_transcript_text", return_value="Transcript"), \
             mock.patch.object(main, "_voice_clip_source_text", return_value="Transcript"), \
             mock.patch.object(main.clip_pipeline, "generate_ai_title", return_value="Voice"), \
             mock.patch.object(main, "_source_url", return_value=""):
            main._sync_voice_clip("job-auto")
        record = clip_requests.get(request_id) or {}
        self.assertEqual(record.get("status"), "completed")
        self.assertEqual(record.get("obsidian_save"), "complete", record)
        self.assertEqual(len(list(self.vault.glob("*.md"))), 1)

    def test_autosave_failure_keeps_clip_pending_and_can_retry(self) -> None:
        self.server()
        with mock.patch.object(obsidian_server, "write_note", side_effect=PermissionError(13, "Permission denied")), \
             mock.patch.object(obsidian_server, "append_service_log"):
            request_id = self._run_clip("article")
        record = clip_requests.get(request_id) or {}
        self.assertEqual(record.get("status"), "completed")
        self.assertEqual(record.get("obsidian_save"), "pending")
        self.assertIn("Permission denied", record.get("obsidian_save_error", ""))
        listed = self.client.get("/api/clip-requests").json()["requests"]
        item = next(entry for entry in listed if entry["id"] == request_id)
        self.assertIn("Permission denied", item["obsidian_save_error"])

        retry = self.client.post("/api/obsidian-exports", json={})
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual((clip_requests.get(request_id) or {}).get("obsidian_save"), "complete")

    def test_autosave_missing_mount_keeps_clip_pending(self) -> None:
        self.server()
        with mock.patch.object(obsidian_server, "_mount_error", return_value="Obsidian is not mounted"), \
             mock.patch.object(obsidian_server, "append_service_log"):
            request_id = self._run_clip("post")
        record = clip_requests.get(request_id) or {}
        self.assertEqual(record.get("status"), "completed")
        self.assertEqual(record.get("obsidian_save"), "pending")
        self.assertEqual(record.get("obsidian_save_error"), "Obsidian is not mounted")

    def test_localapp_mode_does_not_autosave(self) -> None:
        self.set_obsidian({"save_mode": "localapp", "server_vault_path": str(self.vault)})
        request_id = self._run_clip("article")
        record = clip_requests.get(request_id) or {}
        self.assertEqual(record.get("status"), "completed")
        self.assertEqual(record.get("obsidian_save"), "pending")
        self.assertFalse(record.get("obsidian_save_error"))
        self.assertEqual(list(self.vault.iterdir()), [])


if __name__ == "__main__":
    unittest.main()

