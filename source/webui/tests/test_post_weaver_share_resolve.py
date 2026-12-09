"""Share-link resolution: anonymous first, then signed-in cookies, then a signed-in browser."""

import json
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from app import post_weaver
from app.post_weaver import ThreadsChainCollector

SHARE = "https://www.threads.com/share/BAVkEfbLMh"
POST = "https://www.threads.com/@someone/post/DgABC123xyz"
SESSION_HEADER = "mid=m; sessionid=SECRET; csrftoken=c"


class HttpError(Exception):
    """Looks like curl_cffi's HTTPError: carries the response."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP Error {status}: ")
        self.response = MagicMock(status_code=status)


def _state_file(directory: str, *, expires: float) -> str:
    path = os.path.join(directory, "storage-state.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(
            {"cookies": [{"name": "sessionid", "value": "SECRET", "domain": ".threads.com", "path": "/", "expires": expires}]},
            handle,
        )
    return path


class Recorder(ThreadsChainCollector):
    """Collector with scripted network steps; records what was tried."""

    def __init__(self, *, requests=(), browser=None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.requests = list(requests)  # one result per _share_request call: str URL or Exception
        self.browser = browser
        self.calls: list[tuple] = []

    def _share_request(self, url: str, *, use_cookies: bool) -> str:
        self.calls.append(("request", use_cookies))
        outcome = self.requests.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def _share_browser_url(self, url: str) -> str:
        self.calls.append(("browser",))
        if isinstance(self.browser, Exception):
            raise self.browser
        return str(self.browser)


class ResolveFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        sleeper = patch.object(post_weaver.time, "sleep")
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        self.good_state = _state_file(self.temporary.name, expires=time.time() + 86400)

    def test_anonymous_success_needs_nothing_else(self) -> None:
        collector = Recorder(requests=[POST], cookie_header=SESSION_HEADER, storage_state_path=self.good_state)
        self.assertEqual(collector._resolve_share_url(SHARE), POST)
        self.assertEqual(collector.calls, [("request", False)])
        self.sleep.assert_not_called()

    def test_429_then_signed_in_cookies_succeed(self) -> None:
        collector = Recorder(
            requests=[HttpError(429), POST], cookie_header=SESSION_HEADER, storage_state_path=self.good_state
        )
        self.assertEqual(collector._resolve_share_url(SHARE), POST)
        self.assertEqual(collector.calls, [("request", False), ("request", True)])
        self.sleep.assert_called_once_with(post_weaver._SHARE_BACKOFF_SECONDS[0])

    def test_403_cookies_fail_then_browser_succeeds(self) -> None:
        collector = Recorder(
            requests=[HttpError(403), HttpError(429)],
            browser=POST,
            cookie_header=SESSION_HEADER,
            storage_state_path=self.good_state,
        )
        self.assertEqual(collector._resolve_share_url(SHARE), POST)
        self.assertEqual(collector.calls, [("request", False), ("request", True), ("browser",)])
        self.assertEqual(
            [call.args[0] for call in self.sleep.call_args_list], list(post_weaver._SHARE_BACKOFF_SECONDS)
        )

    def test_browser_runs_without_cookie_header_when_only_storage_state_exists(self) -> None:
        collector = Recorder(requests=[HttpError(429)], browser=POST, storage_state_path=self.good_state)
        self.assertEqual(collector._resolve_share_url(SHARE), POST)
        self.assertEqual(collector.calls, [("request", False), ("browser",)])

    def test_everything_fails_keeps_the_original_error_prefix_and_lists_attempts(self) -> None:
        collector = Recorder(
            requests=[HttpError(429), HttpError(429)],
            browser=RuntimeError("HTTP Error 429"),
            cookie_header=SESSION_HEADER,
            storage_state_path=self.good_state,
        )
        with self.assertRaises(RuntimeError) as caught:
            collector._resolve_share_url(SHARE)
        message = str(caught.exception)
        self.assertTrue(message.startswith("Could not resolve the Threads share URL: HTTP Error 429: "), message)
        self.assertIn("signed-in request", message)
        self.assertIn("signed-in browser", message)
        self.assertNotIn("SECRET", message)

    def test_no_saved_session_fails_fast_with_a_hint(self) -> None:
        collector = Recorder(requests=[HttpError(429)])
        with self.assertRaises(RuntimeError) as caught:
            collector._resolve_share_url(SHARE)
        self.assertIn("no signed-in Threads session saved", str(caught.exception))
        self.assertEqual(collector.calls, [("request", False)])
        self.sleep.assert_not_called()

    def test_expired_session_is_not_used(self) -> None:
        expired = _state_file(self.temporary.name, expires=time.time() - 10)
        collector = Recorder(requests=[HttpError(429)], storage_state_path=expired)
        with self.assertRaises(RuntimeError):
            collector._resolve_share_url(SHARE)
        self.assertEqual(collector.calls, [("request", False)])

    def test_cookies_without_a_session_id_are_not_signed_in(self) -> None:
        collector = Recorder(requests=[HttpError(429)], cookie_header="mid=m; csrftoken=c")
        with self.assertRaises(RuntimeError):
            collector._resolve_share_url(SHARE)
        self.assertEqual(collector.calls, [("request", False)])

    def test_missing_link_is_not_retried(self) -> None:
        collector = Recorder(requests=[HttpError(404)], cookie_header=SESSION_HEADER, storage_state_path=self.good_state)
        with self.assertRaises(RuntimeError) as caught:
            collector._resolve_share_url(SHARE)
        self.assertIn("HTTP Error 404", str(caught.exception))
        self.assertEqual(collector.calls, [("request", False)])

    def test_login_page_redirect_is_not_accepted_and_falls_through(self) -> None:
        collector = Recorder(
            requests=["https://www.threads.com/login?next=/share/x", POST],
            cookie_header=SESSION_HEADER,
            storage_state_path=self.good_state,
        )
        self.assertEqual(collector._resolve_share_url(SHARE), POST)
        self.assertEqual(collector.calls, [("request", False), ("request", True)])

    def test_unchanged_url_is_not_accepted(self) -> None:
        collector = Recorder(requests=[SHARE])
        with self.assertRaises(RuntimeError) as caught:
            collector._resolve_share_url(SHARE)
        self.assertIn("did not redirect to a post URL", str(caught.exception))

    def test_wrong_host_post_path_is_not_accepted(self) -> None:
        collector = Recorder(requests=["https://evil.example/@a/post/b"])
        with self.assertRaises(RuntimeError):
            collector._resolve_share_url(SHARE)

    def test_collect_uses_the_resolved_post_url(self) -> None:
        fetched = []

        class Collect(Recorder):
            def _fetch(self, url: str) -> str:
                fetched.append(url)
                raise RuntimeError("stop after resolving")

            def _fetch_with_browser(self, url: str) -> str:
                raise RuntimeError("no browser in tests")

        collector = Collect(requests=[HttpError(429), POST], cookie_header=SESSION_HEADER, storage_state_path=self.good_state)
        with self.assertRaises(RuntimeError):
            collector.collect(SHARE)
        self.assertEqual(fetched[0], POST)


class RequestLayerTests(unittest.TestCase):
    """The real _share_request and _share_browser_url with the network mocked."""

    def test_cookies_are_sent_only_when_asked(self) -> None:
        collector = ThreadsChainCollector(cookie_header=SESSION_HEADER)
        response = MagicMock(url=POST)
        with patch("curl_cffi.requests.get", return_value=response) as get:
            self.assertEqual(collector._share_request(SHARE, use_cookies=False), POST)
            self.assertNotIn("Cookie", get.call_args.kwargs["headers"])
            self.assertEqual(collector._share_request(SHARE, use_cookies=True), POST)
            self.assertEqual(get.call_args.kwargs["headers"]["Cookie"], SESSION_HEADER)
        self.assertEqual(get.call_args.kwargs["impersonate"], "chrome131")
        self.assertTrue(get.call_args.kwargs["allow_redirects"])
        response.raise_for_status.assert_called()

    def test_http_error_propagates_with_status(self) -> None:
        collector = ThreadsChainCollector()
        response = MagicMock(url=SHARE)
        response.raise_for_status.side_effect = HttpError(429)
        with patch("curl_cffi.requests.get", return_value=response):
            with self.assertRaises(HttpError):
                collector._share_request(SHARE, use_cookies=False)

    def _fake_playwright(self, final_url: str, status: int = 200):
        page = MagicMock()
        page.url = final_url
        page.goto.return_value = MagicMock(status=status)
        context = MagicMock()
        context.new_page.return_value = page
        browser = MagicMock()
        browser.new_context.return_value = context
        playwright = MagicMock()
        playwright.chromium.launch.return_value = browser
        manager = MagicMock()
        manager.__enter__.return_value = playwright
        return manager, browser, page

    def test_browser_resolution_uses_storage_state_and_returns_final_url(self) -> None:
        manager, browser, page = self._fake_playwright(POST)
        with tempfile.TemporaryDirectory() as directory:
            state = _state_file(directory, expires=time.time() + 86400)
            collector = ThreadsChainCollector(storage_state_path=state)
            with patch("playwright.sync_api.sync_playwright", return_value=manager):
                self.assertEqual(collector._share_browser_url(SHARE), POST)
        self.assertEqual(browser.new_context.call_args.kwargs["storage_state"], state)
        self.assertNotIn("Headless", browser.new_context.call_args.kwargs["user_agent"])
        self.assertTrue(manager.__enter__.return_value.chromium.launch.call_args.kwargs["headless"])
        browser.close.assert_called_once()
        page.goto.assert_called_once()

    def test_browser_http_error_without_redirect_is_reported(self) -> None:
        manager, browser, _page = self._fake_playwright(SHARE, status=429)
        with tempfile.TemporaryDirectory() as directory:
            state = _state_file(directory, expires=time.time() + 86400)
            collector = ThreadsChainCollector(storage_state_path=state)
            with patch("playwright.sync_api.sync_playwright", return_value=manager):
                with self.assertRaises(RuntimeError) as caught:
                    collector._share_browser_url(SHARE)
        self.assertIn("HTTP Error 429", str(caught.exception))
        browser.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
