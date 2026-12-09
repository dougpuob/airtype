"""Threads Login: the worker-thread browser, its endpoints, and the saved-session status.

Playwright is faked. The fake enforces what the real sync API enforces: every
object may only be used on the thread that created it, which is the rule the
first version broke (``greenlet.error: Cannot switch to a different thread``).
"""

import json
import os
import stat
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import main, threads_login

PASSWORD = "correct horse battery staple"
COOKIE_VALUE = "SECRET-SESSION-VALUE-123"


class _ThreadBound:
    """Raises like Playwright's greenlet when used from another thread."""

    def __init__(self, owner: "FakePlaywright") -> None:
        self._owner = owner
        self._thread = threading.get_ident()

    def _check(self) -> None:
        self._owner.threads_seen.add(threading.get_ident())
        if threading.get_ident() != self._thread:
            raise RuntimeError("greenlet.error: Cannot switch to a different thread")


class FakeMouse(_ThreadBound):
    def click(self, x, y) -> None:
        self._check()
        self._owner.events.append(("click", x, y))


class FakeKeyboard(_ThreadBound):
    def type(self, text, delay=0) -> None:
        self._check()
        self._owner.events.append(("type", len(text)))
        self._owner.typed.append(text)

    def press(self, key) -> None:
        self._check()
        self._owner.events.append(("press", key))
        if key == "Enter" and self._owner.login_on_enter:
            self._owner.cookies.append(
                {"name": "sessionid", "value": COOKIE_VALUE, "domain": ".threads.com", "expires": time.time() + 86400}
            )


class FakePage(_ThreadBound):
    def __init__(self, owner) -> None:
        super().__init__(owner)
        self.url = "about:blank"
        self.mouse = FakeMouse(owner)
        self.keyboard = FakeKeyboard(owner)

    def goto(self, url, **kwargs) -> None:
        self._check()
        self.url = url

    def wait_for_timeout(self, ms) -> None:
        self._check()

    def screenshot(self, **kwargs) -> bytes:
        self._check()
        return b"\x89PNG-fake"


class FakeContext(_ThreadBound):
    def __init__(self, owner) -> None:
        super().__init__(owner)
        self.pages = []
        self.closed = False

    def new_page(self) -> FakePage:
        self._check()
        page = FakePage(self._owner)
        self.pages.append(page)
        return page

    def cookies(self) -> list:
        self._check()
        return list(self._owner.cookies)

    def storage_state(self, path=None):
        self._check()
        state = {"cookies": list(self._owner.cookies), "origins": []}
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        return state

    def close(self) -> None:
        self._check()
        self.closed = True


class FakeChromium(_ThreadBound):
    def __init__(self, owner) -> None:
        super().__init__(owner)

    def launch_persistent_context(self, profile_dir, **kwargs) -> FakeContext:
        self._check()
        if self._owner.launch_error:
            raise RuntimeError(self._owner.launch_error)
        self._owner.launch_kwargs = kwargs
        return FakeContext(self._owner)


class FakePlaywright:
    def __init__(self) -> None:
        self.threads_seen: set[int] = set()
        self.events: list[tuple] = []
        self.typed: list[str] = []
        self.cookies: list[dict] = []
        self.login_on_enter = True
        self.launch_error = ""
        self.launch_kwargs: dict = {}
        self.stopped = False
        self.chromium = None

    def start(self) -> "FakePlaywright":
        """Like ``sync_playwright().start()``: objects belong to the calling thread."""
        self.chromium = FakeChromium(self)
        return self

    def stop(self) -> None:
        self.stopped = True


class SessionBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.auth_dir = os.path.join(self.temporary.name, "threads-auth")
        self.state_path = os.path.join(self.auth_dir, "storage-state.json")
        self.fake = FakePlaywright()
        self.session = threads_login.ThreadsLoginSession(
            self.auth_dir,
            self.state_path,
            playwright_factory=self.fake.start,
            operation_timeout=10,
            idle_seconds=0,
        )

    def tearDown(self) -> None:
        self.session.shutdown()
        self.temporary.cleanup()


class WorkerThreadTests(SessionBase):
    def test_calls_from_different_threads_use_one_playwright_thread(self) -> None:
        """Regression: asyncio.to_thread used a different thread per call and broke greenlets."""
        with ThreadPoolExecutor(max_workers=4) as callers:
            callers.submit(self.session.start).result()
            callers.submit(self.session.click, 10, 20).result()
            callers.submit(self.session.type_text, "user").result()
            callers.submit(self.session.press_key, "Tab").result()
            callers.submit(self.session.screenshot).result()
            callers.submit(self.session.press_key, "Enter").result()
            callers.submit(self.session.save).result()
            callers.submit(self.session.stop).result()
        self.assertEqual(len(self.fake.threads_seen), 1)
        self.assertNotIn(threading.get_ident(), self.fake.threads_seen)

    def test_overlapping_requests_do_not_hit_thread_affinity_errors(self) -> None:
        """The UI clicks while it polls screenshots; the old code failed on overlap."""
        self.session.start()
        with ThreadPoolExecutor(max_workers=8) as callers:
            futures = [
                callers.submit(self.session.click if index % 2 else self.session.screenshot, *((1, 2) if index % 2 else ()))
                for index in range(16)
            ]
            for future in futures:
                future.result()
        self.assertEqual(len(self.fake.threads_seen), 1)

    def test_start_uses_headless_persistent_profile_and_normal_user_agent(self) -> None:
        self.session.start()
        self.assertTrue(self.fake.launch_kwargs["headless"])
        self.assertNotIn("Headless", self.fake.launch_kwargs["user_agent"])
        self.assertTrue(os.path.isdir(os.path.join(self.auth_dir, "browser-profile")))
        self.assertEqual(self.session.status()["url"], threads_login.LOGIN_URL)
        self.assertTrue(self.session.status()["running"])

    def test_missing_browser_gives_install_hint(self) -> None:
        self.fake.launch_error = "BrowserType.launch_persistent_context: Executable doesn't exist at /x"
        with self.assertRaises(RuntimeError) as caught:
            self.session.start()
        self.assertIn("playwright install chromium", str(caught.exception))
        self.assertFalse(self.session.status()["running"])
        self.assertTrue(self.fake.stopped)

    def test_actions_before_start_are_rejected(self) -> None:
        for action in (self.session.screenshot, self.session.save, lambda: self.session.click(1, 1)):
            with self.assertRaises(RuntimeError):
                action()

    def test_stop_closes_everything(self) -> None:
        self.session.start()
        status = self.session.stop()
        self.assertFalse(status["running"])
        self.assertTrue(self.fake.stopped)

    def test_typed_text_is_validated_without_echoing_it(self) -> None:
        self.session.start()
        with self.assertRaises(ValueError) as caught:
            self.session.type_text("x" * (threads_login.MAX_TYPED_CHARS + 1))
        self.assertNotIn("xxxx", str(caught.exception))
        with self.assertRaises(ValueError):
            self.session.type_text("")


class SaveTests(SessionBase):
    def test_save_refuses_until_logged_in_and_does_not_touch_the_saved_file(self) -> None:
        os.makedirs(self.auth_dir)
        with open(self.state_path, "w", encoding="utf-8") as handle:
            json.dump({"cookies": [{"name": "sessionid", "value": "old", "domain": ".threads.com", "expires": 4102444800}]}, handle)
        before = open(self.state_path).read()
        self.session.start()
        self.session.screenshot()  # not logged in: must not overwrite the saved login
        with self.assertRaises(RuntimeError):
            self.session.save()
        self.assertEqual(open(self.state_path).read(), before)

    def test_login_flow_saves_a_private_state_file_and_reports_logged_in(self) -> None:
        self.session.start()
        self.session.click(300, 400)
        self.session.type_text("douglas")
        self.session.press_key("Tab")
        self.session.type_text(PASSWORD)
        self.session.press_key("Enter")
        status = self.session.save()
        self.assertEqual(status["login_state"], "logged_in")
        self.assertTrue(status["storage_state_exists"])
        self.assertTrue(status["saved_at"])
        self.assertTrue(status["session_expires_at"])
        mode = stat.S_IMODE(os.stat(self.state_path).st_mode)
        self.assertEqual(mode, 0o600)
        self.assertFalse(os.path.exists(self.state_path + ".tmp"))
        self.assertEqual(self.fake.typed, ["douglas", PASSWORD])

    def test_screenshot_refreshes_a_good_session(self) -> None:
        self.session.start()
        self.session.press_key("Enter")  # fake logs in
        shot = self.session.screenshot()
        self.assertTrue(shot["image"].startswith("data:image/png;base64,"))
        self.assertEqual(shot["width"], threads_login.VIEWPORT["width"])
        self.assertEqual(shot["login_state"], "logged_in")

    def test_status_never_contains_cookie_values_or_typed_text(self) -> None:
        self.session.start()
        self.session.type_text(PASSWORD)
        self.session.press_key("Enter")
        self.session.save()
        blob = json.dumps([self.session.status(), self.session.screenshot()])
        self.assertNotIn(COOKIE_VALUE, blob)
        self.assertNotIn(PASSWORD, blob)


class SessionInfoTests(unittest.TestCase):
    def _write(self, cookies) -> str:
        directory = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(directory, ignore_errors=True))
        path = os.path.join(directory, "storage-state.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"cookies": cookies, "origins": []}, handle)
        return path

    def test_missing_file_is_none(self) -> None:
        info = threads_login.session_info("/nonexistent/storage-state.json")
        self.assertEqual(info["login_state"], "none")
        self.assertFalse(info["storage_state_exists"])

    def test_valid_session_cookie_is_logged_in_with_dates(self) -> None:
        path = self._write(
            [
                {"name": "sessionid", "value": "v", "domain": ".threads.com", "expires": 4102444800},
                {"name": "csrftoken", "value": "c", "domain": ".threads.com", "expires": 4102444800},
                {"name": "sessionid", "value": "ig", "domain": ".instagram.com", "expires": 4102444800},
            ]
        )
        info = threads_login.session_info(path, now=1_800_000_000)
        self.assertEqual(info["login_state"], "logged_in")
        self.assertEqual(info["cookie_count"], 2)
        self.assertTrue(info["session_expires_at"].startswith("2100-"))
        self.assertTrue(info["saved_at"])

    def test_expired_session_cookie_is_expired(self) -> None:
        path = self._write([{"name": "sessionid", "value": "v", "domain": ".threads.com", "expires": 1_700_000_000}])
        info = threads_login.session_info(path, now=1_800_000_000)
        self.assertEqual(info["login_state"], "expired")
        self.assertTrue(info["session_expires_at"])

    def test_only_instagram_session_is_not_a_threads_login(self) -> None:
        path = self._write([{"name": "sessionid", "value": "v", "domain": ".instagram.com", "expires": 4102444800}])
        self.assertEqual(threads_login.session_info(path)["login_state"], "none")

    def test_unreadable_file_is_none(self) -> None:
        directory = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(directory, ignore_errors=True))
        path = os.path.join(directory, "storage-state.json")
        with open(path, "w") as handle:
            handle.write("not json")
        self.assertEqual(threads_login.session_info(path)["login_state"], "none")


class EndpointTests(SessionBase):
    def setUp(self) -> None:
        super().setUp()
        self.patches = [
            patch.object(main, "threads_login_session", self.session),
            patch.object(main, "_webui_auth_settings", return_value={}),
        ]
        for item in self.patches:
            item.start()
        self.client = TestClient(main.app)

    def tearDown(self) -> None:
        for item in self.patches:
            item.stop()
        super().tearDown()

    def test_full_login_through_the_http_api(self) -> None:
        self.assertEqual(self.client.get("/api/threads-login/status").json()["login_state"], "none")
        started = self.client.post("/api/threads-login/start")
        self.assertEqual(started.status_code, 200)
        self.assertTrue(started.json()["running"])
        self.assertEqual(self.client.post("/api/threads-login/click", json={"x": 5, "y": 6}).status_code, 200)
        typed = self.client.post("/api/threads-login/type", json={"text": PASSWORD})
        self.assertEqual(typed.status_code, 200)
        self.assertNotIn(PASSWORD, typed.text)
        self.assertEqual(self.client.post("/api/threads-login/key", json={"key": "Enter"}).status_code, 200)
        shot = self.client.get("/api/threads-login/screenshot")
        self.assertEqual(shot.status_code, 200)
        self.assertIn("image", shot.json())
        saved = self.client.post("/api/threads-login/save")
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["login_state"], "logged_in")
        self.assertNotIn(COOKIE_VALUE, saved.text)
        stopped = self.client.post("/api/threads-login/stop")
        self.assertFalse(stopped.json()["running"])
        self.assertEqual(len(self.fake.threads_seen), 1)

    def test_errors_map_to_http_statuses_without_leaking_input(self) -> None:
        self.assertEqual(self.client.get("/api/threads-login/screenshot").status_code, 409)
        self.assertEqual(self.client.post("/api/threads-login/save").status_code, 409)
        self.client.post("/api/threads-login/start")
        too_long = self.client.post("/api/threads-login/type", json={"text": "p" * 600})
        self.assertEqual(too_long.status_code, 400)
        self.assertNotIn("pppp", too_long.text)
        self.assertEqual(self.client.post("/api/threads-login/key", json={"key": ""}).status_code, 422)
        self.assertEqual(self.client.post("/api/threads-login/click", json={"x": -1, "y": 0}).status_code, 422)
        not_logged_in = self.client.post("/api/threads-login/save")
        self.assertEqual(not_logged_in.status_code, 409)
        self.assertIn("Not logged in", not_logged_in.json()["detail"])

    def test_start_reports_missing_chromium_as_422(self) -> None:
        self.fake.launch_error = "Executable doesn't exist at /x"
        response = self.client.post("/api/threads-login/start")
        self.assertEqual(response.status_code, 422)
        self.assertIn("playwright install chromium", response.json()["detail"])

    def test_requires_webui_login_when_auth_is_on(self) -> None:
        with patch.object(
            main,
            "_webui_auth_settings",
            return_value={"enabled": True, "username": "u", "password": "p"},
        ):
            self.assertEqual(self.client.get("/api/threads-login/status").status_code, 401)
            self.assertEqual(self.client.post("/api/threads-login/type", json={"text": "x"}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
