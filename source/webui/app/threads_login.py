"""Server-side Threads login browser.

A headless Chromium runs on the server. The Web UI shows its screenshots and
forwards clicks, typed text and key presses, so the user can log in (including
a verification-code step) from any device. Saving writes the Playwright
storage state that Post Weaver reuses to read and to resolve Threads links.

Playwright's sync API is bound to the thread that started it (greenlets cannot
switch threads). The first version ran each call through ``asyncio.to_thread``,
which uses a different pool thread per call, so the second call failed with
``greenlet.error: Cannot switch to a different thread``. Every Playwright object
here is created and used only on one dedicated worker thread; callers on any
thread just submit work to it.

Passwords, cookies and typed text are never logged or returned. Status only
reports whether a session cookie exists and when it expires.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime
import json
import os
import threading
import time
from typing import Any, Callable, Dict, Optional

LOGIN_URL = "https://www.threads.com/login"
VIEWPORT = {"width": 1280, "height": 820}
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SESSION_COOKIE = "sessionid"
THREADS_DOMAINS = ("threads.com", "threads.net")
MAX_TYPED_CHARS = 512
INSTALL_HINT = (
    "Chromium for Playwright is not installed on this server. Run "
    "`python -m playwright install chromium` (and `python -m playwright install-deps chromium` "
    "on Linux), then try again."
)


def _short(error: BaseException) -> str:
    """First line of an error, trimmed. Never echoes more than that."""
    text = str(error).strip().splitlines()[0] if str(error).strip() else type(error).__name__
    return text[:200]


def _is_threads_domain(domain: str) -> bool:
    host = str(domain or "").lstrip(".").casefold()
    return any(host == name or host.endswith("." + name) for name in THREADS_DOMAINS)


def session_info(storage_state_path: str, *, now: Optional[float] = None) -> Dict[str, Any]:
    """Describe the saved login without exposing any cookie value.

    ``login_state`` is ``logged_in`` (a Threads ``sessionid`` cookie exists and
    is not past its expiry), ``expired`` (it is past its expiry) or ``none``.
    This is read from the file only; Threads is not contacted, so a session the
    server revoked early still shows as ``logged_in``.
    """
    path = os.path.expanduser(str(storage_state_path or ""))
    info: Dict[str, Any] = {
        "storage_state_exists": False,
        "cookie_count": 0,
        "login_state": "none",
        "saved_at": "",
        "session_expires_at": "",
    }
    if not path or not os.path.isfile(path):
        return info
    info["storage_state_exists"] = True
    try:
        info["saved_at"] = datetime.fromtimestamp(os.path.getmtime(path)).astimezone().isoformat(timespec="seconds")
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        return info
    moment = time.time() if now is None else now
    cookies = [
        cookie
        for cookie in (state.get("cookies") or [])
        if isinstance(cookie, dict) and _is_threads_domain(str(cookie.get("domain") or ""))
    ]
    info["cookie_count"] = len(cookies)
    for cookie in cookies:
        if cookie.get("name") != SESSION_COOKIE or not cookie.get("value"):
            continue
        expires = cookie.get("expires")
        if isinstance(expires, (int, float)) and expires > 0:
            info["session_expires_at"] = datetime.fromtimestamp(expires).astimezone().isoformat(timespec="seconds")
            if expires < moment:
                info["login_state"] = "expired"
                continue
        info["login_state"] = "logged_in"
        break
    return info


def _default_playwright_factory():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise RuntimeError(
            "Playwright is not installed. Install the WebUI requirements, then run "
            "`python -m playwright install chromium`."
        ) from error
    return sync_playwright().start()


class ThreadsLoginSession:
    """One login browser, owned by a single worker thread."""

    def __init__(
        self,
        auth_dir: str,
        storage_state_path: str,
        *,
        playwright_factory: Optional[Callable[[], Any]] = None,
        operation_timeout: float = 90.0,
        idle_seconds: float = 900.0,
    ) -> None:
        self.auth_dir = auth_dir
        self.profile_dir = os.path.join(auth_dir, "browser-profile")
        self.storage_state_path = storage_state_path
        self._factory = playwright_factory or _default_playwright_factory
        self._operation_timeout = operation_timeout
        self._idle_seconds = idle_seconds
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="threads-login")
        self._state_lock = threading.Lock()
        self._idle_timer: Optional[threading.Timer] = None
        # Touched only on the worker thread:
        self._playwright: Any = None
        self._context: Any = None
        self._page: Any = None
        # Cached for status(), which must not touch Playwright from other threads:
        self._running = False
        self._url = ""

    # ----- public API (safe to call from any thread) -----

    def status(self) -> Dict[str, Any]:
        with self._state_lock:
            running, url = self._running, self._url
        return {"running": running, "url": url, **session_info(self.storage_state_path)}

    def start(self) -> Dict[str, Any]:
        return self._call(self._start)

    def stop(self) -> Dict[str, Any]:
        self._cancel_idle_timer()
        return self._call(self._stop)

    def screenshot(self) -> Dict[str, Any]:
        def work() -> Dict[str, Any]:
            page = self._require_page()
            page.wait_for_timeout(250)
            # Keep a good saved login fresh, but never replace it with a logged-out one.
            if self._context_has_session():
                self._write_state()
            image = page.screenshot(type="png", full_page=False)
            self._remember_url()
            return {
                **self.status(),
                "image": "data:image/png;base64," + base64.b64encode(image).decode("ascii"),
                "width": VIEWPORT["width"],
                "height": VIEWPORT["height"],
            }

        return self._call(work)

    def click(self, x: float, y: float) -> Dict[str, Any]:
        def work() -> Dict[str, Any]:
            self._require_page().mouse.click(x, y)
            self._remember_url()
            return self.status()

        return self._call(work)

    def type_text(self, text: str) -> Dict[str, Any]:
        if not text or len(text) > MAX_TYPED_CHARS:
            raise ValueError(f"Type between 1 and {MAX_TYPED_CHARS} characters.")

        def work() -> Dict[str, Any]:
            self._require_page().keyboard.type(text, delay=20)
            self._remember_url()
            return self.status()

        return self._call(work)

    def press_key(self, key: str) -> Dict[str, Any]:
        def work() -> Dict[str, Any]:
            self._require_page().keyboard.press(key)
            self._remember_url()
            return self.status()

        return self._call(work)

    def save(self) -> Dict[str, Any]:
        def work() -> Dict[str, Any]:
            if self._context is None:
                raise RuntimeError("Threads login browser is not running.")
            if not self._context_has_session():
                raise RuntimeError("Not logged in to Threads yet. Finish logging in, then save.")
            self._write_state()
            return self.status()

        return self._call(work)

    def shutdown(self) -> None:
        """Close the browser and the worker thread (application shutdown)."""
        self._cancel_idle_timer()
        try:
            self._executor.submit(self._stop).result(timeout=15)
        except Exception:
            pass
        self._executor.shutdown(wait=False)

    # ----- plumbing -----

    def _call(self, work: Callable[[], Any]) -> Any:
        def guarded() -> Any:
            try:
                return work()
            except (RuntimeError, ValueError):
                raise
            except Exception as error:
                message = _short(error)
                if "Executable doesn't exist" in str(error):
                    message = INSTALL_HINT
                raise RuntimeError(message) from None

        future = self._executor.submit(guarded)
        try:
            result = future.result(timeout=self._operation_timeout)
        except FutureTimeout:
            raise RuntimeError("The Threads login browser is busy. Try again in a moment.") from None
        self._arm_idle_timer()
        return result

    def _arm_idle_timer(self) -> None:
        if self._idle_seconds <= 0:
            return
        with self._state_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
            if not self._running:
                self._idle_timer = None
                return
            timer = threading.Timer(self._idle_seconds, self._stop_when_idle)
            timer.daemon = True
            self._idle_timer = timer
            timer.start()

    def _cancel_idle_timer(self) -> None:
        with self._state_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None

    def _stop_when_idle(self) -> None:
        try:
            self._executor.submit(self._stop).result(timeout=30)
        except Exception:
            pass

    def _set_running(self, running: bool, url: str = "") -> None:
        with self._state_lock:
            self._running = running
            self._url = url

    # ----- worker-thread only below -----

    def _require_page(self) -> Any:
        if self._page is None:
            raise RuntimeError("Threads login browser is not running.")
        return self._page

    def _remember_url(self) -> None:
        try:
            url = str(self._page.url) if self._page is not None else ""
        except Exception:
            url = ""
        with self._state_lock:
            self._url = url

    def _start(self) -> Dict[str, Any]:
        if self._context is None:
            os.makedirs(self.profile_dir, exist_ok=True)
            self._playwright = self._factory()
            try:
                self._context = self._playwright.chromium.launch_persistent_context(
                    self.profile_dir,
                    headless=True,
                    viewport=VIEWPORT,
                    locale="en-US",
                    user_agent=USER_AGENT,
                    args=["--disable-blink-features=AutomationControlled"],
                )
            except Exception as error:
                try:
                    self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None
                if "Executable doesn't exist" in str(error):
                    raise RuntimeError(INSTALL_HINT) from None
                raise RuntimeError(f"Could not start the server-side browser: {_short(error)}") from None
            self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
            self._set_running(True)
        page = self._require_page()
        if not str(page.url).startswith("https://www.threads.com"):
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30_000)
        self._remember_url()
        return self.status()

    def _stop(self) -> Dict[str, Any]:
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
        self._context = self._page = self._playwright = None
        self._set_running(False)
        return self.status()

    def _context_has_session(self) -> bool:
        if self._context is None:
            return False
        try:
            cookies = self._context.cookies()
        except Exception:
            return False
        return any(
            isinstance(cookie, dict)
            and cookie.get("name") == SESSION_COOKIE
            and cookie.get("value")
            and _is_threads_domain(str(cookie.get("domain") or ""))
            for cookie in cookies
        )

    def _write_state(self) -> None:
        os.makedirs(self.auth_dir, exist_ok=True)
        temporary = self.storage_state_path + ".tmp"
        self._context.storage_state(path=temporary)
        os.chmod(temporary, 0o600)
        os.replace(temporary, self.storage_state_path)
