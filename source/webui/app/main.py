from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import Any, Callable, Dict, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
import functools
import asyncio
import base64
import contextlib
import contextvars
import fcntl
import binascii
import hashlib
import hmac
import html
import os
import re
import mimetypes
import secrets
import shutil
import subprocess
import sys
import threading
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
import json
import time

from .service_log import append_service_log, install_webui_logging

install_webui_logging()

from .config_schema import (
    DEFAULT_APP_SETTINGS,
    asr_openai_config_view,
    ensure_config_exists,
    normalize_app_settings,
    normalize_asr_openai,
    read_config,
    read_webui_data_dir,
    read_webui_settings,
    split_whisper_model_settings,
    thinking_enabled_for_step,
    thinking_budget_for_level,
    whisper_model_path_from_settings,
)
from .whisper import WhisperCppNotConfigured, find_llm_server, transcriber
from . import apple_podcast
from . import clip_pipeline
from . import clip_requests
from . import daily_captures
from . import obsidian_exports
from . import obsidian_server
from . import ai_routes
from . import cli_routes
from . import grok_cli
from . import known_sources
from . import linkedin_post
from . import web_article
from . import usage_stats
from . import download_history
from . import threads_login
from . import threads_watch
from .ai_tags import AI_TAGS_SYSTEM_PROMPT, build_ai_tags_prompt, normalize_ai_tags
from .note_id import canonical_source_id, note_guid_for_source
from .post_weaver import collect_threads_chain, posts_to_markdown
from . import instagram_weaver
from . import facebook_post
from . import webauthn_auth

app = FastAPI(title="AirType API", description="Aircraft Cabin Configuration & Speech Recognition API")


@app.on_event("startup")
async def startup_event():
    """Run on FastAPI startup - check and update yt-dlp"""
    _ensure_yt_dlp_updated()


# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Get the static directory path
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
APP_DIR = os.path.dirname(os.path.abspath(__file__))


def _find_config_path() -> str:
    config_path = ensure_config_exists(
        Path("~/.airtype/config.json"),
        generator_name="webui startup",
    )
    return str(config_path)


TRANSCRIPT_RECORD_TYPE = "transcript"
IME_RECORD_TYPE = "ime"
CONFIG_PATH = _find_config_path()
WEBUI_DATA_DIR = read_webui_data_dir(CONFIG_PATH)
RECORDS_DIR = os.path.join(WEBUI_DATA_DIR, "records")
webauthn_auth.configure(WEBUI_DATA_DIR)
THREADS_AUTH_DIR = os.path.join(WEBUI_DATA_DIR, "threads-auth")
THREADS_STORAGE_STATE_PATH = os.path.join(THREADS_AUTH_DIR, "storage-state.json")
threads_login_session = threads_login.ThreadsLoginSession(THREADS_AUTH_DIR, THREADS_STORAGE_STATE_PATH)
RECORD_ID_PATTERN = re.compile(r"\d{8}-\d{6}")
AUTH_SESSION_COOKIE = "airtype_session"
AUTH_PASSWORD_SCHEME = "pbkdf2_sha256"
AUTH_PASSWORD_ITERATIONS = 310_000


def _webui_auth_settings() -> Dict[str, Any]:
    settings = read_webui_settings(CONFIG_PATH)
    auth = settings.get("auth", {}) if isinstance(settings.get("auth"), dict) else {}
    return auth


def _password_auth_configured(auth: Dict[str, Any]) -> bool:
    return bool(auth.get("enabled")) and bool(str(auth.get("username") or "")) and bool(str(auth.get("password") or ""))


def _webui_auth_enabled(auth: Dict[str, Any]) -> bool:
    # Passkey sign-in (webauthn/settings.json) also turns the login gate on.
    return _password_auth_configured(auth) or webauthn_auth.enabled()


def _unauthorized_response(request: Request) -> JSONResponse:
    return JSONResponse({"detail": "Authentication required"}, status_code=401)


def _basic_auth_ok(authorization: str, auth: Dict[str, Any]) -> bool:
    prefix = "Basic "
    if not _password_auth_configured(auth):
        return False
    if not authorization.startswith(prefix):
        return False
    try:
        decoded = base64.b64decode(authorization[len(prefix):], validate=True).decode("utf-8")
    except Exception:
        return False
    username, separator, password = decoded.partition(":")
    if not separator:
        return False
    return secrets.compare_digest(username, str(auth.get("username") or "")) and _verify_auth_password(
        password,
        str(auth.get("password") or ""),
    )


def _hash_auth_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        AUTH_PASSWORD_ITERATIONS,
    )
    return "$".join(
        [
            AUTH_PASSWORD_SCHEME,
            str(AUTH_PASSWORD_ITERATIONS),
            _base64url_encode(salt),
            _base64url_encode(digest),
        ]
    )


def _verify_auth_password(password: str, stored_password: str) -> bool:
    if not stored_password:
        return False
    if not stored_password.startswith(f"{AUTH_PASSWORD_SCHEME}$"):
        return secrets.compare_digest(password, stored_password)
    try:
        _, iterations_text, salt_text, digest_text = stored_password.split("$", 3)
        iterations = int(iterations_text)
        salt = _base64url_decode(salt_text)
        expected = _base64url_decode(digest_text)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    except (TypeError, ValueError, binascii.Error):
        return False
    return hmac.compare_digest(actual, expected)


def _base64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _base64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


@functools.lru_cache(maxsize=1)
def _auth_session_secret() -> bytes:
    secret_path = Path(WEBUI_DATA_DIR) / "auth-session.key"
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        secret = secret_path.read_bytes()
        if len(secret) >= 32:
            return secret
    except OSError:
        pass

    generated = secrets.token_bytes(32)
    try:
        descriptor = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        for _ in range(5):
            secret = secret_path.read_bytes()
            if len(secret) >= 32:
                return secret
            time.sleep(0.01)
        raise RuntimeError(f"Auth session key is invalid: {secret_path}")
    with os.fdopen(descriptor, "wb") as secret_file:
        secret_file.write(generated)
    return generated


def _auth_session_signature(payload: str, auth: Dict[str, Any], binding: Optional[str] = None) -> str:
    # Password sessions are bound to username + password hash, so changing the
    # password signs everyone out. Passkey sessions are bound to the key used.
    if binding is None:
        binding = f"{str(auth.get('username') or '')}\0{str(auth.get('password') or '')}"
    credential_binding = binding.encode("utf-8")
    digest = hmac.new(
        _auth_session_secret(),
        payload.encode("ascii") + b"." + credential_binding,
        hashlib.sha256,
    ).digest()
    return _base64url_encode(digest)


def _create_auth_session(auth: Dict[str, Any]) -> tuple[str, int]:
    session_days = max(1, min(90, int(auth.get("session_days") or 14)))
    max_age = session_days * 24 * 60 * 60
    payload = _base64url_encode(
        json.dumps(
            {
                "username": str(auth.get("username") or ""),
                "expires_at": int(time.time()) + max_age,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    return f"{payload}.{_auth_session_signature(payload, auth)}", max_age


def _webauthn_session_binding(user_id: str, credential_id: str) -> str:
    return f"webauthn\0{user_id}\0{credential_id}"


def _create_webauthn_session(auth: Dict[str, Any], user: Dict[str, Any], credential_id: str) -> tuple[str, int]:
    session_days = max(1, min(90, int(auth.get("session_days") or 14)))
    max_age = session_days * 24 * 60 * 60
    user_id = str(user.get("id") or "")
    payload = _base64url_encode(
        json.dumps(
            {
                "username": str(user.get("name") or ""),
                "expires_at": int(time.time()) + max_age,
                "method": "webauthn",
                "uid": user_id,
                "cid": credential_id,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signature = _auth_session_signature(payload, auth, _webauthn_session_binding(user_id, credential_id))
    return f"{payload}.{signature}", max_age


def _session_payload_unverified(payload: str) -> Dict[str, Any]:
    try:
        session = json.loads(_base64url_decode(payload).decode("utf-8"))
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError, binascii.Error):
        return {}
    return session if isinstance(session, dict) else {}


def _webauthn_session_user(token: str, auth: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Return {uid, cid, username} for a valid passkey session cookie."""
    if not token or len(token) > 4096 or not webauthn_auth.enabled():
        return None
    payload, separator, signature = token.partition(".")
    session = _session_payload_unverified(payload)
    if not separator or session.get("method") != "webauthn":
        return None
    user_id = str(session.get("uid") or "")
    credential_id = str(session.get("cid") or "")
    try:
        expected = _auth_session_signature(payload, auth, _webauthn_session_binding(user_id, credential_id))
        if not hmac.compare_digest(signature, expected):
            return None
    except UnicodeEncodeError:
        return None
    try:
        expires_at = int(session.get("expires_at") or 0)
    except (TypeError, ValueError):
        return None
    if expires_at <= int(time.time()):
        return None
    # Removing a key in Settings signs out the sessions it created.
    if not webauthn_auth.credential_exists(user_id, credential_id):
        return None
    return {"uid": user_id, "cid": credential_id, "username": str(session.get("username") or "")}


def _auth_session_ok(token: str, auth: Dict[str, Any]) -> bool:
    if not token or len(token) > 4096:
        return False
    payload, separator, signature = token.partition(".")
    if _session_payload_unverified(payload).get("method") == "webauthn":
        return _webauthn_session_user(token, auth) is not None
    if not _password_auth_configured(auth):
        return False
    try:
        signature_ok = separator and hmac.compare_digest(
            signature,
            _auth_session_signature(payload, auth),
        )
    except UnicodeEncodeError:
        return False
    if not signature_ok:
        return False
    try:
        session = json.loads(_base64url_decode(payload).decode("utf-8"))
        username = str(session.get("username") or "")
        expires_at = int(session.get("expires_at") or 0)
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError, binascii.Error):
        return False
    return (
        secrets.compare_digest(username, str(auth.get("username") or ""))
        and expires_at > int(time.time())
    )


LOCAL_API_TOKEN_PATH = os.path.expanduser("~/.airtype/api-token")
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
_PROXY_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "x-real-ip", "forwarded")


def _local_api_token() -> str:
    try:
        with open(LOCAL_API_TOKEN_PATH, "r", encoding="utf-8") as token_file:
            return token_file.read().strip()
    except OSError:
        return ""


def _local_api_token_ok(request: Request) -> bool:
    """Scripts on this machine may call the API with the token in ~/.airtype/api-token.

    Only direct loopback connections count; anything that came through a proxy or tunnel is refused.
    """
    supplied = request.headers.get("x-airtype-token", "").strip()
    if not supplied:
        return False
    client_host = request.client.host if request.client else ""
    if client_host not in _LOOPBACK_HOSTS:
        return False
    if any(request.headers.get(name) for name in _PROXY_HEADERS):
        return False
    expected = _local_api_token()
    return len(expected) >= 32 and hmac.compare_digest(supplied, expected)


def _request_has_valid_auth(request: Request, auth: Dict[str, Any]) -> bool:
    return (
        _auth_session_ok(request.cookies.get(AUTH_SESSION_COOKIE, ""), auth)
        or _basic_auth_ok(request.headers.get("authorization", ""), auth)
        or _local_api_token_ok(request)
    )


WEBAUTHN_PUBLIC_PATHS = {
    # Sign-in ceremony. Registration routes check for a session or a one-time setup code themselves.
    "/api/auth/webauthn/login/options",
    "/api/auth/webauthn/login/verify",
    "/api/auth/webauthn/register/options",
    "/api/auth/webauthn/register/verify",
}


def _public_auth_path(path: str) -> bool:
    return (
        path in {"/", "/api/health", "/api/auth/status", "/api/auth/login", "/favicon.svg"}
        or path in WEBAUTHN_PUBLIC_PATHS
        or path == "/app"
        or path.startswith("/app/")
        # Token-gated download / complete for Local App (POST create still requires auth).
        or path.startswith("/api/obsidian-exports/")
    )


def _threads_domain_matches(host: str, domain: str) -> bool:
    normalized = domain.lstrip(".").casefold()
    return host == normalized or host.endswith(f".{normalized}")


def _threads_storage_cookie_header(url: str) -> str:
    if not os.path.exists(THREADS_STORAGE_STATE_PATH):
        return ""

    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").casefold()
    request_path = parsed.path or "/"
    now = time.time()
    try:
        with open(THREADS_STORAGE_STATE_PATH, "r", encoding="utf-8") as state_file:
            state = json.load(state_file)
    except (OSError, json.JSONDecodeError):
        return ""

    cookies = []
    for cookie in state.get("cookies", []):
        if not isinstance(cookie, dict):
            continue
        domain = str(cookie.get("domain") or "")
        path = str(cookie.get("path") or "/")
        name = str(cookie.get("name") or "")
        value = str(cookie.get("value") or "")
        expires = cookie.get("expires")
        if not name or not _threads_domain_matches(host, domain):
            continue
        if path and not request_path.startswith(path):
            continue
        if isinstance(expires, (int, float)) and expires > 0 and expires < now:
            continue
        cookies.append(f"{name}={value}")
    return "; ".join(cookies)


@app.middleware("http")
async def require_webui_auth(request: Request, call_next: Callable):
    if request.method == "OPTIONS" or _public_auth_path(request.url.path):
        return await call_next(request)
    auth = _webui_auth_settings()
    if not _webui_auth_enabled(auth):
        return await call_next(request)
    if _request_has_valid_auth(request, auth):
        return await call_next(request)
    return _unauthorized_response(request)


class _AppStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Any):
        response = await super().get_response(path, scope)
        if path in ("", ".", "index.html") or str(path).endswith(".html"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
        return response


# Mount static files at /app route (must be before @app.get routes)
app.mount("/app", _AppStaticFiles(directory=STATIC_DIR, html=True), name="app_static")

# In-memory storage for configuration
configurations = []
transcription_jobs: Dict[str, Dict[str, Any]] = {}
executor = ThreadPoolExecutor(max_workers=1)
clip_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="clip-request")
_llm_lock = threading.Lock()
_llm_job_id: contextvars.ContextVar[str] = contextvars.ContextVar("llm_job_id", default="")


@contextlib.contextmanager
def _llm_job(job_id: str):
    """Tag LLM calls made inside this block with job_id in llm-usage.jsonl."""
    token = _llm_job_id.set(str(job_id or ""))
    try:
        yield
    finally:
        _llm_job_id.reset(token)
_voice_publish_guard: set[str] = set()


@app.on_event("startup")
def startup_managed_processes() -> None:
    """Start the managed whisper.cpp server on WebUI startup if local mode is configured."""
    settings = _read_app_settings()
    raw_config = read_config(CONFIG_PATH)
    raw_webui = raw_config.get("webui", {}) if isinstance(raw_config, dict) else {}
    raw_whisper = raw_webui.get("whisper-server", {}) if isinstance(raw_webui, dict) else {}
    whisper_settings = settings.get("whisper", {})
    llm = settings.get("llm", {})
    llm_servers = settings.get("llm_servers", [])
    download_history.configure(WEBUI_DATA_DIR)
    clip_requests.configure(WEBUI_DATA_DIR)
    threading.Thread(
        target=lambda: download_history.backfill_requests(os.path.join(WEBUI_DATA_DIR, "requests")),
        name="history-backfill",
        daemon=True,
    ).start()
    daily_captures.configure(WEBUI_DATA_DIR)
    obsidian_exports.configure(WEBUI_DATA_DIR)
    threading.Thread(target=clip_requests.warm_cache, name="clip-requests-warm", daemon=True).start()
    append_service_log(
        "webui",
        f"loaded config path={CONFIG_PATH} data_dir={WEBUI_DATA_DIR} records_dir={RECORDS_DIR}",
    )
    if isinstance(raw_whisper, dict) and "endpoint" in raw_whisper:
        append_service_log(
            "webui",
            "config webui.whisper-server contains legacy key endpoint; ignored. Use remote_endpoint instead.",
        )
    append_service_log(
        "webui",
        "config webui.whisper-server: "
        f"model_dir={whisper_settings.get('model_dir', '')} "
        f"model_filename={whisper_settings.get('model_filename', '')} "
        f"server_bin={whisper_settings.get('server_bin', '')} "
        f"remote_endpoint={whisper_settings.get('remote_endpoint', '')} "
        f"server_args={whisper_settings.get('server_args', '')} "
        f"language={whisper_settings.get('language', '')} "
        f"beam={whisper_settings.get('beam', '')} "
        f"temperature={whisper_settings.get('temperature', '')} "
        f"backend={whisper_settings.get('backend', 'whisper-cpp')}",
    )
    if whisper_settings.get("backend") == "openai-asr":
        asr_settings = settings.get("asr_openai", {})
        append_service_log(
            "webui",
            "config webui.asr-openai: "
            f"llm_server={asr_settings.get('llm_server_name', '')} "
            f"model={asr_settings.get('model', '')} "
            f"fallback_to_whisper={asr_settings.get('fallback_to_whisper', True)}; "
            "managed local whisper-server is still started because it is the fallback",
        )
    append_service_log(
        "webui",
        "config webui.llm-server: "
        f"default={settings.get('default_llm_server_name', '')} "
        f"active_name={llm.get('name', '')} "
        f"provider={llm.get('provider', '')} "
        f"endpoint={llm.get('endpoint', '')} "
        f"selected_model={llm.get('selected_model') or llm.get('model', '')} "
        f"server_count={len(llm_servers) if isinstance(llm_servers, list) else 0}",
    )
    append_service_log("webui", "startup checking managed whisper-server")

    # Only start local server if no remote endpoint is configured
    remote_endpoint = str(whisper_settings.get("remote_endpoint", "")).strip()
    if remote_endpoint:
        append_service_log(
            "webui",
            f"decision: use remote whisper-server endpoint={remote_endpoint}; skip managed local whisper-server",
        )
        return

    # Check if we have model and server binary configured
    model_path = _whisper_model_path_from_settings(whisper_settings)
    append_service_log("webui", f"resolved whisper model path={model_path or 'not configured'}")
    if not model_path:
        append_service_log(
            "webui",
            "decision: skip managed local whisper-server because model_dir/model_filename are not configured",
        )
        return

    configured_server_bin = str(whisper_settings.get("server_bin", "")).strip()
    server_bin = os.path.expanduser(configured_server_bin) if configured_server_bin else transcriber.server_binary
    append_service_log(
        "webui",
        f"resolved whisper-server binary={server_bin or 'not configured'} source={'config' if configured_server_bin else 'PATH'}",
    )
    if not server_bin or not os.path.exists(server_bin):
        append_service_log(
            "webui",
            f"decision: skip managed local whisper-server because server_bin was not found ({server_bin or 'not configured'})",
        )
        return

    if not os.path.exists(model_path):
        append_service_log(
            "webui",
            f"decision: skip managed local whisper-server because model was not found ({model_path})",
        )
        return

    # Start the local whisper server
    try:
        server_args = str(whisper_settings.get("server_args", ""))
        append_service_log(
            "webui",
            f"decision: start managed local whisper-server model={model_path} server_bin={server_bin} args={server_args}",
        )
        transcriber._ensure_local_server(model_path, server_args, None)
        status = transcriber.status()
        print(f"[AirType] Local whisper-server started at {status['endpoint']}", flush=True)
    except Exception as e:
        # Log but don't fail startup
        print(f"[AirType] Could not start local whisper-server: {e}", flush=True)


@app.on_event("shutdown")
def shutdown_managed_processes() -> None:
    transcriber.shutdown()
    web_article.shutdown_jobs()
    threads_login_session.shutdown()
    executor.shutdown(wait=False, cancel_futures=True)


class TranscribeRequest(BaseModel):
    model: Optional[str] = None
    whisper_endpoint: Optional[str] = None
    language: Optional[str] = None
    temperature: Optional[float] = None
    beam_size: Optional[int] = None
    record_type: Optional[str] = None


class UrlTranscribeRequest(TranscribeRequest):
    url: str


class RecordUpdateRequest(BaseModel):
    title: str


class ArticleRequest(BaseModel):
    force: bool = False


class PostImportRequest(BaseModel):
    url: str


class ThreadsLoginClickRequest(BaseModel):
    x: float = Field(ge=0, le=4000)
    y: float = Field(ge=0, le=4000)


class ThreadsLoginTypeRequest(BaseModel):
    # Length is checked in ThreadsLoginSession.type_text so a rejected value is never echoed back.
    text: str


class ThreadsLoginKeyRequest(BaseModel):
    key: str = Field(min_length=1, max_length=40)


class WebArticleJobRequest(BaseModel):
    url: str
    guid: str = ""


class ClipCreateRequest(BaseModel):
    url: str
    notes: str = ""
    confirm_duplicate: bool = False


class WatchCreateRequest(BaseModel):
    target: str
    label: str = ""
    interval_minutes: int = threads_watch.DEFAULT_INTERVAL_MINUTES
    enabled: bool = True
    queue_latest: int = 0


class WatchUpdateRequest(BaseModel):
    label: Optional[str] = None
    interval_minutes: Optional[int] = None
    enabled: Optional[bool] = None


class WatchProbeRequest(BaseModel):
    target: str


class NoteMediaRequest(BaseModel):
    guid: str
    urls: list[str] = []
    source_url: str = ""
    title: str = ""


class LocalModelsRequest(BaseModel):
    provider: str = "llama.cpp"
    endpoint: str = "http://127.0.0.1:8080"
    api_key: Optional[str] = None


class LocalChatRequest(LocalModelsRequest):
    model: str
    prompt: str
    system: Optional[str] = None
    temperature: float = 0.4
    context_length: Optional[int] = None
    context: Optional[int] = None
    disable_thinking: bool = False
    enable_thinking: bool = False
    thinking_budget: Optional[int] = None
    step: str = ""
    # Optional sampling knobs copied from the llm-server profile (e.g. oMLX).
    top_p: Optional[float] = None
    top_k: Optional[int] = None
    min_p: Optional[float] = None
    presence_penalty: Optional[float] = None
    repetition_penalty: Optional[float] = None


class AppSettingsRequest(BaseModel):
    settings: Dict[str, Any]


class AuthLoginRequest(BaseModel):
    username: str
    password: str


@app.get("/api/health")
async def health_check():
    return {"status": "healthy"}


def _auth_status_payload(request: Request, auth: Dict[str, Any]) -> Dict[str, Any]:
    enabled = _webui_auth_enabled(auth)
    passkey_session = _webauthn_session_user(request.cookies.get(AUTH_SESSION_COOKIE, ""), auth)
    webauthn_on = webauthn_auth.enabled()
    origin = request.headers.get("origin") or _request_origin(request)
    return {
        "enabled": enabled,
        "authenticated": not enabled or _request_has_valid_auth(request, auth),
        "username": (passkey_session or {}).get("username") or str(auth.get("username") or ""),
        "session_days": max(1, min(90, int(auth.get("session_days") or 14))),
        "method": "webauthn" if passkey_session else ("password" if enabled and _request_has_valid_auth(request, auth) else ""),
        "password_login": _password_auth_configured(auth) and webauthn_auth.password_login_allowed(),
        "webauthn": {
            "enabled": webauthn_on,
            "registered": webauthn_on and webauthn_auth.has_credentials(),
            "origin_allowed": webauthn_on and webauthn_auth.rp_id_for_origin(origin) is not None,
        },
    }


def _request_origin(request: Request) -> str:
    """Best guess of the browser origin for GET requests that carry no Origin header."""
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    scheme = forwarded_proto or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    return f"{scheme}://{host.split(',', 1)[0].strip()}" if host else ""


def _session_cookie_secure(request: Request) -> bool:
    forwarded_protocol = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return request.url.scheme == "https" or forwarded_protocol == "https"


@app.get("/api/auth/status")
async def get_auth_status(request: Request):
    return JSONResponse(
        _auth_status_payload(request, _webui_auth_settings()),
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/auth/login")
async def login(request: Request, credentials: AuthLoginRequest):
    auth = _webui_auth_settings()
    if not _webui_auth_enabled(auth):
        return _auth_status_payload(request, auth)
    if not _password_auth_configured(auth) or not webauthn_auth.password_login_allowed():
        raise HTTPException(status_code=403, detail="Password sign-in is turned off. Use a passkey or security key.")

    username_ok = secrets.compare_digest(credentials.username, str(auth.get("username") or ""))
    password_ok = _verify_auth_password(credentials.password, str(auth.get("password") or ""))
    if not username_ok or not password_ok:
        raise HTTPException(status_code=401, detail="Incorrect username or password")

    token, max_age = _create_auth_session(auth)
    # Same shape as GET /api/auth/status (includes webauthn fields), because the
    # frontend stores this response as its auth status. The new cookie is on the
    # response, not this request, so mark the password session explicitly.
    payload = _auth_status_payload(request, auth)
    payload.update({"enabled": True, "authenticated": True, "method": "password"})
    response = JSONResponse(payload, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        key=AUTH_SESSION_COOKIE,
        value=token,
        max_age=max_age,
        path="/",
        secure=_session_cookie_secure(request),
        httponly=True,
        samesite="lax",
    )
    return response


@app.post("/api/auth/logout")
async def logout():
    response = JSONResponse(
        {"enabled": True, "authenticated": False},
        headers={"Cache-Control": "no-store"},
    )
    response.delete_cookie(key=AUTH_SESSION_COOKIE, path="/", httponly=True, samesite="lax")
    return response


class WebAuthnRegisterOptionsBody(BaseModel):
    setup_code: str = ""
    label: str = ""


class WebAuthnVerifyBody(BaseModel):
    state: str
    credential: Dict[str, Any]
    label: str = ""


class WebAuthnLabelBody(BaseModel):
    label: str


def _webauthn_error_response(error: "webauthn_auth.WebAuthnError") -> JSONResponse:
    return JSONResponse({"detail": error.message}, status_code=error.status_code, headers={"Cache-Control": "no-store"})


def _browser_origin(request: Request) -> str:
    origin = request.headers.get("origin", "").strip()
    if not origin:
        raise webauthn_auth.WebAuthnError(400, "Missing Origin header.")
    return origin


def _session_cookie_response(request: Request, payload: Dict[str, Any], token: str, max_age: int) -> JSONResponse:
    response = JSONResponse(payload, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        key=AUTH_SESSION_COOKIE,
        value=token,
        max_age=max_age,
        path="/",
        secure=_session_cookie_secure(request),
        httponly=True,
        samesite="lax",
    )
    return response


@app.post("/api/auth/webauthn/register/options")
async def webauthn_register_options(request: Request, body: WebAuthnRegisterOptionsBody):
    auth = _webui_auth_settings()
    try:
        state, options = await asyncio.to_thread(
            webauthn_auth.registration_options,
            _browser_origin(request),
            user_name=str(auth.get("username") or "airtype"),
            authorized=_request_has_valid_auth(request, auth),
            setup_code=body.setup_code,
            label=body.label,
        )
    except webauthn_auth.WebAuthnError as error:
        return _webauthn_error_response(error)
    return JSONResponse({"state": state, "publicKey": options}, headers={"Cache-Control": "no-store"})


@app.post("/api/auth/webauthn/register/verify")
async def webauthn_register_verify(request: Request, body: WebAuthnVerifyBody):
    auth = _webui_auth_settings()
    already_signed_in = _request_has_valid_auth(request, auth)
    try:
        user, credential = await asyncio.to_thread(
            webauthn_auth.registration_verify, body.state, body.credential, _browser_origin(request), body.label
        )
    except webauthn_auth.WebAuthnError as error:
        return _webauthn_error_response(error)
    append_service_log("auth", f"passkey registered label={credential.get('label')!r} rp_id={credential.get('rp_id')}")
    payload = {"registered": True, "credential": credential}
    if already_signed_in:
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})
    token, max_age = _create_webauthn_session(auth, user, str(credential["id"]))
    return _session_cookie_response(request, {**payload, "authenticated": True}, token, max_age)


@app.post("/api/auth/webauthn/login/options")
async def webauthn_login_options(request: Request):
    try:
        state, options = await asyncio.to_thread(webauthn_auth.authentication_options, _browser_origin(request))
    except webauthn_auth.WebAuthnError as error:
        return _webauthn_error_response(error)
    return JSONResponse({"state": state, "publicKey": options}, headers={"Cache-Control": "no-store"})


@app.post("/api/auth/webauthn/login/verify")
async def webauthn_login_verify(request: Request, body: WebAuthnVerifyBody):
    auth = _webui_auth_settings()
    try:
        user, credential = await asyncio.to_thread(
            webauthn_auth.authentication_verify, body.state, body.credential, _browser_origin(request)
        )
    except webauthn_auth.WebAuthnError as error:
        append_service_log("auth", f"passkey sign-in refused: {error.message}")
        return _webauthn_error_response(error)
    token, max_age = _create_webauthn_session(auth, user, str(credential["id"]))
    payload = {
        "enabled": True,
        "authenticated": True,
        "username": str(user.get("name") or ""),
        "session_days": max(1, min(90, int(auth.get("session_days") or 14))),
        "method": "webauthn",
    }
    return _session_cookie_response(request, payload, token, max_age)


def _webauthn_user_id_or_404() -> str:
    if not webauthn_auth.enabled():
        raise HTTPException(status_code=404, detail="Passkey sign-in is turned off.")
    user = webauthn_auth.primary_user()
    return str(user.get("id")) if user else ""


@app.get("/api/auth/webauthn/credentials")
async def list_webauthn_credentials():
    user_id = _webauthn_user_id_or_404()
    return JSONResponse(
        {"credentials": webauthn_auth.list_credentials(user_id) if user_id else []},
        headers={"Cache-Control": "no-store"},
    )


@app.patch("/api/auth/webauthn/credentials/{credential_id}")
async def rename_webauthn_credential(credential_id: str, body: WebAuthnLabelBody):
    user_id = _webauthn_user_id_or_404()
    try:
        return {"credential": webauthn_auth.rename_credential(user_id, credential_id, body.label)}
    except webauthn_auth.WebAuthnError as error:
        return _webauthn_error_response(error)


@app.delete("/api/auth/webauthn/credentials/{credential_id}")
async def delete_webauthn_credential(credential_id: str):
    user_id = _webauthn_user_id_or_404()
    try:
        webauthn_auth.delete_credential(user_id, credential_id)
    except webauthn_auth.WebAuthnError as error:
        return _webauthn_error_response(error)
    append_service_log("auth", "passkey removed")
    return {"deleted": True}


def _elapsed_ms(started_at: float) -> int:
    return round((time.monotonic() - started_at) * 1000)


def _print_timing(label: str, timing: Dict[str, Any]) -> None:
    parts = [f"{name}={value} ms" for name, value in timing.items()]
    print(f"[AirType] {label}: {', '.join(parts)}", flush=True)


@app.get("/api/settings")
async def get_app_settings():
    return JSONResponse(
        {"settings": _public_app_settings(_read_app_settings())},
        headers={"Cache-Control": "no-store"},
    )


@app.put("/api/settings")
async def update_app_settings(request: AppSettingsRequest):
    nested_settings = _settings_request_to_nested(request.settings)
    auth = nested_settings.get("auth", {}) if isinstance(nested_settings.get("auth"), dict) else {}
    if auth.get("enabled") and (
        not str(auth.get("username") or "").strip()
        or not str(auth.get("password") or "")
    ):
        raise HTTPException(
            status_code=400,
            detail="Set both a username and password before enabling Web UI authentication.",
        )
    settings = _write_app_settings(nested_settings)
    return {"settings": _public_app_settings(settings)}


def _public_app_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    public_settings = dict(settings)
    auth = settings.get("auth", {}) if isinstance(settings.get("auth"), dict) else {}
    public_settings["auth"] = {
        **auth,
        "password": "",
        "password_configured": bool(str(auth.get("password") or "")),
    }
    return public_settings


def _settings_request_to_nested(incoming: Dict[str, Any]) -> Dict[str, Any]:
    whisper_input = incoming.get("whisper", {}) if isinstance(incoming.get("whisper"), dict) else {}
    llm_input = incoming.get("llm", {}) if isinstance(incoming.get("llm"), dict) else {}
    ytdlp_input = incoming.get("ytdlp", {}) if isinstance(incoming.get("ytdlp"), dict) else {}
    obsidian_input = incoming.get("obsidian", {}) if isinstance(incoming.get("obsidian"), dict) else {}
    capture_post_input = incoming.get("capture_post", {}) if isinstance(incoming.get("capture_post"), dict) else {}
    ime_input = incoming.get("ime", {}) if isinstance(incoming.get("ime"), dict) else {}
    web_to_markdown_input = incoming.get("web_to_markdown", {}) if isinstance(incoming.get("web_to_markdown"), dict) else {}
    immich_input = incoming.get("immich", {}) if isinstance(incoming.get("immich"), dict) else {}
    auth_input = incoming.get("auth", {}) if isinstance(incoming.get("auth"), dict) else {}
    current_settings = _read_backend_config_settings()
    current_whisper = current_settings.get("whisper", {})
    current_whisper = current_whisper if isinstance(current_whisper, dict) else {}
    asr_openai_input = incoming.get("asr_openai", {}) if isinstance(incoming.get("asr_openai"), dict) else {}
    current_asr_openai = current_settings.get("asr_openai", {})
    current_asr_openai = current_asr_openai if isinstance(current_asr_openai, dict) else {}
    current_ytdlp = current_settings.get("ytdlp", {})
    current_ytdlp = current_ytdlp if isinstance(current_ytdlp, dict) else {}
    current_obsidian = current_settings.get("obsidian", {})
    current_obsidian = current_obsidian if isinstance(current_obsidian, dict) else {}
    current_capture_post = current_settings.get("capture_post", {})
    current_capture_post = current_capture_post if isinstance(current_capture_post, dict) else {}
    current_web_to_markdown = current_settings.get("web_to_markdown", {})
    current_web_to_markdown = current_web_to_markdown if isinstance(current_web_to_markdown, dict) else {}
    current_immich = current_settings.get("immich", {})
    current_immich = current_immich if isinstance(current_immich, dict) else {}
    current_ime = current_settings.get("ime", {})
    current_ime = current_ime if isinstance(current_ime, dict) else {}
    current_auth = current_settings.get("auth", {})
    current_auth = current_auth if isinstance(current_auth, dict) else {}
    model_dir, model_filename = _split_whisper_model_settings(whisper_input)
    nested = {
        "whisper": {
            "remote_endpoint": whisper_input.get("remote_endpoint", ""),
            "model_dir": model_dir,
            "model_filename": model_filename,
            "server_bin": whisper_input.get("server_bin", ""),
            "language": whisper_input.get("language", "zh-tw"),
            "server_args": whisper_input.get("server_args", current_whisper.get("server_args", "")),
            "beam": current_whisper.get("beam", 5),
            "temperature": current_whisper.get("temperature", 0),
            "backend": whisper_input.get("backend", current_whisper.get("backend", "whisper-cpp")),
        },
        "asr_openai": {**current_asr_openai, **asr_openai_input},
        "llm": {
            "name": llm_input.get("name", "default"),
            "provider": llm_input.get("provider", "llama.cpp"),
            "endpoint": llm_input.get("endpoint", "http://127.0.0.1:8080"),
            "api_key": llm_input.get("api_key") or llm_input.get("api-key") or "",
            "model": llm_input.get("model", ""),
            "models": llm_input.get("models", []),
            "selected_model": llm_input.get("selected_model") or llm_input.get("selected-model") or llm_input.get("model", ""),
            "contextLength": llm_input.get("contextLength", 8192),
            "temperature": llm_input.get("temperature", 0.4),
            "system": llm_input.get("system", ""),
            "disable_thinking": bool(llm_input.get("disable_thinking", llm_input.get("disable-thinking", False))),
        },
        "ytdlp": {
            "cookies": ytdlp_input.get("cookies", current_ytdlp.get("cookies", "")),
            "cookies_from_browser": ytdlp_input.get(
                "cookies_from_browser",
                ytdlp_input.get("cookies-from-browser", current_ytdlp.get("cookies_from_browser", "")),
            ),
        },
        "obsidian": {
            "vault_name": obsidian_input.get(
                "vault_name",
                obsidian_input.get("vault-name", current_obsidian.get("vault_name", "")),
            ),
            "default_folder": obsidian_input.get(
                "default_folder",
                obsidian_input.get("default-folder", current_obsidian.get("default_folder", "")),
            ),
            **_obsidian_server_settings_input(obsidian_input, current_obsidian),
        },
        "capture_post": {
            "ai_title_enabled": bool(
                capture_post_input.get(
                    "ai_title_enabled",
                    current_capture_post.get("ai_title_enabled", True),
                )
            ),
            "title_system_prompt": capture_post_input.get(
                "title_system_prompt",
                current_capture_post.get(
                    "title_system_prompt",
                    DEFAULT_APP_SETTINGS["capture_post"]["title_system_prompt"],
                ),
            ),
            "thinking_steps": capture_post_input.get(
                "thinking_steps",
                capture_post_input.get(
                    "thinking-steps",
                    current_capture_post.get("thinking_steps", ["title"]),
                ),
            ),
            "tags_thinking_level": capture_post_input.get(
                "tags_thinking_level",
                capture_post_input.get(
                    "tags-thinking-level",
                    current_capture_post.get("tags_thinking_level", "mid"),
                ),
            ),
        },
        "ime": {
            "correction_enabled": bool(
                ime_input.get(
                    "correction_enabled",
                    current_ime.get("correction_enabled", False),
                )
            ),
        },
        "web_to_markdown": {
            "api_key": web_to_markdown_input.get("api_key") or web_to_markdown_input.get("api-key") or current_web_to_markdown.get("api_key", ""),
            "timeout_seconds": web_to_markdown_input.get("timeout_seconds", current_web_to_markdown.get("timeout_seconds", 60)),
            "download_max_mb": web_to_markdown_input.get("download_max_mb", current_web_to_markdown.get("download_max_mb", 20)),
        },
        "immich": {
            "server_url": immich_input.get("server_url") or immich_input.get("server-url") or current_immich.get("server_url", ""),
            "api_key": immich_input.get("api_key") or immich_input.get("api-key") or current_immich.get("api_key", ""),
            "create_album": bool(immich_input.get("create_album", current_immich.get("create_album", False))),
        },
        "auth": {
            "enabled": bool(auth_input.get("enabled", current_auth.get("enabled", False))),
            "username": auth_input.get("username", current_auth.get("username", "airtype")),
            "password": auth_input.get("password") or current_auth.get("password", ""),
            "session_days": auth_input.get("session_days", current_auth.get("session_days", 14)),
        },
        "llm_servers": incoming.get("llm_servers", []),
        "default_llm_server_name": incoming.get("default_llm_server_name") or llm_input.get("name", "default"),
    }
    return _apply_incoming_ai_routes(nested, incoming)


def _apply_incoming_ai_routes(nested: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    """Settings sends one route list; local routes become [[webui.llm-server]]."""
    if isinstance(incoming.get("ai_steps"), dict):
        nested["ai_steps"] = ai_routes.normalize_steps(incoming["ai_steps"])
    routes = incoming.get("ai_routes")
    if not isinstance(routes, list):
        return nested
    nested["ai_routes"] = routes
    local_routes = [
        {key: value for key, value in route.items() if key != "type"}
        for route in routes
        if isinstance(route, dict)
        and str(route.get("type") or ai_routes.LOCAL_ROUTE_TYPE) == ai_routes.LOCAL_ROUTE_TYPE
        and str(route.get("name") or "").strip()
    ]
    if not local_routes:
        return nested
    default_name = str(nested.get("default_llm_server_name") or "")
    selected = next((route for route in local_routes if route.get("name") == default_name), local_routes[0])
    nested["llm_servers"] = local_routes
    nested["default_llm_server_name"] = str(selected.get("name"))
    nested["llm"] = {**nested.get("llm", {}), **selected}
    return nested


def _settings_for_whisper_action(incoming: Dict[str, Any]) -> Dict[str, Any]:
    current = _read_app_settings()
    current_whisper = current.get("whisper", {})
    current_whisper = current_whisper if isinstance(current_whisper, dict) else {}
    requested = normalize_app_settings(_settings_request_to_nested(incoming or {}))
    requested_whisper = requested.get("whisper", {})
    requested_whisper = requested_whisper if isinstance(requested_whisper, dict) else {}

    merged_whisper = dict(current_whisper)
    for key, value in requested_whisper.items():
        if value not in ("", None):
            merged_whisper[key] = value

    requested["whisper"] = normalize_app_settings({"whisper": merged_whisper})["whisper"]
    return requested


OPENAI_ASR_STATUS_TTL_SECONDS = 8.0
OPENAI_ASR_STATUS_TIMEOUT_SECONDS = 3.0
_openai_asr_status_cache: Dict[str, Any] = {"key": None, "at": 0.0, "result": None}
_openai_asr_status_lock = threading.Lock()


def _openai_asr_status() -> Optional[Dict[str, Any]]:
    """Top-bar ASR badge when the openai-asr backend (e.g. oMLX) is selected.

    Returns None when whisper.cpp is selected (caller falls back to the managed
    whisper-server state). Otherwise probes GET /v1/models with the llm-server's
    key, like /api/asr-openai/test, and reports running=True when the configured
    ASR model is listed. The probe result is cached for a few seconds because
    the badge polls every 10s.
    """
    runtime = transcriber._openai_asr_runtime()
    if not runtime:
        return None
    server = runtime.get("server") or {}
    endpoint = str(server.get("endpoint") or "").strip()
    api_key = str(server.get("api_key") or "")
    model = str(runtime.get("model") or "")
    base = {
        "ok": True,
        "mode": "openai-asr",
        "model": model,
        "server": str(server.get("name") or runtime.get("llm_server_name") or ""),
        "server_args": "",
        "pid": None,
    }
    if not endpoint:
        return {**base, "running": False, "endpoint": "", "detail": "ASR llm-server has no endpoint"}

    cache_key = (endpoint, model, hashlib.sha256(api_key.encode("utf-8")).hexdigest())
    now = time.monotonic()
    with _openai_asr_status_lock:
        cached = _openai_asr_status_cache
        if cached["key"] == cache_key and now - cached["at"] < OPENAI_ASR_STATUS_TTL_SECONDS:
            return dict(cached["result"])

    listed = False
    detail = ""
    try:
        payload = _http_json_with_timeout(
            "GET", ai_routes.openai_api_url(endpoint, "/models"), OPENAI_ASR_STATUS_TIMEOUT_SECONDS, None, api_key or None
        )
        model_ids = [
            str(item.get("id"))
            for item in (payload.get("data", []) if isinstance(payload, dict) else [])
            if isinstance(item, dict) and item.get("id")
        ]
        listed = bool(model) and model in model_ids
        detail = f"{model} is available" if listed else f"reachable, but {model} is not listed"
    except Exception as error:
        detail = " ".join(str(error).split())[:200] or type(error).__name__

    result = {**base, "running": listed, "endpoint": endpoint if listed else "", "detail": detail}
    with _openai_asr_status_lock:
        _openai_asr_status_cache.update({"key": cache_key, "at": time.monotonic(), "result": dict(result)})
    return result


@app.get("/api/whisper-server/status")
async def whisper_server_status():
    openai_status = await asyncio.to_thread(_openai_asr_status)
    if openai_status is not None:
        return openai_status
    return {"ok": True, **transcriber.status()}


@app.post("/api/whisper-server/restart")
async def restart_whisper_server(request: AppSettingsRequest):
    nested = _settings_request_to_nested(request.settings or {})
    proposed_settings = _settings_for_whisper_action(request.settings or {})
    whisper_settings = proposed_settings.get("whisper", {})
    remote_endpoint = str(whisper_settings.get("remote_endpoint") or "").strip()

    if remote_endpoint:
        settings = _write_app_settings(nested)
        transcriber.shutdown()
        return {
            "ok": True,
            "mode": "remote",
            "running": False,
            "endpoint": remote_endpoint,
            "settings": settings,
            "message": "Saved settings. External whisper-server endpoint will be used on the next transcription.",
        }

    model_path = _whisper_model_path_from_settings(whisper_settings)
    if not model_path:
        raise HTTPException(
            status_code=400,
            detail="Set model_dir and model_filename before restarting a local whisper-server.",
        )
    if not os.path.exists(model_path):
        raise HTTPException(status_code=400, detail=f"Whisper model not found: {model_path}")

    configured_server_bin = str(whisper_settings.get("server_bin") or "").strip()
    server_bin = os.path.expanduser(configured_server_bin) if configured_server_bin else transcriber.server_binary
    if not server_bin:
        raise HTTPException(
            status_code=400,
            detail="whisper-server executable not found. Set server_bin in [webui.whisper-server].",
        )
    if not os.path.exists(server_bin):
        raise HTTPException(status_code=400, detail=f"whisper-server executable not found: {server_bin}")

    settings = _write_app_settings(nested)
    transcriber.shutdown()

    try:
        ready_endpoint = transcriber._ensure_local_server(
            model_path,
            str(whisper_settings.get("server_args") or ""),
            None,
        )
    except WhisperCppNotConfigured as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not restart whisper-server: {exc}") from exc

    return {
        "ok": True,
        "mode": "local",
        "running": True,
        "endpoint": ready_endpoint,
        "model": model_path,
        "server_bin": server_bin,
        "settings": settings,
        "message": f"Restarted local whisper-server at {ready_endpoint}.",
    }


@app.post("/api/whisper-server/test")
async def test_whisper_server(request: AppSettingsRequest):
    settings = _settings_for_whisper_action(request.settings or {})
    whisper_settings = settings.get("whisper", {})
    model_path = _whisper_model_path_from_settings(whisper_settings)
    remote_endpoint = str(whisper_settings.get("remote_endpoint") or "").strip()

    if remote_endpoint:
        test_url = remote_endpoint.rstrip("/")
        try:
            with urllib.request.urlopen(test_url, timeout=3) as response:
                return {
                    "ok": True,
                    "mode": "remote",
                    "endpoint": remote_endpoint,
                    "status": response.status,
                    "message": f"Connected to whisper-server at {remote_endpoint}.",
                }
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return {
                    "ok": True,
                    "mode": "remote",
                    "endpoint": remote_endpoint,
                    "status": exc.code,
                    "message": f"Connected to whisper-server at {remote_endpoint}.",
                }
            raise HTTPException(status_code=502, detail=f"whisper-server returned HTTP {exc.code}") from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Could not connect to whisper-server: {exc}") from exc

    if not model_path:
        raise HTTPException(
            status_code=400,
            detail="Set model_dir and model_filename before testing a local whisper-server.",
        )
    if not os.path.exists(model_path):
        raise HTTPException(status_code=400, detail=f"Whisper model not found: {model_path}")

    server_bin = transcriber.server_binary
    if not server_bin:
        raise HTTPException(
            status_code=400,
            detail="whisper-server executable not found. Set server_bin in [webui.whisper-server].",
        )
    if not os.path.exists(server_bin):
        raise HTTPException(status_code=400, detail=f"whisper-server executable not found: {server_bin}")

    try:
        ready_endpoint = transcriber._ensure_local_server(
            model_path,
            str(whisper_settings.get("server_args") or ""),
            None,
        )
    except WhisperCppNotConfigured as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not start whisper-server: {exc}") from exc

    return {
        "ok": True,
        "mode": "local",
        "endpoint": ready_endpoint,
        "model_path": model_path,
        "server_bin": server_bin,
        "message": f"Local whisper-server is running at {ready_endpoint}.",
    }


@app.post("/api/asr-openai/test")
async def test_asr_openai(request: AppSettingsRequest):
    """Check the OpenAI-format ASR server: GET /v1/models with the llm-server's key."""
    incoming = request.settings or {}
    asr = normalize_asr_openai(incoming.get("asr_openai") or _read_app_settings().get("asr_openai"))
    server = _asr_openai_server(asr["llm_server_name"], incoming)
    if not server or not str(server.get("endpoint") or "").strip():
        return {"ok": False, "error": f"llm-server '{asr['llm_server_name']}' has no endpoint"}
    url = ai_routes.openai_api_url(str(server["endpoint"]), "/models")
    try:
        payload = await asyncio.to_thread(
            _http_json_with_timeout, "GET", url, 10, None, str(server.get("api_key") or "") or None
        )
    except Exception as error:
        return {"ok": False, "error": " ".join(str(error).split())[:300] or type(error).__name__}
    model_ids = [
        str(item.get("id"))
        for item in payload.get("data", [])
        if isinstance(item, dict) and item.get("id")
    ]
    listed = asr["model"] in model_ids
    detail = (
        f"{asr['model']} is available ({len(model_ids)} models)"
        if listed
        else f"reachable, but {asr['model']} is not listed ({len(model_ids)} models)"
    )
    return {
        "ok": listed,
        "reachable": True,
        "model": asr["model"],
        "model_listed": listed,
        "models_count": len(model_ids),
        "server": server.get("name", ""),
        "detail": detail,
        "error": "" if listed else detail,
    }


def _asr_openai_server(name: str, incoming: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Resolve the ASR llm-server: unsaved Settings edits first, then the saved config."""
    saved = find_llm_server(_read_backend_llm_servers()[0], name)
    routes = incoming.get("ai_routes")
    if isinstance(routes, list):
        local = [
            route
            for route in routes
            if isinstance(route, dict)
            and str(route.get("type") or ai_routes.LOCAL_ROUTE_TYPE) == ai_routes.LOCAL_ROUTE_TYPE
        ]
        edited = find_llm_server(local, name)
        if edited:
            if not edited.get("api_key") and saved:
                edited["api_key"] = saved.get("api_key", "")
            return edited
    return saved


@app.get("/api/configurations")
async def list_configurations():
    return {"configurations": configurations}


@app.post("/api/configurations")
async def create_configuration(name: str):
    config = {
        "id": len(configurations) + 1,
        "name": name,
        "created_at": "2026-05-31"
    }
    configurations.append(config)
    return {"configuration": config}


@app.post("/api/transcribe")
async def transcribe_audio(
    file: UploadFile = File(None),
    model: Optional[str] = Form(None),
    whisper_endpoint: Optional[str] = Form(None),
    language: Optional[str] = Form(None),
    temperature: Optional[float] = Form(None),
    beam_size: Optional[int] = Form(None),
    record_type: Optional[str] = Form(None)
):
    """
    Transcribe audio file using Whisper
    """
    endpoint_started_at = time.monotonic()
    if not file:
        raise HTTPException(status_code=400, detail="No audio file provided")

    selected_record_type = _select_direct_record_type(
        record_type,
        file.filename,
        file.content_type,
        beam_size,
    )

    if not _is_supported_media(file.content_type, file.filename):
        raise HTTPException(
            status_code=400,
            detail="Invalid file type. Please upload an audio or video file."
        )

    # Save uploaded file temporarily
    read_started_at = time.monotonic()
    content = await file.read()
    read_upload_ms = _elapsed_ms(read_started_at)
    write_started_at = time.monotonic()
    with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(file.filename)[1]) as temp_file:
        temp_file.write(content)
        temp_path = temp_file.name
    write_temp_ms = _elapsed_ms(write_started_at)

    try:
        settings_started_at = time.monotonic()
        options = _settings_transcribe_options(
            model,
            whisper_endpoint,
            language,
            temperature,
            beam_size,
        )
        settings_ms = _elapsed_ms(settings_started_at)
        transcribe_started_at = time.monotonic()
        result = transcriber.transcribe(
            source_path=temp_path,
            **options,
        )
        if selected_record_type == IME_RECORD_TYPE:
            result = _mark_ime_transcription_as_raw_asr(result)
        transcribe_ms = _elapsed_ms(transcribe_started_at)
        timing = result.setdefault("debug", {}).setdefault("timing_ms", {})
        timing.update(
            {
                "endpoint_read_upload": read_upload_ms,
                "endpoint_write_temp": write_temp_ms,
                "endpoint_settings": settings_ms,
                "endpoint_transcriber": transcribe_ms,
                "endpoint_total": _elapsed_ms(endpoint_started_at),
            }
        )
        _print_timing("/api/transcribe timing", timing)
        _write_direct_transcription_record(
            record_type=selected_record_type,
            source_name=file.filename or "uploaded media",
            source_type=file.content_type or "unknown",
            source_bytes=content,
            request_info=_settings_request_info(
                {
                    "kind": "upload",
                    "record_type": selected_record_type,
                    "filename": file.filename or "uploaded media",
                    "content_type": file.content_type or "unknown",
                },
                options,
            ),
            result={"success": True, **result},
        )

        return {"success": True, **result}

    except WhisperCppNotConfigured as e:
        raise HTTPException(status_code=503, detail=str(e))

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Transcription failed: {str(e)}")

    finally:
        # Clean up temp file
        if os.path.exists(temp_path):
            os.unlink(temp_path)


@app.post("/api/transcribe/ime")
async def transcribe_ime_audio(
    file: UploadFile = File(None),
    model: Optional[str] = Form(None),
    whisper_endpoint: Optional[str] = Form(None),
    language: Optional[str] = Form(None),
    temperature: Optional[float] = Form(None),
    beam_size: Optional[int] = Form(None),
):
    return await transcribe_audio(
        file=file,
        model=model,
        whisper_endpoint=whisper_endpoint,
        language=language,
        temperature=temperature,
        beam_size=beam_size,
        record_type=IME_RECORD_TYPE,
    )


@app.post("/api/transcribe/jobs")
async def create_transcription_job(
    file: UploadFile = File(None),
    model: Optional[str] = Form(None),
    whisper_endpoint: Optional[str] = Form(None),
    language: Optional[str] = Form(None),
    temperature: Optional[float] = Form(None),
    beam_size: Optional[int] = Form(None),
    notes: str = Form(""),
):
    if not file:
        raise HTTPException(status_code=400, detail="No audio or video file provided")

    if not _is_supported_media(file.content_type, file.filename):
        raise HTTPException(
            status_code=400,
            detail="Invalid file type. Please upload an audio or video file."
        )

    content = await file.read()
    options = _settings_transcribe_options(
        model,
        whisper_endpoint,
        language,
        temperature,
        beam_size,
    )

    job_id = _create_job(
        file.filename or "uploaded media",
        source_size=len(content),
        source_type=file.content_type or "unknown",
        request_info=_settings_request_info({
            "kind": "upload",
            "filename": file.filename or "uploaded media",
            "content_type": file.content_type or "unknown",
        }, options),
    )
    clip_request_id = _attach_clip_request(job_id, "voice", file.filename or "uploaded media", notes=notes)
    temp_path = os.path.join(_job_dir(job_id), f"source{os.path.splitext(file.filename or '')[1] or '.media'}")
    with open(temp_path, "wb") as temp_file:
        temp_file.write(content)
    _update_job_source(job_id, temp_path)
    transcription_jobs[job_id]["progress"] = 8
    transcription_jobs[job_id]["message"] = "Upload complete. Waiting for transcription worker"
    executor.submit(
        _run_transcription_job,
        job_id,
        temp_path,
        options,
    )
    return {"job_id": job_id, "clip_request_id": clip_request_id, **_public_job(transcription_jobs[job_id])}


@app.post("/api/local-llm/models")
async def list_local_models(request: LocalModelsRequest):
    try:
        if request.provider == "ollama":
            payload = _http_json("GET", _join_url(request.endpoint, "/api/tags"), api_key=request.api_key)
            models = []
            for model in payload.get("models", []):
                name = model.get("name", "")
                if not name:
                    continue

                model_details = _ollama_model_details(request.endpoint, name, request.api_key)
                models.append(
                    {
                        "name": name,
                        "size": model.get("size"),
                        "modified_at": model.get("modified_at"),
                        "context_length": _model_context_length(model_details.get("model_info", {})),
                        "context_source": "ollama model metadata",
                        "configured_context_length": _configured_context_length(model_details.get("parameters")),
                    }
                )
            _patch_config_llm_models_for_endpoint(request.provider, request.endpoint, [model["name"] for model in models])
            return {
                "models": models
            }

        if request.provider == "llama.cpp":
            models = _llamacpp_models(request.endpoint, request.api_key)
            _patch_config_llm_models_for_endpoint(request.provider, request.endpoint, [model["name"] for model in models])
            return {"models": models}

        models_url = request.endpoint.rstrip("/") if request.endpoint.rstrip("/").endswith("/v1/models") else _join_url(request.endpoint, "/v1/models")
        payload = _http_json("GET", models_url, api_key=request.api_key)
        models = [{"name": model.get("id", "")} for model in payload.get("data", []) if model.get("id")]
        _patch_config_llm_models_for_endpoint(request.provider, request.endpoint, [model["name"] for model in models])
        return {"models": models}

    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not load local models: {str(e)}")


class AiRouteTestRequest(BaseModel):
    route: Dict[str, Any] = {}


@app.post("/api/ai-routes/test")
async def test_ai_route(request: AiRouteTestRequest):
    """Cheap reachability check for one route from the Settings form (saved or not)."""
    route = request.route if isinstance(request.route, dict) else {}
    try:
        detail = await asyncio.to_thread(_test_ai_route, route)
        return {"ok": True, "detail": detail}
    except Exception as error:
        return {"ok": False, "error": " ".join(str(error).split())[:300] or type(error).__name__}


def _test_ai_route(route: Dict[str, Any]) -> str:
    route_type = str(route.get("type") or ai_routes.LOCAL_ROUTE_TYPE)
    if route_type == "grok-cli":
        normalized = ai_routes.normalize_cloud_route({**route, "name": route.get("name") or "test"}) or {}
        binary = os.path.expanduser(str(normalized.get("bin") or ""))
        if not binary or not os.path.isfile(binary):
            raise ValueError(f"grok binary not found: {binary or '(empty)'}")
        if not os.access(binary, os.X_OK):
            raise ValueError(f"grok binary is not executable: {binary}")
        completed = subprocess.run(
            [binary, "--no-auto-update", "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if completed.returncode != 0:
            raise ValueError(f"grok --version exited {completed.returncode}: {(completed.stderr or completed.stdout).strip()[:200]}")
        return (completed.stdout or "").strip().splitlines()[0] if completed.stdout.strip() else "grok CLI found"
    if route_type in cli_routes.CLI_ROUTE_TYPES:
        normalized = ai_routes.normalize_cloud_route({**route, "name": route.get("name") or "test"}) or {}
        return cli_routes.probe_cli_route(normalized)
    if route_type in ai_routes.API_ROUTE_TYPES:
        normalized = ai_routes.normalize_cloud_route({**route, "name": route.get("name") or "test"}) or {}
        api_key = normalized.get("api_key") or ""
        if not api_key:
            # The form leaves a saved key blank; look it up by route name.
            saved = next(
                (item for item in ai_routes.read_ai_config(CONFIG_PATH)["routes"] if item.get("name") == route.get("name")),
                {},
            )
            api_key = saved.get("api_key") or ""
        if not api_key:
            raise ValueError("no API key set")
        try:
            payload = _http_json_with_timeout(
                "GET", ai_routes.openai_api_url(normalized["endpoint"], "/models"), 10, api_key=api_key
            )
        except ValueError as error:
            if re.search(r"HTTP (400|401|403)\b", str(error)):
                raise ValueError(f"API key rejected ({str(error).split(' from ')[0]})") from error
            raise
        model_ids = [str(item.get("id")) for item in payload.get("data", []) if isinstance(item, dict) and item.get("id")]
        # Gemini lists ids as "models/gemini-…".
        model_ids = [model_id.removeprefix("models/") for model_id in model_ids]
        model = str(normalized.get("model") or "")
        if model and model_ids and model not in model_ids:
            return f"{len(model_ids)} models; {model} not listed"
        return f"{len(model_ids)} models available" if model_ids else "API reachable"
    provider = str(route.get("provider") or "llama.cpp")
    endpoint = str(route.get("endpoint") or "")
    _check_local_llm_health(provider, endpoint, str(route.get("api_key") or "") or None)
    return f"{provider} reachable"


@app.post("/api/local-llm/health")
async def local_llm_health(request: LocalModelsRequest):
    try:
        _check_local_llm_health(request.provider, request.endpoint, request.api_key)
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Local LLM health check failed: {str(e)}")


@app.post("/api/local-llm/all-models")
async def list_all_local_models():
    try:
        config = read_config(CONFIG_PATH)
        webui = config.get("webui", {})
        servers = webui.get("llm-server", [])
        if not isinstance(servers, list):
            return {"models": []}

        all_models: list[dict] = []
        seen: set[tuple[str, str]] = set()
        models_by_server: dict[str, list[str]] = {}
        for server in servers:
            if not isinstance(server, dict):
                continue
            server_name = str(server.get("name", "") or "")
            provider = server.get("provider", "")
            endpoint = server.get("endpoint", "")
            api_key = server.get("api_key") or server.get("api-key") or None
            if not provider or not endpoint:
                continue
            try:
                payload = await list_local_models(LocalModelsRequest(provider=provider, endpoint=endpoint, api_key=api_key))
                for m in payload.get("models", []):
                    name = m.get("name", "")
                    key = (server_name, name)
                    if name and key not in seen:
                        seen.add(key)
                        models_by_server.setdefault(server_name, []).append(name)
                        all_models.append({**m, "server": server_name})
            except Exception:
                continue
        _patch_config_llm_models(models_by_server)
        return {"models": all_models}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not load all models: {str(e)}")


def _patch_config_llm_models(models_by_server: dict[str, list[str]]) -> None:
    if not models_by_server:
        return
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as config_file:
            document = json.load(config_file)
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(document, dict):
        return
    webui = document.get("webui")
    if not isinstance(webui, dict):
        return
    servers = webui.get("llm-server")
    if not isinstance(servers, list):
        return
    for server in servers:
        if not isinstance(server, dict):
            continue
        name = str(server.get("name") or "")
        model_names = models_by_server.get(name)
        if model_names is None:
            continue
        server["models"] = list(model_names)
        selected = server.get("selected-model") or server.get("default_model") or server.get("model") or ""
        if not selected and model_names:
            server["selected-model"] = model_names[0]
        server.pop("model", None)
        server.pop("default_model", None)
    with open(CONFIG_PATH, "w", encoding="utf-8") as config_file:
        json.dump(document, config_file, indent=2, ensure_ascii=False)
        config_file.write("\n")


def _patch_config_llm_models_for_endpoint(provider: str, endpoint: str, model_names: list[str]) -> None:
    config = read_config(CONFIG_PATH)
    webui = config.get("webui", {})
    servers = webui.get("llm-server", []) if isinstance(webui, dict) else []
    if not isinstance(servers, list):
        return

    requested_endpoint = _llm_base_endpoint(endpoint)
    models_by_server: dict[str, list[str]] = {}
    for server in servers:
        if not isinstance(server, dict):
            continue
        if server.get("provider") != provider:
            continue
        if _llm_base_endpoint(str(server.get("endpoint", ""))) != requested_endpoint:
            continue
        server_name = str(server.get("name", "") or "")
        if server_name:
            models_by_server[server_name] = model_names
    _patch_config_llm_models(models_by_server)


@app.post("/api/local-llm/chat")
async def chat_with_local_model(request: LocalChatRequest):
    try:
        if not request.model:
            raise ValueError("Model is required.")
        if not request.prompt.strip():
            raise ValueError("Prompt is required.")
        return {"response": _local_chat_response(_request_with_thinking_step(request))}

    except Exception as e:
        append_service_log(
            "webui",
            "local LLM request failed: "
            f"provider={request.provider} "
            f"endpoint={_llm_base_endpoint(request.endpoint)} "
            f"model={request.model or ''} "
            f"error={e}",
        )
        raise HTTPException(status_code=502, detail=f"LLM request failed: {str(e)}")


@app.post("/api/transcribe/url/jobs")
async def create_url_transcription_job(request: UrlTranscribeRequest):
    parsed = urllib.parse.urlparse(request.url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")

    options = _settings_transcribe_options(
        request.model,
        request.whisper_endpoint,
        request.language,
        request.temperature,
        request.beam_size,
    )
    job_id = _create_job(
        request.url,
        source_size=None,
        source_type="remote url",
        request_info=_settings_request_info({
            "kind": "url",
            "url": request.url,
        }, options),
    )
    clip_request_id = _attach_clip_request(job_id, "voice", request.url)
    temp_path = os.path.join(_job_dir(job_id), f"source{os.path.splitext(parsed.path)[1] or '.media'}")
    _update_job_source(job_id, temp_path)
    executor.submit(
        _run_url_transcription_job,
        job_id,
        request.url,
        temp_path,
        options,
    )
    return {"job_id": job_id, "clip_request_id": clip_request_id, **_public_job(transcription_jobs[job_id])}


@app.get("/api/transcribe/jobs/{job_id}")
async def get_transcription_job(job_id: str):
    job = transcription_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Transcription job not found")
    return {"job_id": job_id, **_public_job(job)}


@app.get("/api/transcribe/records")
async def list_transcription_records(record_type: Optional[str] = None):
    return {"records": _list_transcription_records(record_type)}


@app.get("/api/stats")
async def get_usage_stats(days: int = 30):
    """Dashboard numbers: captures by site, failures, IME and LLM usage."""
    days = max(7, min(int(days or 30), 365))
    return await asyncio.to_thread(usage_stats.compute_stats, WEBUI_DATA_DIR, days=days)


@app.get("/api/transcribe/records/{job_id}")
async def get_transcription_record(job_id: str, record_type: Optional[str] = None):
    record = _read_transcription_record(job_id, record_type)
    if not record:
        raise HTTPException(status_code=404, detail="Transcript record not found")
    return {"record": record}


@app.post("/api/transcribe/records/{job_id}/article")
async def create_transcription_article(job_id: str, request: ArticleRequest, record_type: Optional[str] = None):
    record = _read_transcription_record(job_id, record_type)
    if not record:
        raise HTTPException(status_code=404, detail="Transcript record not found")

    existing = record.get("article") if isinstance(record.get("article"), dict) else {}
    existing_text = str(existing.get("text") or "").strip()
    if existing_text and not request.force:
        return {"article": existing}

    transcript_text = _record_transcript_text(record)
    if not transcript_text:
        raise HTTPException(status_code=400, detail="Transcript text is empty")

    try:
        article = _generate_transcription_article(record, existing, transcript_text)
    except ValueError as e:
        append_service_log("webui", f"Local LLM article generation skipped: {e}")
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        append_service_log("webui", f"Local LLM article generation failed: {e}")
        raise HTTPException(status_code=502, detail=f"Local LLM article generation failed: {str(e)}")

    record["article"] = article
    record["updated_at"] = article["updated_at"]
    _save_transcription_record(job_id, record, record_type)
    return {"article": article}


@app.get("/api/transcribe/records/{job_id}/media")
async def get_transcription_record_media(request: Request, job_id: str, record_type: Optional[str] = None):
    if not _is_valid_record_id(job_id):
        raise HTTPException(status_code=404, detail="Transcript media not found")

    record = _read_transcription_record(job_id, record_type)
    source = record.get("source") if record else None
    source_path = source.get("path") if source else None
    if (
        not source_path
        or not os.path.exists(source_path)
        or not _is_job_stored_source(job_id, source_path)
    ):
        raise HTTPException(status_code=404, detail="Transcript media not found")

    media_type = _record_source_media_type(source, source_path)
    return _media_file_response(source_path, media_type, request.headers.get("range"))


@app.patch("/api/transcribe/records/{job_id}")
async def update_transcription_record(job_id: str, request: RecordUpdateRequest, record_type: Optional[str] = None):
    record = _update_transcription_record(job_id, request.title, record_type)
    if not record:
        raise HTTPException(status_code=404, detail="Transcript record not found")
    return {"record": record}


@app.delete("/api/transcribe/records/{job_id}")
async def delete_transcription_record(job_id: str, record_type: Optional[str] = None):
    if not _delete_transcription_record(job_id, record_type):
        raise HTTPException(status_code=404, detail="Transcript record not found")
    return {"deleted": True}


@app.post("/api/transcribe/jobs/{job_id}/cancel")
async def cancel_transcription_job(job_id: str):
    job = transcription_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Transcription job not found")

    if job["status"] in {"completed", "failed", "cancelled"}:
        return {"job_id": job_id, **_public_job(job)}

    job["cancel_event"].set()
    process = job.get("process")
    if process and process.poll() is None:
        process.terminate()
    _update_job(job_id, status="cancelled", progress=100, message="Stopped by user")
    return {"job_id": job_id, **_public_job(job)}


@app.post("/api/transcribe/url")
async def transcribe_from_url(request: UrlTranscribeRequest):
    parsed = urllib.parse.urlparse(request.url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")

    suffix = os.path.splitext(parsed.path)[1] or ".media"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
        temp_path = temp_file.name

    try:
        options = _settings_transcribe_options(
            request.model,
            request.whisper_endpoint,
            request.language,
            request.temperature,
            request.beam_size,
        )
        _download_url(request.url, temp_path)
        result = transcriber.transcribe(
            source_path=temp_path,
            **options,
        )
        return {"success": True, **result}

    except WhisperCppNotConfigured as e:
        raise HTTPException(status_code=503, detail=str(e))

    except urllib.error.URLError as e:
        raise HTTPException(status_code=400, detail=f"Could not download URL: {e}")

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Transcription failed: {str(e)}")

    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


LINKEDIN_COOKIES_PATH = os.path.join(WEBUI_DATA_DIR, "cookies.txt")


def _linkedin_cookies_path() -> str:
    """Netscape cookies file for members-only LinkedIn posts.

    The Settings cookies file ([webui.yt-dlp] cookies, shared with Threads and
    yt-dlp) wins when set. Otherwise ``<data dir>/cookies.txt`` is used, so
    LinkedIn cookies can be added without switching yt-dlp off
    cookies-from-browser or Threads off its saved browser session.
    """
    ytdlp_settings = _read_backend_config_settings().get("ytdlp", {})
    configured = str(ytdlp_settings.get("cookies") or "").strip()
    if configured:
        return configured
    return LINKEDIN_COOKIES_PATH if os.path.exists(LINKEDIN_COOKIES_PATH) else ""


def _load_public_post(url: str) -> dict[str, Any]:
    """Public Open Graph preview for a post URL. Raises ValueError on failure."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("URL must start with http:// or https://")

    if linkedin_post.is_linkedin_post_url(url):
        # The Open Graph preview truncates LinkedIn posts; read the guest page instead.
        try:
            return linkedin_post.fetch_linkedin_post(url.strip(), cookies_path=_linkedin_cookies_path())
        except linkedin_post.LinkedInPostError as error:
            raise ValueError(str(error)) from error

    if instagram_weaver.is_instagram_post_url(url):
        return _load_instagram_post(url.strip())

    if facebook_post.is_facebook_post_url(url):
        # Open Graph on Facebook has no post text; read the logged-out page data instead.
        try:
            return facebook_post.fetch_facebook_post(url.strip())
        except facebook_post.FacebookPostError as error:
            raise ValueError(str(error)) from error

    try:
        fetch_request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; AirType Post Weaver/1.0)",
                "Accept": "text/html,application/xhtml+xml",
            },
        )
        with urllib.request.urlopen(fetch_request, timeout=15) as response:
            raw_html = response.read(1_500_000)
            content_type = response.headers.get_content_type()
    except urllib.error.HTTPError as error:
        raise ValueError(f"Could not open post: {error.reason}") from error
    except urllib.error.URLError as error:
        raise ValueError(f"Could not open post: {error.reason}") from error

    if content_type not in {"text/html", "application/xhtml+xml"}:
        raise ValueError("The URL did not return a web page")

    page = raw_html.decode("utf-8", errors="replace")

    def meta_values(*names: str) -> list[str]:
        values: list[str] = []
        for name in names:
            matches = re.findall(
                rf'<meta[^>]+(?:property|name)=["\']{re.escape(name)}["\'][^>]+content=["\']([^"\']+)',
                page,
                flags=re.IGNORECASE,
            ) + re.findall(
                rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(name)}["\']',
                page,
                flags=re.IGNORECASE,
            )
            for match in matches:
                value = html.unescape(match).strip()
                if value and value not in values:
                    values.append(value)
        return values

    def meta_value(*names: str) -> str:
        return next(iter(meta_values(*names)), "")

    title = meta_value("og:title", "twitter:title")
    text = meta_value("og:description", "twitter:description", "description")
    if not text:
        raise ValueError("This site did not expose post text.")
    media_urls = meta_values(
        "og:image", "og:image:url", "og:image:secure_url", "og:video", "og:video:url",
        "og:video:secure_url", "twitter:image", "twitter:player:stream",
    )
    return {
        "kind": "post",
        "url": url,
        "title": title,
        "text": text,
        "media_urls": media_urls,
        "markdown": posts_to_markdown(
            [{"text": text, "url": url, "media_urls": media_urls}]
        ),
        "guid": note_guid_for_source(url),
        "source_id": canonical_source_id(url),
    }


def _load_instagram_post(url: str) -> dict[str, Any]:
    """Caption, photos and videos of an Instagram post/reel for Capture Post.

    Public posts are read without cookies; the yt-dlp cookies from Settings are
    only tried when that fails (login-only posts). Videos are returned
    separately so the post pipeline can Whisper them into the same note.
    """
    ytdlp_settings = _read_backend_config_settings().get("ytdlp", {})
    cookies_path = os.path.expanduser(str(ytdlp_settings.get("cookies") or "").strip())
    cookies_browser = str(ytdlp_settings.get("cookies_from_browser") or "").strip()
    try:
        post = instagram_weaver.fetch_instagram_post(
            url,
            cookies_path=cookies_path if cookies_path and os.path.exists(cookies_path) else "",
            cookies_from_browser=cookies_browser,
        )
    except instagram_weaver.InstagramCaptureError as error:
        raise ValueError(str(error)) from error
    text = str(post.get("text") or "").strip()
    image_urls = [item for item in post.get("image_urls") or [] if item]
    videos = [
        {"post_url": post["url"], "video_url": str(video.get("video_url") or "")}
        for video in post.get("videos") or []
        if video.get("video_url") and video.get("has_audio", True)
    ]
    author = str(post.get("author") or "")
    if not text and not image_urls and not videos:
        raise ValueError("This Instagram post has no caption, photos or video.")
    body = text or (f"Instagram post by @{author}" if author else "Instagram post")
    return {
        "kind": "post",
        "url": url,
        "post_url": post["url"],
        "title": "",
        "author": author,
        "text": body,
        "media_urls": image_urls,
        "videos": videos,
        "markdown": posts_to_markdown([{"text": body, "url": post["url"], "media_urls": image_urls}]),
        "guid": note_guid_for_source(url),
        "source_id": canonical_source_id(url),
    }


@app.post("/api/post-weaver/import")
async def import_social_post(request: PostImportRequest):
    """Fetch the public preview text for a social post URL."""
    try:
        return _load_public_post(request.url)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.get("/api/clip/id")
async def get_clip_id(url: str):
    """UUID v5 and canonical source id for a clip URL."""
    source_id = canonical_source_id(url)
    if not source_id:
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://.")
    return {"url": url, "source_id": source_id, "guid": note_guid_for_source(url)}


def _clip_chat(system: str, prompt: str, step: str = "") -> str:
    settings = _read_app_settings()
    llm = settings.get("llm", {}) if isinstance(settings.get("llm"), dict) else {}
    model = str(llm.get("model") or llm.get("selected_model") or "").strip()
    if not model:
        models = llm.get("models")
        if isinstance(models, list):
            model = next((str(candidate).strip() for candidate in models if str(candidate).strip()), "")
    if not model:
        raise ValueError("Local LLM model is not configured")
    return _local_chat_response(
        LocalChatRequest(
            provider=str(llm.get("provider") or "llama.cpp"),
            endpoint=str(llm.get("endpoint") or "http://127.0.0.1:8080"),
            api_key=str(llm.get("api_key") or "") or None,
            model=model,
            system=system,
            prompt=prompt,
            temperature=float(llm.get("temperature", 0.4) or 0.4),
            context_length=int(llm.get("contextLength", 8192) or 8192),
            disable_thinking=bool(llm.get("disable_thinking")),
            step=step,
        )
    )


def _collect_threads_for_clip(url: str) -> dict[str, Any]:
    ytdlp_settings = _read_backend_config_settings().get("ytdlp", {})
    cookies_path = str(ytdlp_settings.get("cookies") or "").strip()
    cookie_header = "" if cookies_path else _threads_storage_cookie_header(url)
    return collect_threads_chain(
        url,
        cookies_path=cookies_path,
        cookie_header=cookie_header,
        storage_state_path=THREADS_STORAGE_STATE_PATH,
    )


POST_VIDEO_MAX_BYTES = 500 * 1024 * 1024


def _transcribe_post_video(post_url: str, video_url: str) -> str:
    """Download one Threads, Instagram or Facebook post video and return its Whisper transcript.

    The CDN URL collected with the post is tried first (it is fresh, and works for
    posts that were read with the saved login). If it fails, the public embed
    downloader used by v-to-text fetches the post's video instead.
    """
    work_dir = tempfile.mkdtemp(prefix="airtype-post-video-")
    try:
        destination = os.path.join(work_dir, "video.mp4")
        media_path = ""
        direct_error: Optional[Exception] = None
        if video_url:
            try:
                media_path = _download_post_video_direct(
                    video_url, destination, POST_VIDEO_MAX_BYTES, referer=_post_video_referer(post_url)
                )
            except Exception as error:  # noqa: BLE001 - fall back to the embed page
                direct_error = error
                append_service_log("webui", f"post video direct download failed; trying embed: {error}")
        if not media_path:
            if post_url and (
                instagram_weaver.is_instagram_post_url(post_url) or facebook_post.is_facebook_video_page(post_url)
            ):
                # Instagram/Facebook CDN links expire; let yt-dlp fetch the post's audio again.
                try:
                    metadata = _download_media_page(post_url, destination, POST_VIDEO_MAX_BYTES, None)
                except Exception as error:
                    raise RuntimeError(
                        "Could not download the video (the post may be private or login-only): "
                        f"{error}"
                    ) from error
                media_path = str(metadata.get("downloaded_path") or destination)
        if not media_path:
            if not (post_url and _is_threads_url(post_url)):
                raise RuntimeError(f"Could not download the video: {direct_error or 'no video URL'}")
            try:
                metadata = _download_threads_embed(post_url, destination, POST_VIDEO_MAX_BYTES, None)
            except Exception as error:
                raise RuntimeError(
                    "Could not download the video (the post may be private or login-only): "
                    f"{error}"
                ) from error
            media_path = str(metadata.get("downloaded_path") or destination)
        options = _settings_transcribe_options(None, None, None, None, None)
        append_service_log("webui", f"post video transcribe start post={post_url}")
        result = transcriber.transcribe(source_path=media_path, **options)
        return str(result.get("text") or "").strip()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _post_video_referer(post_url: str) -> str:
    if post_url and instagram_weaver.is_instagram_post_url(post_url):
        return "https://www.instagram.com/"
    if post_url and facebook_post.is_facebook_host(post_url):
        return "https://www.facebook.com/"
    return "https://www.threads.com/"


def _download_post_video_direct(
    video_url: str, destination: str, max_bytes: int, referer: str = "https://www.threads.com/"
) -> str:
    parsed = urllib.parse.urlparse(video_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Video URL must start with http:// or https://")
    request = urllib.request.Request(video_url, headers={
        "User-Agent": _bilibili_user_agent(),
        "Referer": referer,
    })
    with urllib.request.urlopen(request, timeout=60) as response:
        content_type = str(response.headers.get("Content-Type") or "").lower()
        if content_type and not content_type.startswith(("video/", "application/octet-stream", "binary/")):
            raise RuntimeError(f"Video URL returned {content_type}, not a video")
        _stream_response_to_file(response, destination, max_bytes, None)
    if os.path.getsize(destination) == 0:
        raise RuntimeError("Video URL returned an empty file")
    return destination


def _release_failed_capture(request_id: str, url: str) -> None:
    """Take a failed request's URL back off today's capture list.

    Skipped when the request was a confirmed repeat: that URL was claimed by an
    earlier capture that may have succeeded.
    """
    try:
        record = clip_requests.get(request_id) or {}
        if record.get("duplicate") == "proceeded":
            return
        daily_captures.release(url)
    except Exception as error:
        append_service_log("webui", f"could not release failed capture: {error}")


def _autosave_clip_to_obsidian(request_id: str) -> None:
    try:
        settings = _read_app_settings().get("obsidian") or {}
        obsidian_server.autosave(request_id, settings)
    except Exception as error:
        append_service_log("webui", f"Obsidian auto-save failed for {request_id}: {error}")


def _run_article_clip(request_id: str, url: str) -> None:
    try:
        with _llm_job(request_id):
            clip_pipeline.run_article(request_id, url, settings=_read_app_settings, chat=_clip_chat)
    except Exception as error:
        if not clip_requests.is_cancelled(request_id):
            append_service_log("webui", f"article clip failed: {error}")
            _release_failed_capture(request_id, url)
            clip_requests.update(
                request_id,
                status="failed",
                progress=100,
                message="Failed",
                error=str(error),
                published=True,
            )
    else:
        _autosave_clip_to_obsidian(request_id)


def _run_post_clip(request_id: str, url: str) -> None:
    try:
        with _llm_job(request_id):
            clip_pipeline.run_post(
                request_id,
                url,
                settings=_read_app_settings,
                chat=_clip_chat,
                collect_threads=_collect_threads_for_clip,
                fetch_public_post=_load_public_post,
                transcribe_video=_transcribe_post_video,
            )
    except Exception as error:
        if not clip_requests.is_cancelled(request_id):
            append_service_log("webui", f"post clip failed: {error}")
            _release_failed_capture(request_id, url)
            clip_requests.update(
                request_id,
                status="failed",
                progress=100,
                message="Failed",
                error=str(error),
                published=True,
            )
    else:
        _autosave_clip_to_obsidian(request_id)


@app.get("/api/clip-requests")
def list_clip_requests(request: Request):
    # Sync handler: runs in the threadpool, so a cold build never blocks the event loop.
    # The body is cached in clip_requests until the pending list changes; the ETag
    # lets a page refresh get 304 instead of re-downloading the whole list.
    accepts_gzip = "gzip" in (request.headers.get("accept-encoding") or "").lower()
    etag, body = clip_requests.pending_response_body(compress=accepts_gzip)
    headers = {"ETag": etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
    if_none_match = request.headers.get("if-none-match") or ""
    if etag and etag in [item.strip() for item in if_none_match.split(",")]:
        return Response(status_code=304, headers=headers)
    if accepts_gzip:
        headers["Content-Encoding"] = "gzip"
    return Response(content=body, media_type="application/json", headers=headers)


@app.get("/api/history")
async def list_download_history(q: str = "", page: int = 1, page_size: int = 100):
    """Finished downloads from SQLite. ``q`` is a space-separated keyword filter."""
    return await asyncio.to_thread(download_history.search, q, page=page, page_size=page_size)


@app.get("/api/clip-requests/{request_id}")
async def get_clip_request(request_id: str):
    record = clip_requests.get(request_id)
    if not record:
        raise HTTPException(status_code=404, detail="Clip request not found")
    return record


@app.post("/api/clip-requests")
async def create_clip_request(request: ClipCreateRequest):
    try:
        return _submit_clip_url(
            request.url,
            notes=request.notes,
            confirm_duplicate=request.confirm_duplicate,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


def _record_duplicate_cancelled(url: str, notes: str, origin: str, existing: dict) -> Dict[str, Any]:
    """Write a request that did not download because this UID was already listed today."""
    record = clip_requests.create(kind=_clip_kind_for_url(url), source=url, notes=notes, origin=origin)
    guid = str(existing.get("guid") or "")
    updated = clip_requests.update(
        record["id"],
        status="duplicate_cancelled",
        progress=100,
        message="Duplicate cancelled",
        error=f"UUID {guid} already exists. This request was not downloaded.",
        guid=guid,
        duplicate="cancelled",
        duplicate_of=existing,
        published=True,
    )
    return updated or record


def _clip_kind_for_url(url: str) -> str:
    pipeline = known_sources.route_for_url(url)
    if pipeline == "v-to-text":
        return "voice"
    if pipeline == "capture-post":
        return "post"
    return "article"


def _submit_clip_url(
    url: str,
    notes: str = "",
    origin: str = "manual",
    confirm_duplicate: bool = False,
) -> Dict[str, Any]:
    """Queue one URL in the Obsidian Clipper (shared by the API and Watching).

    A URL is normalized to its note GUID first. When that GUID is already on
    today's list, a REST or command call is recorded as duplicate cancelled and
    does not download. ``confirm_duplicate`` is the explicit "download anyway"
    choice; that request is marked duplicate continued and then runs.
    """
    url = str(url or "").strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("URL must start with http:// or https://.")
    existing = daily_captures.lookup(url)
    if existing and not confirm_duplicate:
        return _record_duplicate_cancelled(url, notes, origin, existing)
    if not existing:
        try:
            daily_captures.claim(url)
        except daily_captures.DuplicateCapture as error:
            if not confirm_duplicate:
                return _record_duplicate_cancelled(url, notes, origin, error.existing)
            existing = error.existing
    pipeline = known_sources.route_for_url(url)
    if pipeline == "v-to-text":
        options = _settings_transcribe_options(None, None, None, None, None)
        job_id = _create_job(
            url,
            source_size=None,
            source_type="remote url",
            request_info=_settings_request_info({"kind": "url", "url": url}, options),
        )
        temp_path = os.path.join(_job_dir(job_id), f"source{os.path.splitext(parsed.path)[1] or '.media'}")
        _update_job_source(job_id, temp_path)
        clip_request_id = _attach_clip_request(job_id, "voice", url, notes=notes, origin=origin)
        record = _annotate_duplicate_proceeded(clip_requests.get(clip_request_id) or {"id": clip_request_id}, existing)
        executor.submit(_run_url_transcription_job, job_id, url, temp_path, options)
        return record
    if pipeline == "capture-post":
        record = clip_requests.create(kind="post", source=url, notes=notes, origin=origin)
        record = _annotate_duplicate_proceeded(record, existing)
        clip_executor.submit(_run_post_clip, record["id"], url)
        return record
    record = clip_requests.create(kind="article", source=url, notes=notes, origin=origin)
    record = _annotate_duplicate_proceeded(record, existing)
    clip_executor.submit(_run_article_clip, record["id"], url)
    return record


def _annotate_duplicate_proceeded(record: Dict[str, Any], existing: Optional[dict]) -> Dict[str, Any]:
    """Mark a request that the caller chose to download even though the UID exists."""
    if not existing:
        return record
    updated = clip_requests.update(
        record["id"],
        duplicate="proceeded",
        duplicate_of=existing,
        guid=str(existing.get("guid") or record.get("guid") or ""),
        message="Duplicate continued",
    )
    return updated or record


def _submit_watch_clip_url(url: str) -> Dict[str, Any]:
    """Queue a URL discovered by Watching.

    Watching is not the confirmation UI, so a UID already listed today is
    recorded as duplicate cancelled and is not downloaded.
    """
    return _submit_clip_url(url, origin="watching")


# --------------------------------------------------------------------------- #
# Watching: scheduled checks of Threads profiles
# --------------------------------------------------------------------------- #

_watch_store = threads_watch.WatchStore(WEBUI_DATA_DIR, CONFIG_PATH)
_watch_check_lock = threading.Lock()
_watch_stop = threading.Event()
_watch_thread: Optional[threading.Thread] = None
WATCH_TICK_SECONDS = 60


def _watch_fetch(username: str) -> Dict[str, Any]:
    return threads_watch.fetch_profile_posts(username, cookie_header_fn=_threads_storage_cookie_header)


def _watch_public(target: Dict[str, Any]) -> Dict[str, Any]:
    """Target for the API, with live status of each queued clip request."""
    item = {key: value for key, value in target.items() if key != "_check"}
    posts = []
    for post in reversed(item.get("posts") or []):
        post = dict(post)
        request_id = str(post.get("clip_request_id") or "")
        if request_id:
            try:
                record = clip_requests.get(request_id)
            except Exception:
                record = None
            if record:
                post["status"] = "saved" if record.get("obsidian_save") == "complete" else str(record.get("status") or post.get("status"))
                if record.get("error"):
                    post["error"] = str(record.get("error"))[:300]
        posts.append(post)
    item["posts"] = posts
    item["post_count"] = len(posts)
    item["queued_count"] = sum(1 for post in posts if post.get("clip_request_id"))
    return item


def _watch_run_check(target_id: str, *, queue: bool) -> Dict[str, Any]:
    with _watch_check_lock:
        target = _watch_store.get(target_id)
        if not target:
            raise KeyError(target_id)
        checked = threads_watch.run_check(target, fetch_fn=_watch_fetch, queue_fn=_submit_watch_clip_url, queue=queue)
        result = checked.pop("_check", {})
        if queue:
            current = _watch_store.get(target_id)
            if current is None:  # deleted while fetching
                return {"target": None, "result": result}
            for key in ("label", "enabled", "interval_minutes"):
                checked[key] = current.get(key, checked.get(key))
            _watch_store.save(checked)
            append_service_log(
                "webui",
                f"watch check @{checked.get('username')}: {result.get('code')} found={result.get('posts_found')} queued={result.get('new_posts')}",
            )
        return {"target": _watch_public(checked), "result": result}


_watch_paused_logged = False


def _run_due_watches() -> None:
    global _watch_paused_logged
    watching_enabled = _watch_store.watching_enabled()
    if not watching_enabled:
        if not _watch_paused_logged:
            append_service_log("webui", "watch scheduler paused because watching is disabled")
            _watch_paused_logged = True
        return
    _watch_paused_logged = False
    now = datetime.now(timezone.utc).astimezone()
    for target in _watch_store.list():
        if _watch_stop.is_set():
            return
        if threads_watch.should_poll(target, now, watching_enabled=True):
            try:
                _watch_run_check(str(target["id"]), queue=True)
            except Exception as error:
                append_service_log("webui", f"watch check failed for {target.get('id')}: {error}")


def _watch_scheduler_loop() -> None:
    """One scheduler per data dir: an flock keeps a second process (e.g. an
    overlapping --reload worker) idle until the first one exits."""
    os.makedirs(_watch_store.dir, exist_ok=True)
    lock_handle = open(os.path.join(_watch_store.dir, ".scheduler.lock"), "a+")
    have_lock = False
    try:
        while not _watch_stop.is_set():
            if not have_lock:
                try:
                    fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    have_lock = True
                    append_service_log("webui", f"watch scheduler running pid={os.getpid()}")
                except OSError:
                    _watch_stop.wait(30)
                    continue
            try:
                _run_due_watches()
            except Exception as error:
                append_service_log("webui", f"watch scheduler tick failed: {error}")
            _watch_stop.wait(WATCH_TICK_SECONDS)
    finally:
        if have_lock:
            try:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)
            except OSError:
                pass
        lock_handle.close()


def _start_watch_scheduler() -> None:
    global _watch_thread
    if _watch_thread is not None and _watch_thread.is_alive():
        return
    _watch_stop.clear()
    _watch_thread = threading.Thread(target=_watch_scheduler_loop, name="watch-scheduler", daemon=True)
    _watch_thread.start()


@app.on_event("startup")
def startup_watch_scheduler() -> None:
    if os.environ.get("AIRTYPE_DISABLE_WATCH_SCHEDULER") == "1":
        return
    _start_watch_scheduler()


@app.on_event("shutdown")
def shutdown_watch_scheduler() -> None:
    _watch_stop.set()


@app.get("/api/watches")
async def list_watches():
    targets = await asyncio.to_thread(_watch_store.list)
    watching_enabled = await asyncio.to_thread(_watch_store.watching_enabled)
    return {
        "watches": [_watch_public(target) for target in targets],
        "watching_enabled": watching_enabled,
        "min_interval_minutes": threads_watch.MIN_INTERVAL_MINUTES,
        "scheduler_running": bool(_watch_thread and _watch_thread.is_alive()),
    }


class WatchingEnabledRequest(BaseModel):
    enabled: bool


@app.patch("/api/watching")
async def update_watching_enabled(request: WatchingEnabledRequest):
    """Persist the master switch. Off means the scheduler does not poll."""
    try:
        enabled = await asyncio.to_thread(_watch_store.set_watching_enabled, request.enabled)
    except RuntimeError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    append_service_log("webui", f"watching_enabled={str(enabled).lower()}")
    return {"watching_enabled": enabled}


@app.post("/api/watches/probe")
async def probe_watch(request: WatchProbeRequest):
    """Test a username/URL before adding it. Nothing is stored or queued."""
    try:
        username = threads_watch.normalize_threads_username(request.target)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    target = threads_watch.new_target(username)
    checked = await asyncio.to_thread(
        threads_watch.run_check, target, fetch_fn=_watch_fetch, queue_fn=_submit_watch_clip_url, queue=False
    )
    return {"username": username, "profile_url": threads_watch.profile_url(username), "result": checked.get("_check")}


@app.post("/api/watches")
async def create_watch(request: WatchCreateRequest):
    try:
        username = threads_watch.normalize_threads_username(request.target)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if _watch_store.find_by_username(username):
        raise HTTPException(status_code=409, detail=f"@{username} is already on the watch list.")
    target = threads_watch.new_target(
        username,
        label=request.label,
        interval_minutes=request.interval_minutes,
        enabled=request.enabled,
        queue_latest=request.queue_latest,
    )
    _watch_store.save(target)
    if target["enabled"]:
        # First check right away: records the baseline (and queues the newest
        # N posts only when queue_latest > 0).
        try:
            return await asyncio.to_thread(_watch_run_check, target["id"], queue=True)
        except KeyError:
            pass
    return {"target": _watch_public(target), "result": None}


@app.patch("/api/watches/{target_id}")
async def update_watch(target_id: str, request: WatchUpdateRequest):
    with _watch_check_lock:
        try:
            target = _watch_store.get(target_id)
        except ValueError:
            target = None
        if not target:
            raise HTTPException(status_code=404, detail="Watch not found")
        if request.label is not None:
            target["label"] = request.label.strip() or f"@{target['username']}"
        if request.interval_minutes is not None:
            target["interval_minutes"] = threads_watch.clamp_interval(request.interval_minutes)
            if target.get("last_checked_at"):
                threads_watch.schedule_next(target, datetime.fromisoformat(target["last_checked_at"]))
        if request.enabled is not None:
            was_enabled = bool(target.get("enabled"))
            target["enabled"] = bool(request.enabled)
            if target["enabled"] and not was_enabled:
                target["next_check_at"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            if target["enabled"] != was_enabled:
                append_service_log("webui", f"watch @{target.get('username')} enabled={str(target['enabled']).lower()}")
        target["updated_at"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        _watch_store.save(target)
    return {"target": _watch_public(target)}


@app.delete("/api/watches/{target_id}")
async def delete_watch(target_id: str):
    try:
        deleted = _watch_store.delete(target_id)
    except ValueError:
        deleted = False
    if not deleted:
        raise HTTPException(status_code=404, detail="Watch not found")
    return {"deleted": True}


@app.post("/api/watches/{target_id}/test")
async def test_watch(target_id: str):
    """Fetch and show the latest posts without queuing or saving anything."""
    try:
        return await asyncio.to_thread(_watch_run_check, target_id, queue=False)
    except (KeyError, ValueError) as error:
        raise HTTPException(status_code=404, detail="Watch not found") from error


@app.post("/api/watches/{target_id}/check")
async def check_watch_now(target_id: str):
    """Run a real check now: new posts are queued in the Obsidian Clipper."""
    try:
        return await asyncio.to_thread(_watch_run_check, target_id, queue=True)
    except (KeyError, ValueError) as error:
        raise HTTPException(status_code=404, detail="Watch not found") from error


class ObsidianExportBody(BaseModel):
    ids: Optional[list[str]] = None
    mode: Optional[str] = None


class ObsidianDraftBody(BaseModel):
    title: str = ""
    markdown: str


class ObsidianExportCompleteBody(BaseModel):
    saved_ids: list[str] = []
    failed_ids: list[str] = []


def _obsidian_export_base_url(request: Request) -> str:
    forwarded = str(request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    scheme = forwarded or request.url.scheme or "http"
    host = str(request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc)
    return f"{scheme}://{host}".rstrip("/")


def _obsidian_default_folder() -> str:
    obsidian = (_read_app_settings().get("obsidian") or {})
    return str(obsidian.get("default_folder") or "").strip()


def _obsidian_server_settings_input(incoming: Dict[str, Any], current: Dict[str, Any]) -> Dict[str, Any]:
    mode = incoming.get("save_mode", incoming.get("save-mode", current.get("save_mode", "localapp")))
    mode = str(mode or "localapp").strip().lower()
    if mode not in ("localapp", "server"):
        raise HTTPException(status_code=400, detail="Obsidian save mode must be 'localapp' or 'server'.")
    path = incoming.get(
        "server_vault_path",
        incoming.get("server-vault-path", current.get("server_vault_path", obsidian_server.DEFAULT_SERVER_PATH)),
    )
    path = str(path or "").strip() or obsidian_server.DEFAULT_SERVER_PATH
    if "server_vault_path" in incoming or "server-vault-path" in incoming:
        try:
            obsidian_server.resolve_path(path)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
    return {"save_mode": mode, "server_vault_path": path}


@app.get("/api/obsidian/browse")
def browse_obsidian_directory(path: Optional[str] = None):
    """Read-only listing of server directories for choosing where notes are saved."""
    settings = _read_app_settings().get("obsidian") or {}
    try:
        return JSONResponse(obsidian_server.browse(path, settings), headers={"Cache-Control": "no-store"})
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/api/obsidian/draft")
def save_obsidian_draft(body: ObsidianDraftBody):
    """Write a single draft note directly to the configured server directory."""
    settings = _read_app_settings().get("obsidian") or {}
    try:
        return obsidian_server.save_draft(settings, body.title, body.markdown)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/api/obsidian-exports")
async def create_obsidian_export(request: Request, body: ObsidianExportBody):
    """Save notes on the server or build a Local App import manifest."""
    settings = (_read_app_settings().get("obsidian") or {})
    mode = body.mode if body.mode is not None else str(settings.get("save_mode") or "localapp")
    if mode not in ("localapp", "server"):
        raise HTTPException(status_code=400, detail="Obsidian save mode must be 'localapp' or 'server'.")
    if mode == "server":
        try:
            return await asyncio.to_thread(obsidian_server.save_all, settings, ids=body.ids)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
    try:
        return await asyncio.to_thread(
            obsidian_exports.create,
            base_url=_obsidian_export_base_url(request),
            vault_folder=_obsidian_default_folder(),
            ids=body.ids,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.get("/api/obsidian-exports/{export_id}")
async def download_obsidian_export(export_id: str, token: str = ""):
    """Token-gated manifest download for ``airtype://obsidian-import``."""
    try:
        manifest = await asyncio.to_thread(obsidian_exports.get_manifest, export_id, token)
    except KeyError as error:
        raise HTTPException(status_code=404, detail="Obsidian export not found") from error
    return JSONResponse(manifest)


@app.post("/api/obsidian-exports/{export_id}/complete")
async def complete_obsidian_export(export_id: str, body: ObsidianExportCompleteBody, token: str = ""):
    """Local App reports which notes were written; mark them saved in AirType."""
    try:
        return await asyncio.to_thread(
            obsidian_exports.complete,
            export_id,
            token,
            saved_ids=body.saved_ids,
            failed_ids=body.failed_ids,
        )
    except KeyError as error:
        raise HTTPException(status_code=404, detail="Obsidian export not found") from error


@app.post("/api/clip-requests/{request_id}/save")
async def save_clip_request(request_id: str):
    record = clip_requests.mark_saved(request_id)
    if not record:
        raise HTTPException(status_code=404, detail="Clip request not found")
    if record.get("status") != "completed":
        raise HTTPException(status_code=409, detail="This request is not completed yet, so it cannot be marked as saved to Obsidian.")
    return record


@app.post("/api/clip-requests/{request_id}/cancel")
async def cancel_clip_request(request_id: str):
    record = clip_requests.request_cancel(request_id)
    if not record:
        raise HTTPException(status_code=404, detail="Clip request not found")
    job_id = str(record.get("job_id") or "")
    job = transcription_jobs.get(job_id)
    if job and job.get("status") not in {"completed", "failed", "cancelled"}:
        job["cancel_event"].set()
        process = job.get("process")
        if process and process.poll() is None:
            process.terminate()
        _update_job(job_id, status="cancelled", progress=100, message="Stopped by user")
        record = clip_requests.get(request_id) or record
    return record


@app.delete("/api/clip-requests/{request_id}")
async def delete_clip_request(request_id: str):
    record = clip_requests.get(request_id)
    if not record:
        raise HTTPException(status_code=404, detail="Clip request not found")
    job_id = str(record.get("job_id") or "")
    job = transcription_jobs.get(job_id)
    if job and job.get("status") not in {"completed", "failed", "cancelled"}:
        job["cancel_event"].set()
        process = job.get("process")
        if process and process.poll() is None:
            process.terminate()
    if not clip_requests.delete(request_id):
        raise HTTPException(status_code=404, detail="Clip request not found")
    if job and job.get("status") not in {"completed", "failed", "cancelled"}:
        _update_job(job_id, status="cancelled", progress=100, message="Stopped by user")
    return {"deleted": True}


@app.get("/api/web-article/known-sources")
async def get_web_article_known_sources():
    """The source list that routes URLs away from the generic web pipeline."""
    return known_sources.known_sources_payload()


@app.post("/api/web-article/jobs")
async def create_web_article_job(request: WebArticleJobRequest):
    """Capture any non-known-source URL as Markdown with images stored in Immich."""
    settings = _read_app_settings()
    web_to_markdown = settings.get("web_to_markdown", {})
    immich = settings.get("immich", {})
    try:
        job = web_article.start_job(
            request.url,
            guid=request.guid,
            web_to_markdown_api_key=str(web_to_markdown.get("api_key") or ""),
            timeout_seconds=int(web_to_markdown.get("timeout_seconds") or 60),
            download_max_mb=int(web_to_markdown.get("download_max_mb") or 20),
            immich_server_url=str(immich.get("server_url") or ""),
            immich_api_key=str(immich.get("api_key") or ""),
            create_album=bool(immich.get("create_album")),
        )
    except web_article.KnownSourceError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return job


@app.get("/api/web-article/jobs/{job_id}")
async def get_web_article_job(job_id: str):
    job = web_article.job_payload(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Web article job not found")
    return job


MAX_NOTE_MEDIA_URLS = 30


@app.post("/api/immich/note-media")
async def create_note_media(request: NoteMediaRequest):
    """Upload note photos into Immich and map them to key-gated share URLs.

    One shared pipeline with the web-article job: every photo is uploaded
    into the dedicated Immich account, tagged with the note GUID, and mapped
    to a key-gated thumbnail URL. Photos that fail keep their original URL
    and are reported in ``warnings``.
    """
    settings = _read_app_settings()
    web_to_markdown = settings.get("web_to_markdown", {})
    immich = settings.get("immich", {})
    try:
        guid = str(uuid.UUID(str(request.guid or "").strip()))
    except (ValueError, AttributeError, TypeError) as error:
        raise HTTPException(status_code=400, detail="GUID must be a valid UUID.") from error

    urls: list[str] = []
    for value in request.urls or []:
        url = str(value or "").strip()
        if not url or url in urls:
            continue
        if not url.lower().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="Image URLs must start with http:// or https://.")
        urls.append(url)
    if len(urls) > MAX_NOTE_MEDIA_URLS:
        raise HTTPException(status_code=400, detail=f"Upload at most {MAX_NOTE_MEDIA_URLS} photos at a time.")
    if not urls:
        return {"images": [], "share_url": "", "album_id": "", "warnings": []}

    return await asyncio.to_thread(
        web_article.store_note_media,
        urls,
        source_url=str(request.source_url or ""),
        guid=guid,
        title=str(request.title or ""),
        immich_server_url=str(immich.get("server_url") or ""),
        immich_api_key=str(immich.get("api_key") or ""),
        timeout_seconds=int(web_to_markdown.get("timeout_seconds") or 60),
        download_max_mb=int(web_to_markdown.get("download_max_mb") or 20),
        create_album=bool(immich.get("create_album")),
    )


async def _threads_login_call(action: Callable[[], Dict[str, Any]], conflict_status: int = 409) -> Dict[str, Any]:
    """Run one login-browser action. Errors never include typed text or cookies."""
    try:
        return await asyncio.to_thread(action)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=conflict_status, detail=str(error)) from error


@app.get("/api/threads-login/status")
async def threads_login_status():
    return await asyncio.to_thread(threads_login_session.status)


@app.post("/api/threads-login/start")
async def threads_login_start():
    return await _threads_login_call(threads_login_session.start, conflict_status=422)


@app.get("/api/threads-login/screenshot")
async def threads_login_screenshot():
    return await _threads_login_call(threads_login_session.screenshot)


@app.post("/api/threads-login/click")
async def threads_login_click(request: ThreadsLoginClickRequest):
    return await _threads_login_call(lambda: threads_login_session.click(request.x, request.y))


@app.post("/api/threads-login/type")
async def threads_login_type(request: ThreadsLoginTypeRequest):
    return await _threads_login_call(lambda: threads_login_session.type_text(request.text))


@app.post("/api/threads-login/key")
async def threads_login_key(request: ThreadsLoginKeyRequest):
    return await _threads_login_call(lambda: threads_login_session.press_key(request.key.strip()))


@app.post("/api/threads-login/save")
async def threads_login_save():
    return await _threads_login_call(threads_login_session.save)


@app.post("/api/threads-login/stop")
async def threads_login_stop():
    return await _threads_login_call(threads_login_session.stop)


@app.post("/api/post-weaver/threads-chain")
async def import_threads_chain(request: PostImportRequest):
    try:
        ytdlp_settings = _read_backend_config_settings().get("ytdlp", {})
        cookies_path = str(ytdlp_settings.get("cookies") or "").strip()
        cookie_header = "" if cookies_path else _threads_storage_cookie_header(request.url)
        return await asyncio.to_thread(
            collect_threads_chain,
            request.url,
            cookies_path=cookies_path,
            cookie_header=cookie_header,
            storage_state_path=THREADS_STORAGE_STATE_PATH,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        append_service_log("webui", f"Threads chain import failed: {error}")
        raise HTTPException(status_code=502, detail=f"Could not collect the Threads chain: {error}") from error


def _is_supported_media(content_type: Optional[str], filename: Optional[str]) -> bool:
    if content_type:
        base_type = content_type.split(";")[0].lower()
        if base_type.startswith("audio/") or base_type.startswith("video/"):
            return True

    extension = os.path.splitext(filename or "")[1].lower()
    return extension in {
        ".wav", ".mp3", ".m4a", ".mp4", ".mov", ".webm", ".ogg",
        ".flac", ".aac", ".aiff", ".avi", ".mkv", ".mpeg", ".mpg"
    }


def _read_app_settings() -> Dict[str, Any]:
    settings = _read_backend_config_settings()
    merged = normalize_app_settings({**DEFAULT_APP_SETTINGS, **settings})
    llm_servers, default_llm_server_name = _read_backend_llm_servers()
    if llm_servers:
        selected = _select_llm_server(llm_servers, default_llm_server_name)
        if selected:
            merged["llm"] = normalize_app_settings({"llm": selected})["llm"]
        merged["llm_servers"] = llm_servers
        merged["default_llm_server_name"] = default_llm_server_name or merged["llm"].get("name", "default")
    ai_config = ai_routes.read_ai_config(CONFIG_PATH)
    merged["ai_routes"] = _all_ai_routes(merged.get("llm_servers") or [merged["llm"]], ai_config["routes"])
    merged["ai_steps"] = ai_config["steps"]
    return merged


def _all_ai_routes(llm_servers: list[Dict[str, Any]], cloud_routes: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    local = [
        {**server, "type": ai_routes.LOCAL_ROUTE_TYPE}
        for server in llm_servers
        if isinstance(server, dict) and server.get("name")
    ]
    return local + [dict(route) for route in cloud_routes]


def _write_app_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    allowed = set(DEFAULT_APP_SETTINGS)
    merged = normalize_app_settings(
        {
            **DEFAULT_APP_SETTINGS,
            **{key: value for key, value in settings.items() if key in allowed},
        }
    )
    auth_password = str(merged["auth"].get("password") or "")
    if auth_password and not auth_password.startswith(f"{AUTH_PASSWORD_SCHEME}$"):
        merged["auth"]["password"] = _hash_auth_password(auth_password)
    llm_servers = _normalized_llm_servers_from_settings(settings, merged["llm"])
    default_llm_server_name = str(settings.get("default_llm_server_name") or merged["llm"].get("name") or "default")
    selected = _select_llm_server(llm_servers, default_llm_server_name)
    if selected:
        merged["llm"] = normalize_app_settings({"llm": selected})["llm"]
    merged["llm_servers"] = llm_servers
    merged["default_llm_server_name"] = default_llm_server_name
    # Routes and step bindings are rewritten on every save; keep the saved ones
    # when the request does not carry them so a save never drops Grok routes.
    current_ai = ai_routes.read_ai_config(CONFIG_PATH)
    if isinstance(settings.get("ai_routes"), list):
        cloud_routes = ai_routes.merge_cloud_routes(
            [route for route in settings["ai_routes"] if ai_routes.is_cloud_route(route)],
            current_ai["routes"],
        )
    else:
        cloud_routes = current_ai["routes"]
    steps = ai_routes.normalize_steps(settings["ai_steps"]) if isinstance(settings.get("ai_steps"), dict) else current_ai["steps"]
    merged["ai_routes"] = _all_ai_routes(llm_servers, cloud_routes)
    merged["ai_steps"] = steps
    _write_backend_config_settings(merged)
    return merged


def _read_backend_config_settings() -> Dict[str, Any]:
    return read_webui_settings(CONFIG_PATH)


def _read_backend_llm_servers() -> tuple[list[Dict[str, Any]], str]:
    config = read_config(CONFIG_PATH)
    webui = config.get("webui", {})
    if not isinstance(webui, dict):
        return [], ""
    servers = webui.get("llm-server", [])
    if isinstance(servers, dict):
        servers = [servers]
    if not isinstance(servers, list):
        return [], ""
    normalized_servers = [
        _normalize_llm_server(server)
        for server in servers
        if isinstance(server, dict)
    ]
    normalized_servers = [server for server in normalized_servers if server.get("name")]
    return normalized_servers, str(webui.get("default-llm-server-name") or "")


def _normalize_llm_server(server: Dict[str, Any]) -> Dict[str, Any]:
    normalized = normalize_app_settings({"llm": server})["llm"]
    normalized["name"] = str(server.get("name") or normalized.get("name") or "default")
    normalized["provider"] = str(normalized.get("provider") or "llama.cpp")
    normalized["endpoint"] = str(normalized.get("endpoint") or "http://127.0.0.1:8080")
    normalized["api_key"] = str(normalized.get("api_key") or server.get("api-key") or "")
    normalized["selected_model"] = (
        normalized.get("selected_model")
        or server.get("selected-model")
        or server.get("default_model")
        or server.get("model")
        or ""
    )
    normalized["model"] = normalized["selected_model"]
    return normalized


def _select_llm_server(servers: list[Dict[str, Any]], default_name: str) -> Optional[Dict[str, Any]]:
    if default_name:
        for server in servers:
            if server.get("name") == default_name:
                return server
    return servers[0] if servers else None


def _normalized_llm_servers_from_settings(settings: Dict[str, Any], selected_llm: Dict[str, Any]) -> list[Dict[str, Any]]:
    raw_servers = settings.get("llm_servers") or settings.get("llmServers") or []
    servers = [
        _normalize_llm_server(server)
        for server in raw_servers
        if isinstance(server, dict)
    ] if isinstance(raw_servers, list) else []

    selected = _normalize_llm_server(selected_llm)
    selected_name = selected.get("name") or "default"
    if not servers:
        return [selected]

    replaced = False
    for index, server in enumerate(servers):
        if server.get("name") == selected_name:
            servers[index] = selected
            replaced = True
            break
    if not replaced:
        servers.append(selected)
    return servers


def _write_backend_config_settings(settings: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    _write_backend_config_settings_json(settings)


def _write_backend_config_settings_json(settings: Dict[str, Any]) -> None:
    """Merge WebUI settings into shared config.json without rewriting localapp keys."""
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as config_file:
            document = json.load(config_file)
    except (OSError, json.JSONDecodeError):
        document = {}
    if not isinstance(document, dict):
        document = {}

    normalized = normalize_app_settings(settings)
    webui = document.setdefault("webui", {})
    if not isinstance(webui, dict):
        webui = {}
        document["webui"] = webui

    whisper = normalized.get("whisper") or {}
    # Preserve multi-profile list shape when present; otherwise store object.
    existing_whisper = webui.get("whisper-server")
    if isinstance(existing_whisper, list) and existing_whisper:
        name = str(whisper.get("name") or existing_whisper[0].get("name") or "default")
        replaced = False
        for index, item in enumerate(existing_whisper):
            if isinstance(item, dict) and item.get("name") == name:
                merged = dict(item)
                merged.update(whisper)
                existing_whisper[index] = merged
                replaced = True
                break
        if not replaced:
            existing_whisper.append(dict(whisper))
        webui["whisper-server"] = existing_whisper
    else:
        webui["whisper-server"] = dict(whisper)

    webui["asr-openai"] = asr_openai_config_view(normalized.get("asr_openai") or {})

    llm_servers = settings.get("llm_servers")
    if isinstance(llm_servers, list) and llm_servers:
        webui["llm-server"] = llm_servers
    else:
        webui["llm-server"] = [dict(normalized.get("llm") or {})]

    webui["default-llm-server-name"] = str(
        settings.get("default_llm_server_name")
        or (normalized.get("llm") or {}).get("name")
        or "default"
    )
    for key, value in {
        "yt-dlp": normalized.get("ytdlp"),
        "obsidian": normalized.get("obsidian"),
        "capture-post": normalized.get("capture_post"),
        "ime": normalized.get("ime"),
        "auth": normalized.get("auth"),
        "web-to-markdown": normalized.get("web_to_markdown"),
        "immich": normalized.get("immich"),
    }.items():
        if isinstance(value, dict):
            webui[key] = value

    # Keep ai-route / ai-steps as already shaped by settings when provided.
    if isinstance(settings.get("ai_routes"), list):
        webui["ai-route"] = settings.get("ai_routes")
    if isinstance(settings.get("ai_steps"), dict):
        webui["ai-steps"] = settings.get("ai_steps")

    with open(CONFIG_PATH, "w", encoding="utf-8") as config_file:
        json.dump(document, config_file, indent=2, ensure_ascii=False)
        config_file.write("\n")


def _whisper_model_path_from_settings(whisper_settings: Dict[str, Any]) -> Optional[str]:
    return whisper_model_path_from_settings(whisper_settings)


def _split_whisper_model_settings(
    whisper_settings: Dict[str, Any],
) -> tuple[str, str]:
    return split_whisper_model_settings(whisper_settings)


def _settings_transcribe_options(
    model: Optional[str],
    whisper_endpoint: Optional[str],
    language: Optional[str],
    temperature: Optional[float],
    beam_size: Optional[int],
) -> Dict[str, Any]:
    settings = _read_app_settings()
    whisper_settings = settings.get("whisper", {})
    selected_model = model or _whisper_model_path_from_settings(whisper_settings)

    remote_endpoint = whisper_endpoint if whisper_endpoint is not None else whisper_settings.get("remote_endpoint", "")
    if not (remote_endpoint or "").strip():
        remote_endpoint = ""

    return {
        "model_path": selected_model,
        "server_endpoint": remote_endpoint,
        "server_args": whisper_settings.get("server_args", ""),
        "language": language or whisper_settings.get("language") or None,
        "temperature": temperature if temperature is not None else whisper_settings.get("temperature", 0),
        "beam_size": beam_size if beam_size is not None else whisper_settings.get("beam", 5),
    }


def _settings_request_info(request_info: Dict[str, Any], options: Dict[str, Any]) -> Dict[str, Any]:
    return {
        **request_info,
        "model": options.get("model_path"),
        "whisper_endpoint": options.get("server_endpoint"),
        "language": options.get("language"),
        "temperature": options.get("temperature"),
        "beam_size": options.get("beam_size"),
    }


def _download_url(
    url: str,
    destination: str,
    max_bytes: int = 2 * 1024 * 1024 * 1024,
    progress_callback: Optional[Callable[[int, Optional[int]], None]] = None,
) -> Dict[str, Any]:
    if _should_use_media_downloader(url):
        metadata = _download_media_page(url, destination, max_bytes, progress_callback)
        downloaded_path = metadata.get("downloaded_path") if isinstance(metadata.get("downloaded_path"), str) else destination
        if os.path.getsize(downloaded_path) > max_bytes:
            raise ValueError("Remote file is larger than 2GB.")
        return metadata

    request = urllib.request.Request(url, headers={"User-Agent": "AirType/1.0"})
    downloaded = 0
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            content_type = response.headers.get("Content-Type", "")
            if content_type and not _is_supported_media(content_type, urllib.parse.urlparse(url).path):
                return _download_media_page(url, destination, max_bytes, progress_callback)
            total_bytes = _header_content_length(response.headers.get("Content-Length"))

            with open(destination, "wb") as output:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise ValueError("Remote file is larger than 2GB.")
                    output.write(chunk)
                    if progress_callback:
                        progress_callback(downloaded, total_bytes)
            return {
                "download_method": "direct",
                "title": _title_from_url_response(url, response.headers),
                "content_type": content_type or None,
                "url": url,
            }
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError):
        if os.path.exists(destination):
            os.unlink(destination)
        return _download_media_page(url, destination, max_bytes, progress_callback)


def _header_content_length(value: Optional[str]) -> Optional[int]:
    try:
        parsed = int(value or "")
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _preview_url_metadata(url: str) -> Dict[str, Any]:
    if not _should_use_media_downloader(url):
        return {}
    if _is_threads_url(url):
        # The public embed page is the authoritative lightweight source for
        # Threads until yt-dlp supports the current threads.com URL format.
        return {}

    downloader_command = _media_downloader_command()
    if not downloader_command:
        return {}

    original_url = url
    url = _resolve_media_url(url)
    command = downloader_command + [
        "--no-playlist",
        "--skip-download",
        "--dump-json",
    ]
    command.extend(_media_downloader_site_args(url))
    command.extend(_media_downloader_browser_args(tuple(downloader_command), url))
    command.extend(_media_downloader_youtube_args(url, download=False))
    command.extend(_media_downloader_js_runtime_args())
    command.extend(_media_downloader_cookie_args())
    command.append(url)
    try:
        process = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=45,
            env=_media_downloader_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}

    if process.returncode != 0:
        return {}

    for line in reversed((process.stdout or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            metadata = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(metadata, dict):
            return {
                "download_method": "yt-dlp-preview",
                "url": original_url,
                **({"resolved_url": url} if url != original_url else {}),
                **metadata,
            }
    return {}


def _should_use_media_downloader(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    return any(
        domain in host
        for domain in (
            "youtube.com",
            "youtu.be",
            "instagram.com",
            "threads.com",
            "threads.net",
            "tiktok.com",
            "bilibili.com",
            "b23.tv",
        )
    ) or "/shorts/" in path


def _download_media_page(
    url: str,
    destination: str,
    max_bytes: int = 2 * 1024 * 1024 * 1024,
    progress_callback: Optional[Callable[[int, Optional[int]], None]] = None,
) -> Dict[str, Any]:
    if _is_threads_url(url):
        # yt-dlp does not currently recognise the public threads.com URL form.
        # Do not obscure a Threads-specific failure with its generic URL error.
        return _download_threads_embed(url, destination, max_bytes, progress_callback)

    downloader_command = _media_downloader_command()
    if not downloader_command:
        raise RuntimeError(
            "yt-dlp is required to download YouTube, Bilibili, Instagram, Threads, TikTok, or Shorts URLs. "
            "Install WebUI Python dependencies into .venv with ./scripts/setup.sh."
        )

    original_url = url
    url = _resolve_media_url(url)
    with tempfile.TemporaryDirectory(prefix="airtype-url-media-") as work_dir:
        process = _run_media_downloader(
            downloader_command,
            work_dir,
            url,
            "bestaudio/best",
        )
        if (
            process.returncode != 0
            and _is_youtube_url(url)
            and _youtube_media_http_403(process.stderr or process.stdout or "")
        ):
            append_service_log("webui", "YouTube download HTTP 403; retrying with player_client=mweb")
            process = _run_media_downloader(
                downloader_command,
                work_dir,
                url,
                "bestaudio/best",
                youtube_clients="mweb",
            )
        if process.returncode != 0:
            detail = (process.stderr or process.stdout).strip()
            hint = _media_downloader_failure_hint(original_url, detail)
            raise RuntimeError(f"Could not download media URL with yt-dlp: {detail}{hint}")

        downloaded_files = [
            os.path.join(work_dir, name)
            for name in os.listdir(work_dir)
            if os.path.isfile(os.path.join(work_dir, name))
            and not name.endswith(".info.json")
        ]
        if not downloaded_files:
            raise RuntimeError("yt-dlp did not produce a media file.")

        media_path = max(downloaded_files, key=os.path.getsize)
        metadata = _yt_dlp_metadata(work_dir)
        destination = _destination_with_media_extension(destination, media_path)
        shutil.move(media_path, destination)
        return {
            "download_method": "yt-dlp-audio",
            **metadata,
            "url": original_url,
            **({"resolved_url": url} if url != original_url else {}),
            "downloaded_path": destination,
        }


def _is_threads_url(url: str) -> bool:
    host = urllib.parse.urlparse(url).netloc.lower().split(":", 1)[0]
    return host == "threads.com" or host.endswith(".threads.com") or host == "threads.net" or host.endswith(".threads.net")


def _download_threads_embed(
    url: str,
    destination: str,
    max_bytes: int,
    progress_callback: Optional[Callable[[int, Optional[int]], None]],
) -> Dict[str, Any]:
    """Download public Threads video media from the server-rendered embed page.

    Threads moved its public URLs to threads.com before yt-dlp's extractor learned
    the new host. Its embed page still contains the expiring CDN video URL in a
    regular <source> tag, so no logged-in cookies or browser automation is needed.
    """
    parsed = urllib.parse.urlparse(url)
    embed_url = urllib.parse.urlunparse((
        "https",
        "www.threads.com",
        parsed.path.rstrip("/") + "/embed",
        "",
        "",
        "",
    ))
    # Threads serves the complete public embed markup, including its media
    # source, to the same preview client used for link unfurls. Browser-shaped
    # requests instead receive an app shell without the video URL.
    embed_headers = {"User-Agent": "facebookexternalhit/1.1"}
    request = urllib.request.Request(embed_url, headers=embed_headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        page = response.read(5 * 1024 * 1024).decode("utf-8", errors="replace")

    media_url = _threads_media_url_from_embed(page)
    if not media_url:
        raise RuntimeError(
            "The Threads embed response did not contain a public MP4 video source "
            f"(received {len(page):,} characters)."
        )
    media_path = _destination_with_media_extension(destination, urllib.parse.urlparse(media_url).path)
    media_request = urllib.request.Request(media_url, headers={
        "User-Agent": _bilibili_user_agent(),
        "Referer": embed_url,
    })
    with urllib.request.urlopen(media_request, timeout=60) as response:
        _stream_response_to_file(response, media_path, max_bytes, progress_callback)

    return {
        "download_method": "threads-embed",
        "title": _threads_title_from_embed(page) or _title_from_url_response(url, {}),
        "content_type": "video/mp4",
        "url": url,
        "resolved_url": embed_url,
        "downloaded_path": media_path,
    }


def _stream_response_to_file(
    response: Any,
    path: str,
    max_bytes: int,
    progress_callback: Optional[Callable[[int, Optional[int]], None]],
) -> int:
    """Copy an open HTTP response to path in 1 MB chunks, enforcing max_bytes."""
    limit_label = f"{max_bytes / (1024 ** 3):.0f}GB" if max_bytes >= 1024 ** 3 else f"{max_bytes // (1024 ** 2)}MB"
    total_bytes = _header_content_length(response.headers.get("Content-Length"))
    if total_bytes and total_bytes > max_bytes:
        raise ValueError(f"Remote file is larger than {limit_label}.")
    downloaded = 0
    with open(path, "wb") as output:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            downloaded += len(chunk)
            if downloaded > max_bytes:
                raise ValueError(f"Remote file is larger than {limit_label}.")
            output.write(chunk)
            if progress_callback:
                progress_callback(downloaded, total_bytes)
    return downloaded


def _threads_media_url_from_embed(page: str) -> str:
    """Return a CDN video URL from either HTML markup or embed-page state."""
    patterns = (
        r"<(?:source|video)\b[^>]*\bsrc\s*=\s*(?:[\"']([^\"']+)[\"']|([^\s>]+))",
        r"[\"'](?:video_url|playable_url)[\"']\s*[:=]\s*[\"']([^\"']+)[\"']",
        r"(https?://[^\"'<\s]+?\.mp4(?:\?[^\"'<\s]*)?)",
    )
    for pattern in patterns:
        match = re.search(pattern, page, re.IGNORECASE)
        if not match:
            continue
        candidate = next((group for group in match.groups() if group), "")
        candidate = html.unescape(candidate).replace("\\/", "/")
        if candidate.startswith(("http://", "https://")):
            return candidate
    return ""


def _threads_title_from_embed(page: str) -> str:
    """Use the visible post text in Threads' public embed as the record title."""
    match = re.search(
        r'<span class="[^"]*TextContentContainer[^"]*"[^>]*>.*?'
        r'<span class="BodyTextContainer"><span>(.*?)</span>',
        page,
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return ""
    title = re.sub(r"<[^>]+>", "", match.group(1))
    return " ".join(html.unescape(title).split())[:240]


def _destination_with_media_extension(destination: str, media_path: str) -> str:
    media_ext = os.path.splitext(media_path)[1]
    if not media_ext:
        return destination

    destination_ext = os.path.splitext(destination)[1]
    if destination_ext == media_ext:
        return destination

    return os.path.splitext(destination)[0] + media_ext


def _media_downloader_command() -> list[str]:
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        downloader = shutil.which("yt-dlp")
        return [downloader] if downloader else []


_JS_RUNTIME_BIN_DIRS = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    os.path.expanduser("~/.deno/bin"),
    os.path.expanduser("~/.local/bin"),
)
_DENO_MIN_VERSION = (2, 3)
_NODE_MIN_MAJOR = 22


def _media_downloader_env() -> Dict[str, str]:
    env = os.environ.copy()
    path = env.get("PATH", "")
    path_parts = path.split(os.pathsep) if path else []
    prefixes = [
        directory
        for directory in _JS_RUNTIME_BIN_DIRS
        if os.path.isdir(directory) and directory not in path_parts
    ]
    if prefixes:
        env["PATH"] = os.pathsep.join(prefixes + path_parts)
    return env


def _iter_js_runtime_paths(name: str) -> list[str]:
    seen: set[str] = set()
    candidates: list[str] = []
    extra = [os.path.join(directory, name) for directory in _JS_RUNTIME_BIN_DIRS]
    for candidate in [shutil.which(name), *extra]:
        if not candidate:
            continue
        resolved = os.path.realpath(candidate)
        if resolved in seen:
            continue
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            seen.add(resolved)
            candidates.append(candidate)
    return candidates


def _parse_version_tuple(text: str) -> Optional[tuple[int, ...]]:
    match = re.search(r"(\d+(?:\.\d+)*)", text)
    if not match:
        return None
    try:
        return tuple(int(part) for part in match.group(1).split("."))
    except ValueError:
        return None


def _js_runtime_version_ok(name: str, path: str) -> bool:
    try:
        process = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    version = _parse_version_tuple((process.stdout or process.stderr or "").strip())
    if version is None:
        return False
    if name == "deno":
        return version >= _DENO_MIN_VERSION
    if name == "node":
        return version[0] >= _NODE_MIN_MAJOR
    return False


@functools.lru_cache(maxsize=1)
def _find_js_runtime() -> Optional[tuple[str, str]]:
    """Return (runtime_name, absolute_path) for yt-dlp's YouTube JS solver.

    yt-dlp only enables Deno by default. GUI-launched AirType often has a
    stripped PATH that does not include Homebrew, so search well-known
    locations instead of relying on PATH alone. Node 22+ is a fallback and
    must be passed explicitly with --js-runtimes.
    """
    for name in ("deno", "node"):
        for path in _iter_js_runtime_paths(name):
            if _js_runtime_version_ok(name, path):
                return name, path
    return None


def _media_downloader_js_runtime_args() -> list[str]:
    runtime = _find_js_runtime()
    if not runtime:
        return []
    name, path = runtime
    return ["--js-runtimes", f"{name}:{path}"]


def _run_media_downloader(
    downloader_command: list[str],
    work_dir: str,
    url: str,
    format_selector: str,
    youtube_clients: Optional[str] = None,
) -> subprocess.CompletedProcess[str]:
    output_template = os.path.join(work_dir, "source.%(ext)s")
    is_bilibili = _is_bilibili_url(url)
    command = downloader_command + [
        "--no-playlist",
        "--max-filesize",
        "2G",
        "--retries",
        "20" if is_bilibili else "3",
        "--fragment-retries",
        "20" if is_bilibili else "3",
        "--write-info-json",
        "-f",
        format_selector,
        "-o",
        output_template,
    ]
    if is_bilibili:
        command.extend(["--continue", "--http-chunk-size", "512K", "--sleep-requests", "1"])
    command.extend(_media_downloader_site_args(url))
    command.extend(_media_downloader_browser_args(tuple(downloader_command), url))
    command.extend(_media_downloader_youtube_args(url, player_clients=youtube_clients))
    command.extend(_media_downloader_js_runtime_args())
    command.extend(_media_downloader_cookie_args())
    command.append(url)
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=60 * 30,
        env=_media_downloader_env(),
    )


def _is_bilibili_url(url: str) -> bool:
    host = urllib.parse.urlparse(url).netloc.lower()
    return "bilibili.com" in host or "b23.tv" in host


def _is_youtube_url(url: str) -> bool:
    host = urllib.parse.urlparse(url).netloc.lower()
    return "youtube.com" in host or "youtu.be" in host


def _media_downloader_youtube_args(
    url: str,
    *,
    download: bool = True,
    player_clients: Optional[str] = None,
) -> list[str]:
    if not _is_youtube_url(url):
        return []
    args: list[str] = ["--remote-components", "ejs:github"]
    if download:
        args.append("--check-formats")
    args.extend(
        [
            "--extractor-args",
            f"youtube:player_client={player_clients or 'default,mweb'}",
        ]
    )
    return args


def _resolve_media_url(url: str) -> str:
    if not _is_b23_url(url):
        return url

    resolved_url = _resolve_b23_with_urllib(url) or _resolve_b23_with_curl(url)
    return resolved_url if resolved_url and _is_bilibili_url(resolved_url) else url


def _resolve_b23_with_urllib(url: str) -> str:
    headers = _bilibili_browser_headers()
    for method in ("HEAD", "GET"):
        request = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.geturl()
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError):
            continue
    return ""


def _resolve_b23_with_curl(url: str) -> str:
    curl = shutil.which("curl")
    if not curl:
        return ""

    try:
        process = subprocess.run(
            [
                curl,
                "-L",
                "-sS",
                "-o",
                os.devnull,
                "-w",
                "%{url_effective}",
                "-A",
                _bilibili_user_agent(),
                "-H",
                "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "-H",
                "Accept-Language: zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""

    if process.returncode != 0:
        return ""
    return (process.stdout or "").strip()


def _bilibili_browser_headers() -> Dict[str, str]:
    return {
        "User-Agent": _bilibili_user_agent(),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    }


def _bilibili_user_agent() -> str:
    return (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    )


def _is_b23_url(url: str) -> bool:
    return "b23.tv" in urllib.parse.urlparse(url).netloc.lower()


def _media_downloader_site_args(url: str) -> list[str]:
    if _is_bilibili_url(url):
        referer = _bilibili_referer(url)
        return [
            "--referer",
            referer,
            "--add-header",
            f"Referer:{referer}",
            "--add-header",
            "Origin:https://www.bilibili.com",
            "--add-header",
            "Accept:application/json, text/plain, */*",
            "--add-header",
            "Accept-Language:zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            "--add-header",
            "Sec-Fetch-Dest:empty",
            "--add-header",
            "Sec-Fetch-Mode:cors",
            "--add-header",
            "Sec-Fetch-Site:same-site",
        ]
    return []


def _bilibili_referer(url: str) -> str:
    match = re.search(r"/video/([^/?#]+)", url, re.IGNORECASE)
    if match:
        return f"https://www.bilibili.com/video/{match.group(1)}/"
    return "https://www.bilibili.com/"


def _media_downloader_browser_args(downloader_command: tuple[str, ...], url: str) -> list[str]:
    if _is_bilibili_url(url):
        impersonate_target = _best_impersonate_target(downloader_command)
        if impersonate_target:
            return ["--impersonate", impersonate_target]
        return [
            "--user-agent",
            _bilibili_user_agent(),
        ]

    return []


@functools.lru_cache(maxsize=8)
def _best_impersonate_target(downloader_command: tuple[str, ...]) -> str:
    try:
        process = subprocess.run(
            [*downloader_command, "--list-impersonate-targets"],
            capture_output=True,
            text=True,
            timeout=10,
            env=_media_downloader_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""

    if process.returncode != 0:
        return ""

    target_output = process.stdout or ""
    candidates = [
        ("chrome-133:macos-15", "Chrome-133", "Macos-15"),
        ("chrome-131:macos-14", "Chrome-131", "Macos-14"),
        ("chrome-124:macos-14", "Chrome-124", "Macos-14"),
        ("chrome-133:linux", "Chrome-133", "Linux"),
        ("chrome-131:linux", "Chrome-131", "Linux"),
        ("chrome-124:linux", "Chrome-124", "Linux"),
        # Bilibili risk control returns a v_voucher-only playurl for UA Chrome/136.
        ("chrome-136:macos-15", "Chrome-136", "Macos-15"),
        ("chrome-136:linux", "Chrome-136", "Linux"),
    ]
    for target, client, os_name in candidates:
        if client in target_output and os_name in target_output:
            return target

    return "chrome" if "Chrome-" in target_output and "unavailable" not in target_output else ""


def _media_downloader_cookie_args() -> list[str]:
    ytdlp_settings = _read_backend_config_settings().get("ytdlp", {})
    cookies_path = str(ytdlp_settings.get("cookies") or "").strip()
    if cookies_path:
        return ["--cookies", os.path.expanduser(cookies_path)]

    cookies_browser = str(ytdlp_settings.get("cookies_from_browser") or "").strip()
    if cookies_browser:
        return ["--cookies-from-browser", cookies_browser]

    return []


def _youtube_media_http_403(detail: str) -> bool:
    return "unable to download video data: HTTP Error 403" in detail


def _youtube_ejs_scripts_missing(detail: str) -> bool:
    return (
        "Remote components" in detail
        or "n challenge solving failed" in detail
        or "challenge solver script" in detail
        or "Only images are available" in detail
        or "Requested format is not available" in detail
    )


def _youtube_js_runtime_hint() -> str:
    runtime = _find_js_runtime()
    if runtime:
        name, path = runtime
        return (
            f" AirType already passed --js-runtimes {name}:{path}. "
            "HTTP 403 on video data means YouTube rejected the media CDN URL after extraction. "
            "If it still fails, this WebUI host's IP may be blocked by YouTube "
            "(common for servers), or the video may need cookies in [webui.yt-dlp]."
        )
    return (
        " YouTube extraction requires Deno 2.3+ (recommended) or Node.js 22+ so yt-dlp can "
        "solve the player JavaScript challenge. Install Deno with: brew install deno "
        "then restart AirType. Updating yt-dlp or setting cookies does not replace the JavaScript runtime."
    )


def _youtube_ejs_scripts_hint() -> str:
    return (
        " Deno is present, but yt-dlp could not load the EJS challenge-solver scripts, "
        "so n-parameter solving failed and only images remained. "
        "AirType now passes --remote-components ejs:github so yt-dlp can fetch those scripts. "
        "Also install yt-dlp-ejs into the WebUI venv: python -m pip install -U yt-dlp-ejs"
    )


def _media_downloader_failure_hint(url: str, detail: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    is_youtube = _is_youtube_url(url)
    if ("bilibili.com" in host or "b23.tv" in host) and "HTTP Error 412" in detail:
        return (
            " BiliBili rejected the metadata request. AirType sends BiliBili browser-style headers "
            "and uses yt-dlp --impersonate when available. If this still fails, update yt-dlp, install "
            "a compatible curl_cffi package for impersonation, or provide logged-in cookies in "
            "[webui.yt-dlp] with cookies = \"/path/to/cookies.txt\" or cookies_from_browser = \"chrome\"."
        )

    missing_runtime = (
        "No supported JavaScript runtime could be found" in detail
        or "YouTube extraction without a JS runtime" in detail
    )
    if is_youtube and missing_runtime and _find_js_runtime() is None:
        return _youtube_js_runtime_hint()

    if is_youtube and _youtube_ejs_scripts_missing(detail):
        return _youtube_ejs_scripts_hint()

    if is_youtube and _youtube_media_http_403(detail):
        return _youtube_js_runtime_hint()

    return ""


def _title_from_url_response(url: str, headers: Any) -> str:
    disposition = headers.get("Content-Disposition", "")
    filename_match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', disposition, re.IGNORECASE)
    if filename_match:
        return urllib.parse.unquote(filename_match.group(1)).strip()

    parsed = urllib.parse.urlparse(url)
    basename = os.path.basename(parsed.path.rstrip("/"))
    return urllib.parse.unquote(basename) or parsed.netloc


def _yt_dlp_metadata(work_dir: str) -> Dict[str, Any]:
    info_paths = [
        os.path.join(work_dir, name)
        for name in os.listdir(work_dir)
        if name.endswith(".info.json") and os.path.isfile(os.path.join(work_dir, name))
    ]
    if not info_paths:
        return {}

    try:
        with open(max(info_paths, key=os.path.getmtime), "r", encoding="utf-8") as info_file:
            info = json.load(info_file)
    except (OSError, json.JSONDecodeError):
        return {}

    return {
        key: info.get(key)
        for key in (
            "id",
            "title",
            "fulltitle",
            "description",
            "duration",
            "uploader",
            "channel",
            "webpage_url",
            "original_url",
            "extractor",
            "extractor_key",
            "ext",
            "format",
            "format_id",
            "resolution",
            "upload_date",
            "timestamp",
        )
        if info.get(key) is not None
    }


def _join_url(endpoint: str, path: str) -> str:
    return endpoint.rstrip("/") + path


def _llm_base_endpoint(endpoint: str) -> str:
    endpoint = endpoint.rstrip("/")
    for suffix in ("/v1/models", "/models"):
        if endpoint.endswith(suffix):
            return endpoint[: -len(suffix)] or endpoint
    return endpoint


def _http_json(
    method: str,
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    data = None
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "AirType/1.0",
    }
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace").strip()
        detail = f"HTTP {error.code} from {url}"
        if body:
            detail += f": {body[:1000]}"
        raise ValueError(detail) from error


def _http_json_with_timeout(
    method: str,
    url: str,
    timeout: float,
    payload: Optional[Dict[str, Any]] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    data = None
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "AirType/1.0",
    }
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as error:
        raise ValueError(f"HTTP {error.code} from {url}") from error
    except urllib.error.URLError as error:
        raise ValueError(str(error.reason)) from error


def _check_local_llm_health(provider: str, endpoint: str, api_key: Optional[str] = None) -> None:
    provider = (provider or "").strip()
    endpoint = (endpoint or "").strip()
    if not endpoint:
        raise ValueError("No Local LLM endpoint configured.")

    base_endpoint = _llm_base_endpoint(endpoint)
    if provider == "ollama":
        _http_json_with_timeout("GET", _join_url(base_endpoint, "/api/tags"), 2, api_key=api_key)
        return

    if provider == "llama.cpp":
        for path in ("/health", "/props", "/v1/models", "/models"):
            try:
                _http_json_with_timeout("GET", _join_url(base_endpoint, path), 2, api_key=api_key)
                return
            except Exception:
                continue
        raise ValueError("Could not reach llama.cpp health, props, or models endpoints.")

    models_url = endpoint.rstrip("/") if endpoint.rstrip("/").endswith("/v1/models") else _join_url(base_endpoint, "/v1/models")
    _http_json_with_timeout("GET", models_url, 2, api_key=api_key)


def _llm_messages(system: Optional[str], prompt: str) -> list[Dict[str, str]]:
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return messages


def _strip_thinking_blocks(text: str) -> str:
    text = str(text or "")
    # A capped thinking budget can leak reasoning without an opening tag; the
    # real answer is whatever follows the last closing tag.
    closing = list(re.finditer(r"</think>|<\|/think\|>", text, flags=re.IGNORECASE))
    if closing:
        text = text[closing[-1].end():]
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", str(text or ""), flags=re.IGNORECASE)
    cleaned = re.sub(r"<\|think\|>[\s\S]*?<\|/?think\|>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^\s*</?think>\s*", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _message_text(message: Dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                parts.append(str(part.get("text") or part.get("content") or ""))
        content = "\n".join(parts)
    text = str(content or "").strip()
    if text:
        return text
    return str(message.get("reasoning_content") or message.get("reasoning") or "").strip()


def _request_with_thinking_step(request: LocalChatRequest) -> LocalChatRequest:
    step = str(request.step or "").strip()
    if not step:
        return request
    settings = _read_app_settings()
    capture_post = settings.get("capture_post") if isinstance(settings.get("capture_post"), dict) else {}
    if step == "tags":
        budget = thinking_budget_for_level(capture_post.get("tags_thinking_level"))
        if budget is None:
            return request.model_copy(
                update={"enable_thinking": False, "disable_thinking": True, "thinking_budget": None, "step": step}
            )
        return request.model_copy(
            update={"enable_thinking": True, "disable_thinking": False, "thinking_budget": budget, "step": step}
        )
    if thinking_enabled_for_step(step, capture_post.get("thinking_steps")):
        return request.model_copy(update={"enable_thinking": True, "disable_thinking": False, "step": step})
    return request.model_copy(update={"enable_thinking": False, "step": step})


def _apply_thinking_payload(payload_body: Dict[str, Any], request: LocalChatRequest) -> None:
    if request.enable_thinking:
        payload_body["think"] = True
        payload_body["chat_template_kwargs"] = {"enable_thinking": True}
        if request.thinking_budget and "options" not in payload_body:
            # oMLX / OpenAI-compatible local servers cap reasoning tokens here; Ollama has no equivalent.
            payload_body["thinking_budget"] = int(request.thinking_budget)
        return
    if request.disable_thinking:
        payload_body["think"] = False
        payload_body["chat_template_kwargs"] = {"enable_thinking": False}


def _resolve_step_route(step: str) -> Dict[str, Any]:
    """The route bound to an AI step. Unbound steps and plain chat use the default local server."""
    step = str(step or "").strip()
    if step not in ai_routes.AI_STEPS:
        return {"type": ai_routes.LOCAL_ROUTE_TYPE, "name": ""}
    try:
        ai_config = ai_routes.read_ai_config(CONFIG_PATH)
    except Exception as error:
        append_service_log("webui", f"could not read AI routes, using default local LLM: {error}")
        return {"type": ai_routes.LOCAL_ROUTE_TYPE, "name": ""}
    name = ai_config["steps"].get(step, "")
    if not name:
        return {"type": ai_routes.LOCAL_ROUTE_TYPE, "name": ""}
    for route in ai_config["routes"]:
        if route.get("name") == name:
            return route
    servers, _ = _read_backend_llm_servers()
    for server in servers:
        if server.get("name") == name:
            return {**server, "type": ai_routes.LOCAL_ROUTE_TYPE}
    append_service_log("webui", f"AI step {step} is bound to unknown route {name!r}; using default local LLM")
    return {"type": ai_routes.LOCAL_ROUTE_TYPE, "name": ""}


def _route_kind_label(route: Dict[str, Any]) -> str:
    """Short label such as 'Cloud · Grok CLI' or 'Local · oMLX' for progress messages."""
    if ai_routes.is_cloud_route(route):
        return f"Cloud · {route.get('name') or route.get('type')}"
    name = str(route.get("name") or "")
    if not name:
        settings = _read_app_settings()
        name = str(settings.get("default_llm_server_name") or settings.get("llm", {}).get("name") or "LLM")
    return f"Local · {name}"


def _step_route_label(step: str) -> str:
    try:
        return _route_kind_label(_resolve_step_route(step))
    except Exception:
        return "LLM"



_SAMPLING_FIELDS = ("top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty")


def _profile_sampling(profile: Dict[str, Any]) -> Dict[str, Any]:
    """Sampling knobs set on an llm-server profile; missing or invalid values are skipped."""
    values: Dict[str, Any] = {}
    if not isinstance(profile, dict):
        return values
    for field in _SAMPLING_FIELDS:
        raw = profile.get(field)
        if raw is None or raw == "":
            continue
        try:
            values[field] = int(raw) if field == "top_k" else float(raw)
        except (TypeError, ValueError):
            continue
    return values


def _sampling_payload(request: LocalChatRequest) -> Dict[str, Any]:
    return {
        field: getattr(request, field)
        for field in _SAMPLING_FIELDS
        if getattr(request, field) is not None
    }


def _request_with_profile_sampling(
    request: LocalChatRequest, route: Dict[str, Any]
) -> LocalChatRequest:
    """Fill unset sampling knobs from the local llm-server profile used for this step."""
    profile: Dict[str, Any] = {}
    if str(route.get("type") or "") == ai_routes.LOCAL_ROUTE_TYPE and route.get("name"):
        profile = route
    else:
        settings = _read_app_settings()
        llm = settings.get("llm", {}) if isinstance(settings.get("llm"), dict) else {}
        profile = llm
    updates = {
        field: value
        for field, value in _profile_sampling(profile).items()
        if getattr(request, field) is None
    }
    return request.model_copy(update=updates) if updates else request

def _request_for_local_route(request: LocalChatRequest, server: Dict[str, Any]) -> LocalChatRequest:
    """Point a request at a non-default local server bound to its step."""
    model = str(server.get("selected_model") or server.get("model") or "").strip()
    if not model:
        models = server.get("models") if isinstance(server.get("models"), list) else []
        model = next((str(candidate).strip() for candidate in models if str(candidate).strip()), "")
    if not model or not server.get("endpoint"):
        return request
    return request.model_copy(
        update={
            "provider": str(server.get("provider") or "llama.cpp"),
            "endpoint": str(server.get("endpoint")),
            "api_key": str(server.get("api_key") or "") or None,
            "model": model,
            "disable_thinking": bool(server.get("disable_thinking")),
            **_profile_sampling(server),
        }
    )


def _local_chat_response(request: LocalChatRequest) -> str:
    route = _resolve_step_route(request.step)
    route_type = str(route.get("type") or "")
    if route_type == "grok-cli":
        grok_text = _grok_cli_response(request, route)
        if grok_text is not None:
            return grok_text
    elif route_type in ai_routes.API_ROUTE_TYPES:
        api_text = _cloud_api_response(request, route)
        if api_text is not None:
            return api_text
    elif route_type in cli_routes.CLI_ROUTE_TYPES:
        cli_text = _cli_route_response(request, route)
        if cli_text is not None:
            return cli_text
    elif route.get("name"):
        request = _request_for_local_route(request, route)
    request = _request_with_profile_sampling(request, route)
    with _llm_lock:
        request = _request_with_thinking_step(request)
        started = time.monotonic()
        result: tuple[str, Any] = ("", None)
        success = False
        try:
            result = _local_chat_completion(request)
            success = True
            return result[0]
        finally:
            _record_llm_usage(request, result[1], result[0], started, success)


class GrokCorrectFailed(RuntimeError):
    """Grok could not correct a typo chunk; the caller keeps the original text."""


def _grok_cli_response(request: LocalChatRequest, route: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Run a step bound to a grok-cli route; None means use the default local LLM.

    The ``correct`` step never falls back: the local model does not fix typos,
    so a Grok failure raises GrokCorrectFailed and the chunk stays as-is.
    """
    settings = route if route is not None else _resolve_step_route(request.step)
    if settings.get("type") != "grok-cli":
        return None
    is_correct = str(request.step or "").strip() == "correct"
    timeout = grok_cli.step_timeout(settings, request.step)
    attempts = 2 if is_correct else 1
    usage_request = request.model_copy(update={"provider": "grok-cli", "model": settings["model"] or "grok-cli"})
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        try:
            text, payload = grok_cli.run_grok_cli(request.system or "", request.prompt, settings, timeout=timeout)
        except grok_cli.GrokTimeout as error:
            _record_llm_usage(usage_request, None, "", started, False)
            if attempt < attempts:
                append_service_log("webui", f"grok-cli {request.step} timed out ({error}); retrying once")
                continue
            if is_correct:
                raise GrokCorrectFailed(f"grok-cli correct failed after {attempts} attempts: {error}") from error
            append_service_log("webui", f"grok-cli {request.step} failed, falling back to local LLM: {error}")
            return None
        except Exception as error:
            _record_llm_usage(usage_request, None, "", started, False)
            if is_correct:
                raise GrokCorrectFailed(f"grok-cli correct failed: {error}") from error
            append_service_log("webui", f"grok-cli {request.step} failed, falling back to local LLM: {error}")
            return None
        usage_request = usage_request.model_copy(update={"model": grok_cli.payload_model(payload, settings["model"])})
        _record_llm_usage(usage_request, grok_cli.usage_payload(payload), text, started, True)
        return _strip_thinking_blocks(text)
    return None


def _openai_api_chat(request: LocalChatRequest, route: Dict[str, Any]) -> tuple[str, Dict[str, Any]]:
    """One chat completion against an OpenAI-compatible cloud API (xAI, OpenAI, Gemini)."""
    body: Dict[str, Any] = {
        "model": request.model,
        "messages": _llm_messages(request.system, request.prompt),
    }
    if route.get("type") != "chatgpt":
        # Newer OpenAI models only accept the default temperature.
        body["temperature"] = request.temperature
    payload = _http_json(
        "POST",
        ai_routes.openai_api_url(str(route.get("endpoint") or ""), "/chat/completions"),
        body,
        api_key=request.api_key,
    )
    choices = payload.get("choices", [])
    if not choices:
        return "", payload
    return _strip_thinking_blocks(_message_text(choices[0].get("message") or {})), payload


def _cloud_api_response(request: LocalChatRequest, route: Dict[str, Any]) -> Optional[str]:
    """Run a step through a cloud chat API; same fallback rules as grok-cli."""
    route_type = str(route.get("type") or "")
    defaults = ai_routes.API_ROUTE_DEFAULTS.get(route_type, {})
    is_correct = str(request.step or "").strip() == "correct"
    api_request = request.model_copy(
        update={
            "provider": route_type,
            "endpoint": str(route.get("endpoint") or defaults.get("endpoint") or ""),
            "api_key": str(route.get("api_key") or "") or None,
            "model": str(route.get("model") or defaults.get("model") or ""),
            "enable_thinking": False,
            "disable_thinking": False,
        }
    )
    started = time.monotonic()
    try:
        if not api_request.api_key:
            raise RuntimeError(f"route {route.get('name')!r} has no API key")
        text, payload = _openai_api_chat(api_request, {**route, "endpoint": api_request.endpoint})
        if not text.strip():
            raise RuntimeError(f"{route_type} returned empty text")
    except Exception as error:
        _record_llm_usage(api_request, None, "", started, False)
        if is_correct:
            raise GrokCorrectFailed(f"{route_type} correct failed: {error}") from error
        append_service_log("webui", f"{route_type} {request.step} failed, falling back to local LLM: {error}")
        return None
    _record_llm_usage(api_request, payload, text, started, True)
    return text


def _cli_route_response(request: LocalChatRequest, route: Dict[str, Any]) -> Optional[str]:
    """Run a step through Codex / Claude Code CLI; same retry and fallback rules as grok-cli."""
    route_type = str(route.get("type") or "")
    is_correct = str(request.step or "").strip() == "correct"
    timeout = int(route.get("correct_timeout_seconds" if is_correct else "timeout_seconds") or 180)
    attempts = 2 if is_correct else 1
    usage_request = request.model_copy(update={"provider": route_type, "model": route.get("model") or route_type})
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        try:
            text, usage = cli_routes.run_cli_route(route, request.system or "", request.prompt, timeout)
        except cli_routes.CliTimeout as error:
            _record_llm_usage(usage_request, None, "", started, False)
            if attempt < attempts:
                append_service_log("webui", f"{route_type} {request.step} timed out ({error}); retrying once")
                continue
            if is_correct:
                raise GrokCorrectFailed(f"{route_type} correct failed after {attempts} attempts: {error}") from error
            append_service_log("webui", f"{route_type} {request.step} failed, falling back to local LLM: {error}")
            return None
        except Exception as error:
            _record_llm_usage(usage_request, None, "", started, False)
            if is_correct:
                raise GrokCorrectFailed(f"{route_type} correct failed: {error}") from error
            append_service_log("webui", f"{route_type} {request.step} failed, falling back to local LLM: {error}")
            return None
        _record_llm_usage(usage_request, usage or None, text, started, True)
        return _strip_thinking_blocks(text)
    return None


def _record_llm_usage(request: LocalChatRequest, payload: Any, text: str, started: float, success: bool) -> None:
    """Append the call to llm-usage.jsonl; never raises."""
    try:
        usage_stats.log_llm_usage(
            WEBUI_DATA_DIR,
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "step": str(request.step or "chat"),
                "job_id": _llm_job_id.get() or None,
                "provider": request.provider,
                "model": request.model,
                **usage_stats.usage_from_payload(payload),
                "input_chars": len(request.system or "") + len(request.prompt or ""),
                "output_chars": len(text or ""),
                "duration_ms": int((time.monotonic() - started) * 1000),
                "success": success,
            },
        )
    except Exception:
        pass


def _local_chat_response_unlocked(request: LocalChatRequest) -> str:
    return _local_chat_completion(request)[0]


def _local_chat_completion(request: LocalChatRequest) -> tuple[str, Dict[str, Any]]:
    if request.provider == "ollama":
        options = {
            "temperature": request.temperature,
            "num_ctx": _request_context_length(request),
        }
        payload_body: Dict[str, Any] = {
            "model": request.model,
            "stream": False,
            "messages": _llm_messages(request.system, request.prompt),
            "options": options,
        }
        _apply_thinking_payload(payload_body, request)
        payload = _http_json(
            "POST",
            _join_url(_llm_base_endpoint(request.endpoint), "/api/chat"),
            payload_body,
            api_key=request.api_key,
        )
        return _strip_thinking_blocks(_message_text(payload.get("message") or {})), payload

    payload_body = {
        "model": request.model,
        "messages": _llm_messages(request.system, request.prompt),
        "temperature": request.temperature,
        **({"n_ctx": _request_context_length(request)} if request.provider == "llama.cpp" else {}),
        **_sampling_payload(request),
    }
    _apply_thinking_payload(payload_body, request)
    payload = _http_json(
        "POST",
        _join_url(_llm_base_endpoint(request.endpoint), "/v1/chat/completions"),
        payload_body,
        api_key=request.api_key,
    )
    choices = payload.get("choices", [])
    if not choices:
        return "", payload
    return _strip_thinking_blocks(_message_text(choices[0].get("message") or {})), payload


def _request_context_length(request: LocalChatRequest) -> int:
    return request.context_length or request.context or 8192


def _configured_llm_request(
    *,
    system: str,
    prompt: str,
    temperature: float,
    disable_thinking: bool = False,
) -> tuple[LocalChatRequest, str]:
    settings = _read_app_settings()
    llm = settings.get("llm", {}) if isinstance(settings.get("llm"), dict) else {}
    model = str(llm.get("model") or llm.get("selected_model") or "").strip()
    if not model:
        models = llm.get("models")
        if isinstance(models, list):
            model = next((str(candidate).strip() for candidate in models if str(candidate).strip()), "")
    if not model:
        raise ValueError("Local LLM model is not configured")

    server_name = str(llm.get("name") or settings.get("default_llm_server_name") or "default")
    return (
        LocalChatRequest(
            provider=str(llm.get("provider") or "llama.cpp"),
            endpoint=str(llm.get("endpoint") or "http://127.0.0.1:8080"),
            api_key=str(llm.get("api_key") or "") or None,
            model=model,
            system=system,
            prompt=prompt,
            temperature=temperature,
            context_length=min(int(llm.get("contextLength", 8192) or 8192), 4096),
            disable_thinking=disable_thinking or bool(llm.get("disable_thinking")),
        ),
        server_name,
    )


def _mark_ime_transcription_as_raw_asr(result: Dict[str, Any]) -> Dict[str, Any]:
    raw_text = str(result.get("text") or "").strip()
    if not raw_text:
        return result

    debug = result.setdefault("debug", {})
    debug["ime_correction"] = {
        "enabled": False,
        "original_text": raw_text,
        "skipped": True,
        "reason": "IME mode returns raw ASR text without LLM polishing.",
    }
    return result


def _ollama_model_details(endpoint: str, model: str, api_key: Optional[str] = None) -> Dict[str, Any]:
    try:
        return _http_json("POST", _join_url(endpoint, "/api/show"), {"model": model}, api_key=api_key)
    except Exception:
        return {}


def _llamacpp_models(endpoint: str, api_key: Optional[str] = None) -> list[Dict[str, Any]]:
    payload = _llamacpp_models_payload(endpoint, api_key)
    props = {}
    if payload is None:
        props = _llamacpp_props(endpoint, api_key=api_key)
        if not props:
            raise ValueError("Could not read llama.cpp /models or /props.")
        payload = {"data": []}

    models = []
    for item in payload.get("data", []):
        name = item.get("id", "")
        if not name:
            continue

        props = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        if not props:
            props = _llamacpp_props(endpoint, name, api_key=api_key)
        models.append(
            {
                "name": name,
                "path": item.get("path") or props.get("model_path"),
                "status": item.get("status", {}).get("value") if isinstance(item.get("status"), dict) else item.get("status"),
                "context_length": _llamacpp_context_length(props) or _model_context_length(props),
                "context_source": "llama.cpp runtime n_ctx",
            }
        )

    if models:
        return models

    props = props or _llamacpp_props(endpoint, api_key=api_key)
    if not props:
        return []

    model_name = os.path.basename(props.get("model_path", "")) or "loaded-model"
    return [
        {
            "name": model_name,
            "path": props.get("model_path"),
            "status": "loaded",
            "context_length": _llamacpp_context_length(props) or _model_context_length(props),
            "context_source": "llama.cpp runtime n_ctx",
        }
    ]


def _llamacpp_models_payload(endpoint: str, api_key: Optional[str] = None) -> Optional[Dict[str, Any]]:
    endpoint = endpoint.rstrip("/")
    if endpoint.endswith("/v1/models") or endpoint.endswith("/models"):
        try:
            return _http_json("GET", endpoint, api_key=api_key)
        except Exception:
            return None

    base_endpoint = _llm_base_endpoint(endpoint)
    for path in ("/v1/models", "/models", "/models?reload=1"):
        try:
            return _http_json("GET", _join_url(base_endpoint, path), api_key=api_key)
        except Exception:
            continue
    return None


def _llamacpp_props(
    endpoint: str,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    endpoint = _llm_base_endpoint(endpoint)
    paths = ["/props"]
    if model:
        quoted_model = urllib.parse.quote(model, safe="")
        paths.insert(0, f"/props?model={quoted_model}&autoload=false")

    for path in paths:
        try:
            return _http_json("GET", _join_url(endpoint, path), api_key=api_key)
        except Exception:
            continue
    return {}


def _llamacpp_context_length(props: Dict[str, Any]) -> Optional[int]:
    default_generation_settings = props.get("default_generation_settings", {})
    for value in (
        default_generation_settings.get("n_ctx"),
        props.get("n_ctx"),
    ):
        try:
            if value:
                return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _model_context_length(model_info: Dict[str, Any]) -> Optional[int]:
    for key, value in model_info.items():
        if key.endswith(".context_length") or key == "context_length":
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


def _configured_context_length(parameters: Optional[str]) -> Optional[int]:
    if not parameters:
        return None

    for line in parameters.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "num_ctx":
            try:
                return int(parts[1])
            except ValueError:
                return None
    return None


def _create_job(
    source_name: str,
    source_size: Optional[int],
    source_type: str,
    request_info: Optional[Dict[str, Any]] = None,
    record_type: str = TRANSCRIPT_RECORD_TYPE,
) -> str:
    record_type = _normalize_record_type(record_type)
    job_id = _new_record_id(record_type)
    os.makedirs(_job_dir(job_id, record_type), exist_ok=True)
    transcription_jobs[job_id] = {
        "job_id": job_id,
        "record_type": record_type,
        "status": "queued",
        "progress": 1,
        "message": "Queued",
        "source_name": source_name,
        "source_size": source_size,
        "source_type": source_type,
        "source_metadata": None,
        "details": {},
        "request": request_info or {},
        "job_dir": _job_dir(job_id, record_type),
        "source_path": None,
        "partial_segments": [],
        "result": None,
        "error": None,
        "cancel_event": threading.Event(),
        "process": None,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_job_record(job_id)
    return job_id


def _public_job(job: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "status": job["status"],
        "progress": job["progress"],
        "message": job["message"],
        "title": job.get("title"),
        "source_name": job["source_name"],
        "source_size": job["source_size"],
        "source_type": job["source_type"],
        "source_url": _source_url(job),
        "source_metadata": job.get("source_metadata"),
        "details": job.get("details") or {},
        "partial_segments": job["partial_segments"],
        "result": job["result"],
        "error": job["error"],
        "article_error": job.get("article_error"),
        "ai_tags": job.get("ai_tags"),
        "ai_tags_error": job.get("ai_tags_error"),
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
    }


def _attach_clip_request(job_id: str, kind: str, source: str, notes: str = "", origin: str = "manual") -> str:
    clip = clip_requests.create(kind=kind, source=source, notes=notes, origin=origin)
    transcription_jobs[job_id]["clip_request_id"] = clip["id"]
    clip_requests.update(clip["id"], job_id=job_id)
    return str(clip["id"])


def _partial_transcript(job: Dict[str, Any]) -> str:
    segments = job.get("partial_segments") or []
    parts = [str(segment.get("text") or "").strip() for segment in segments if isinstance(segment, dict)]
    return "\n".join(part for part in parts if part)


def _sync_voice_clip(job_id: str) -> None:
    job = transcription_jobs.get(job_id)
    if not job:
        return
    clip_id = str(job.get("clip_request_id") or "")
    if not clip_id:
        return
    current = clip_requests.get(clip_id)
    if not current or current.get("published"):
        return
    status = str(job.get("status") or "")
    if status == "queued":
        clip_requests.update(clip_id, status="queued", progress=job.get("progress") or 0, message=job.get("message") or "Queued")
        return
    if status in {"downloading", "running"}:
        clip_requests.update(
            clip_id,
            status="running",
            progress=job.get("progress") or 0,
            message=job.get("message") or "In progress",
            title=str(job.get("title") or ""),
            content=_voice_clip_source_text(job, _partial_transcript(job)),
        )
        return
    if job_id in _voice_publish_guard:
        return
    _voice_publish_guard.add(job_id)
    try:
        fresh = clip_requests.get(clip_id)
        if not fresh or fresh.get("published"):
            return
        if status == "cancelled":
            clip_requests.update(clip_id, status="failed", progress=100, message="Failed", error="Stopped by user", published=True)
            return
        if status == "failed":
            clip_requests.update(
                clip_id,
                status="failed",
                progress=100,
                message="Failed",
                error=str(job.get("error") or "Failed"),
                published=True,
            )
            return
        if status != "completed":
            return
        record = _record_data(job_id, job)
        transcript = _record_transcript_text(record)
        source_text = _voice_clip_source_text(job, transcript)
        article = job.get("article") if isinstance(job.get("article"), dict) else {}
        article_text = str(article.get("text") or "").strip()
        if not article_text and source_text:
            try:
                generated = _generate_transcription_article(record, transcript_text=source_text)
                job["article"] = generated
                article_text = str(generated.get("text") or "").strip()
            except Exception as error:
                append_service_log("webui", f"clip article generation failed: {error}")
        title = str(job.get("title") or job.get("source_name") or "Untitled transcript")
        capture_post = _read_app_settings().get("capture_post") or {}
        if article_text or source_text:
            clip_requests.update(clip_id, progress=96, message="AI title")
            source_title = title
            title = clip_pipeline.generate_ai_title(
                article_text or source_text, title, capture_post=capture_post, chat=_clip_chat
            )
            title = clip_pipeline.with_episode_label(title, source_title)
        tags = str(job.get("ai_tags") or "")
        if not tags and (article_text or source_text):
            try:
                tags = _generate_transcription_tags(article_text or source_text, title, job_id)
                job["ai_tags"] = tags
            except Exception as error:
                append_service_log("webui", f"clip tag generation failed: {error}")
        source_url = _source_url(job)
        guid = ""
        if source_url:
            try:
                guid = note_guid_for_source(source_url)
            except Exception:
                guid = ""
        clip_pipeline.finish_voice(
            clip_id,
            content=_note_transcript(source_text),
            polished=article_text,
            title=title,
            ai_tags=tags,
            sources=[source_url] if source_url else [],
            guid=guid,
        )
        _autosave_clip_to_obsidian(clip_id)
    finally:
        _voice_publish_guard.discard(job_id)


def _update_job(job_id: str, **updates: Any) -> None:
    job = transcription_jobs[job_id]
    job.update(updates)
    job["updated_at"] = datetime.now(timezone.utc).isoformat()
    _write_job_record(job_id)
    _sync_voice_clip(job_id)


def _update_job_details(job_id: str, **updates: Any) -> None:
    job = transcription_jobs[job_id]
    details = dict(job.get("details") or {})
    details.update({key: value for key, value in updates.items() if value is not None})
    _update_job(job_id, details=details)


def _update_job_source(job_id: str, source_path: str) -> None:
    size = os.path.getsize(source_path) if os.path.exists(source_path) else None
    _update_job(
        job_id,
        source_path=source_path,
        source_size=size if size is not None else transcription_jobs[job_id]["source_size"],
    )


def _normalize_record_type(record_type: Optional[str]) -> str:
    if (record_type or "").strip().lower() == IME_RECORD_TYPE:
        return IME_RECORD_TYPE
    return TRANSCRIPT_RECORD_TYPE


def _select_direct_record_type(
    record_type: Optional[str],
    filename: Optional[str],
    content_type: Optional[str],
    beam_size: Optional[int],
) -> str:
    if record_type:
        return _normalize_record_type(record_type)

    # The floating IME client sends short microphone captures as recording.wav
    # with the low-latency ASR options. This keeps older clients separated even
    # if they still post to /api/transcribe without record_type=ime.
    if (
        (filename or "").strip().lower() == "recording.wav"
        and (content_type or "").strip().lower().startswith("audio/")
        and beam_size == 1
    ):
        return IME_RECORD_TYPE

    return TRANSCRIPT_RECORD_TYPE


def _new_record_id(record_type: Optional[str]) -> str:
    while True:
        record_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        if not os.path.exists(_job_dir(record_id, record_type)):
            return record_id
        time.sleep(0.2)


def _is_valid_record_id(record_id: str) -> bool:
    return bool(RECORD_ID_PATTERN.fullmatch(record_id))


def _record_type_dir(record_type: Optional[str]) -> str:
    return os.path.join(RECORDS_DIR, _normalize_record_type(record_type))


def _job_record_type(job_id: str) -> str:
    job = transcription_jobs.get(job_id)
    if job:
        return _normalize_record_type(job.get("record_type"))
    for record_type in (TRANSCRIPT_RECORD_TYPE, IME_RECORD_TYPE):
        if os.path.exists(os.path.join(_record_type_dir(record_type), job_id, "record.json")):
            return record_type
    return TRANSCRIPT_RECORD_TYPE


def _job_dir(job_id: str, record_type: Optional[str] = None) -> str:
    selected_record_type = _normalize_record_type(record_type) if record_type else _job_record_type(job_id)
    if record_type is None:
        candidate = os.path.join(_record_type_dir(selected_record_type), job_id)
        if os.path.exists(candidate):
            return candidate
    return os.path.join(_record_type_dir(selected_record_type), job_id)


def _record_path(job_id: str, record_type: Optional[str] = None) -> str:
    return os.path.join(_job_dir(job_id, record_type), "record.json")


def _write_job_record(job_id: str) -> None:
    job = transcription_jobs.get(job_id)
    if not job:
        return
    os.makedirs(_job_dir(job_id), exist_ok=True)
    with open(_record_path(job_id), "w", encoding="utf-8") as record_file:
        json.dump(_record_data(job_id, job), record_file, ensure_ascii=False, indent=2)


def _write_direct_transcription_record(
    record_type: str,
    source_name: str,
    source_type: str,
    source_bytes: bytes,
    request_info: Dict[str, Any],
    result: Dict[str, Any],
) -> str:
    record_type = _normalize_record_type(record_type)
    job_id = _new_record_id(record_type)
    job_dir = _job_dir(job_id, record_type)
    os.makedirs(job_dir, exist_ok=True)

    source_ext = os.path.splitext(source_name)[1] or ".media"
    source_path = os.path.join(job_dir, f"source{source_ext}")
    with open(source_path, "wb") as source_file:
        source_file.write(source_bytes)

    now = datetime.now(timezone.utc).isoformat()
    record = _record_data(
        job_id,
        {
            "job_id": job_id,
            "record_type": record_type,
            "status": "completed",
            "progress": 100,
            "message": "Transcript ready",
            "source_name": source_name,
            "source_size": len(source_bytes),
            "source_type": source_type,
            "source_metadata": None,
            "request": request_info,
            "source_path": source_path,
            "result": result,
            "error": None,
            "created_at": now,
            "updated_at": now,
        },
    )
    with open(_record_path(job_id, record_type), "w", encoding="utf-8") as record_file:
        json.dump(record, record_file, ensure_ascii=False, indent=2)
    return job_id


def _record_data(job_id: str, job: Dict[str, Any]) -> Dict[str, Any]:
    result = job.get("result") or {}
    segments = result.get("segments") or []
    source_path = job.get("source_path")
    record_type = _normalize_record_type(job.get("record_type"))
    job_dir = _job_dir(job_id, record_type)
    source_url = _source_url(job)
    record = {
        "job_id": job_id,
        "record_type": record_type,
        "title": _record_title(job),
        "status": job.get("status"),
        "progress": job.get("progress"),
        "message": job.get("message"),
        "source": {
            "name": job.get("source_name"),
            "type": job.get("source_type"),
            "size": job.get("source_size"),
            "url": source_url,
            "path": source_path,
            "relative_path": os.path.relpath(source_path, job_dir) if source_path else None,
            "metadata": job.get("source_metadata"),
        },
        "request": job.get("request") or {},
        "details": job.get("details") or {},
        "result": {
            "language": result.get("language"),
            "duration": result.get("duration"),
            "segment_count": len(segments),
            "text_length": len(result.get("text", "") or ""),
            "debug": result.get("debug"),
        } if result else None,
        "transcript": {
            "success": result.get("success", True),
            "text": result.get("text", ""),
            "language": result.get("language"),
            "duration": result.get("duration"),
            "segments": segments,
            "debug": result.get("debug"),
        } if result else None,
        "whisper_server_debug": result.get("debug") if result else None,
        "error": job.get("error"),
        "article_error": job.get("article_error"),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
    }
    if isinstance(job.get("article"), dict):
        record["article"] = job["article"]
    if job.get("ai_tags"):
        record["ai_tags"] = job["ai_tags"]
    if job.get("ai_tags_error"):
        record["ai_tags_error"] = job["ai_tags_error"]
    return record


def _record_title(job: Dict[str, Any]) -> str:
    if job.get("title"):
        return job["title"]
    metadata_title = _metadata_title(job.get("source_metadata"))
    if metadata_title:
        return metadata_title
    source_name = job.get("source_name") or "Untitled transcript"
    parsed = urllib.parse.urlparse(source_name)
    if parsed.scheme and parsed.netloc:
        return parsed.path.rstrip("/").split("/")[-1] or parsed.netloc
    return os.path.basename(source_name) or source_name


def _metadata_title(metadata: Optional[Dict[str, Any]]) -> Optional[str]:
    if not metadata:
        return None

    for key in ("title", "fulltitle"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _source_url(job: Dict[str, Any]) -> Optional[str]:
    request_info = job.get("request") if isinstance(job.get("request"), dict) else {}
    request_url = request_info.get("url")
    if isinstance(request_url, str) and request_url.strip():
        return request_url.strip()

    metadata = job.get("source_metadata") if isinstance(job.get("source_metadata"), dict) else {}
    for key in ("webpage_url", "url", "original_url", "resolved_url"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _metadata_file_size(metadata: Optional[Dict[str, Any]]) -> Optional[int]:
    if not metadata:
        return None

    for key in ("filesize", "filesize_approx", "content_length"):
        value = metadata.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
        if isinstance(value, str) and value.isdigit():
            return int(value)
    return None


def _metadata_duration(metadata: Optional[Dict[str, Any]]) -> Optional[float]:
    if not metadata:
        return None

    value = metadata.get("duration")
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    if isinstance(value, str):
        try:
            parsed = float(value)
        except ValueError:
            return None
        return parsed if parsed > 0 else None
    return None


def _probe_media_duration(source_path: str) -> Optional[float]:
    if not source_path or not os.path.exists(source_path):
        return None

    try:
        process = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                source_path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    if process.returncode != 0:
        return None
    try:
        duration = float((process.stdout or "").strip())
    except ValueError:
        return None
    return duration if duration > 0 else None


def format_bytes(value: int) -> str:
    size = float(max(0, value))
    units = ("B", "KB", "MB", "GB")
    unit_index = 0
    while size >= 1024 and unit_index < len(units) - 1:
        size /= 1024
        unit_index += 1
    precision = 0 if size >= 10 or unit_index == 0 else 1
    return f"{size:.{precision}f} {units[unit_index]}"


def _list_transcription_records(record_type: Optional[str] = None) -> list[Dict[str, Any]]:
    record_dir = _record_type_dir(record_type or TRANSCRIPT_RECORD_TYPE)
    if not os.path.isdir(record_dir):
        return []

    records = []
    for name in os.listdir(record_dir):
        path = os.path.join(record_dir, name, "record.json")
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as record_file:
                records.append(_record_summary(json.load(record_file)))
        except (OSError, json.JSONDecodeError):
            continue
    records.sort(key=lambda record: record.get("updated_at") or "", reverse=True)
    return records


def _read_transcription_record(job_id: str, record_type: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not _is_valid_record_id(job_id):
        return None

    path = _record_path(job_id, record_type)
    if not os.path.exists(path):
        return None

    try:
        with open(path, "r", encoding="utf-8") as record_file:
            return json.load(record_file)
    except (OSError, json.JSONDecodeError):
        return None


def _save_transcription_record(job_id: str, record: Dict[str, Any], record_type: Optional[str] = None) -> None:
    os.makedirs(_job_dir(job_id, record_type), exist_ok=True)
    with open(_record_path(job_id, record_type), "w", encoding="utf-8") as record_file:
        json.dump(record, record_file, ensure_ascii=False, indent=2)


def _record_transcript_text(record: Dict[str, Any]) -> str:
    transcript = record.get("transcript") if isinstance(record.get("transcript"), dict) else {}
    segments = transcript.get("segments") if isinstance(transcript, dict) else []
    if isinstance(segments, list):
        lines = [
            str(segment.get("text") or "").strip()
            for segment in segments
            if isinstance(segment, dict) and str(segment.get("text") or "").strip()
        ]
        if lines:
            return "\n".join(lines)
    return str(transcript.get("text") or "").strip()


TYPO_CHUNK_CHARS = 2000
TYPO_SYSTEM_PROMPT = (
    "你是逐字稿校對員。只修正明顯錯字、同音誤識與專有名詞，"
    "不得摘要、刪句、合併或拆開行、改寫語氣，也不得加入新資訊。"
)
TYPO_USER_PROMPT = """請修正以下逐字稿的錯字。

要求：
1. 每一行各自保留，行數必須與原文相同。
2. 只改錯字與同音誤識，不潤飾、不摘要、不增刪句子。
3. 只輸出修正後的逐字稿，不要說明。
{reference_rule}
{reference}逐字稿：
{source}"""
TYPO_REFERENCE_RULE = (
    "4. 下方「參考資料」是這集節目／影片的標題、頻道與說明，只用來核對被聽錯的人名、節目名、"
    "品牌、網址與專有名詞，名稱以參考資料的寫法為準；參考資料不是逐字稿的一部分，"
    "不得把其中的內容抄進逐字稿，也不得因此增加句子。\n"
)
TYPO_REFERENCE_DESCRIPTION_CHARS = 3000
TYPO_REFERENCE_FIELDS = (
    ("title", "標題"),
    ("series", "節目"),
    ("album", "節目"),
    ("playlist_title", "播放清單"),
    ("channel", "頻道"),
    ("uploader", "上傳者"),
    ("artist", "作者"),
    ("creator", "作者"),
)
# Per-line sanity bounds when the line count matches: corrected length must stay
# within [len*LOW - SLACK, len*HIGH + SLACK] or that single line keeps the original.
TYPO_LINE_RATIO_LOW = 0.5
TYPO_LINE_RATIO_HIGH = 2.0
TYPO_LINE_SLACK_CHARS = 4


def _typo_reference_context(metadata: Any) -> str:
    """Title/channel/description/tags from the source, for proper-noun fixes only."""
    if not isinstance(metadata, dict):
        return ""
    lines: list[str] = []
    seen: set[str] = set()
    for key, label in TYPO_REFERENCE_FIELDS:
        value = str(metadata.get(key) or "").strip()
        if value and value not in seen:
            seen.add(value)
            lines.append(f"{label}：{value}")
    page_url = str(metadata.get("webpage_url") or metadata.get("url") or "").strip()
    if page_url:
        lines.append(f"網址：{urllib.parse.unquote(page_url)}")
    tags = metadata.get("tags")
    if isinstance(tags, list):
        tag_text = "、".join(str(tag).strip() for tag in tags[:30] if str(tag).strip())
        if tag_text:
            lines.append(f"標籤：{tag_text}")
    description = str(metadata.get("description") or "").strip()
    if description:
        if len(description) > TYPO_REFERENCE_DESCRIPTION_CHARS:
            description = description[:TYPO_REFERENCE_DESCRIPTION_CHARS].rstrip() + "…"
        lines.append(f"說明：\n{description}")
    return "\n".join(lines).strip()


def _typo_user_prompt(source: str, reference: str = "") -> str:
    reference = (reference or "").strip()
    if not reference:
        return TYPO_USER_PROMPT.format(reference_rule="", reference="", source=source)
    block = f"參考資料（僅供核對專有名詞，不是逐字稿）：\n<<<\n{reference}\n>>>\n\n"
    return TYPO_USER_PROMPT.format(reference_rule=TYPO_REFERENCE_RULE, reference=block, source=source)


def _chunk_transcript_lines(lines: list[str], limit: int = TYPO_CHUNK_CHARS) -> list[list[str]]:
    chunks: list[list[str]] = []
    current: list[str] = []
    size = 0
    for line in lines:
        line_size = len(line) + 1
        if current and size + line_size > limit:
            chunks.append(current)
            current = []
            size = 0
        current.append(line)
        size += line_size
    if current:
        chunks.append(current)
    return chunks


def _strip_model_fence(text: str) -> str:
    stripped = str(text or "").strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _typo_line_ok(source: str, corrected: str) -> bool:
    size = len(source)
    low = size * TYPO_LINE_RATIO_LOW - TYPO_LINE_SLACK_CHARS
    high = size * TYPO_LINE_RATIO_HIGH + TYPO_LINE_SLACK_CHARS
    return bool(corrected) and low <= len(corrected) <= high


def _review_typo_lines(source_lines: list[str], corrected_text: str) -> tuple[list[str], str, list[int]]:
    """Return (lines, reason, rejected_line_indexes).

    reason is "" when every line was accepted, "line-count" when alignment is
    impossible (whole chunk keeps the original), or "line-length" when only the
    listed lines kept their original text.
    """
    corrected = [line.strip() for line in _strip_model_fence(corrected_text).splitlines() if line.strip()]
    if len(corrected) != len(source_lines):
        return list(source_lines), "line-count", list(range(len(source_lines)))
    accepted: list[str] = []
    rejected: list[int] = []
    for index, (source, candidate) in enumerate(zip(source_lines, corrected)):
        if _typo_line_ok(source, candidate):
            accepted.append(candidate)
        else:
            accepted.append(source)
            rejected.append(index)
    return accepted, ("line-length" if rejected else ""), rejected


def _accepted_typo_lines(source_lines: list[str], corrected_text: str) -> list[str]:
    """Keep the original chunk when lines cannot be aligned, else keep only bad lines."""
    return _review_typo_lines(source_lines, corrected_text)[0]


def _llm_correct_transcript_chunk(job_id: str, lines: list[str], reference: str = "") -> str:
    settings = _read_app_settings()
    llm = settings.get("llm", {}) if isinstance(settings.get("llm"), dict) else {}
    model = str(llm.get("model") or llm.get("selected_model") or "").strip()
    if not model:
        models = llm.get("models")
        if isinstance(models, list):
            model = next((str(candidate).strip() for candidate in models if str(candidate).strip()), "")
    if not model:
        raise ValueError("Local LLM model is not configured")

    source = "\n".join(lines)
    provider = str(llm.get("provider") or "llama.cpp")
    endpoint = str(llm.get("endpoint") or "http://127.0.0.1:8080")
    server_name = str(llm.get("name") or settings.get("default_llm_server_name") or "default")
    route = _resolve_step_route("correct")
    if ai_routes.is_cloud_route(route):
        append_service_log(
            "webui",
            f"requesting {route.get('type')} typo correction: route={route.get('name')} "
            f"model={route.get('model') or 'default'} chars={len(source)} "
            f"reference_chars={len(reference or '')}",
        )
    else:
        append_service_log(
            "webui",
            "requesting Local LLM typo correction: "
            f"server={server_name} provider={provider} model={model} chars={len(source)} "
            f"reference_chars={len(reference or '')}",
        )
    with _llm_job(job_id or _llm_job_id.get()):
        return _local_chat_response(
            LocalChatRequest(
                provider=provider,
                endpoint=endpoint,
                api_key=str(llm.get("api_key") or "") or None,
                model=model,
                system=TYPO_SYSTEM_PROMPT,
                prompt=_typo_user_prompt(source, reference),
                temperature=0.1,
                context_length=int(llm.get("contextLength", 8192) or 8192),
                disable_thinking=bool(llm.get("disable_thinking")),
                step="correct",
            )
        )


def _typo_line_count(raw: str) -> int:
    return len([line for line in _strip_model_fence(raw).splitlines() if line.strip()])


def _correct_one_typo_chunk(
    job_id: str,
    index: int,
    total: int,
    chunk: list[str],
    run_chunk: Callable[..., str],
    reference: str,
) -> list[str]:
    """Correct one chunk; any failure keeps the original lines and is logged."""
    if _is_job_cancelled(job_id):
        return list(chunk)
    try:
        raw = run_chunk(job_id, chunk, reference)
        lines_out, reason, rejected = _review_typo_lines(chunk, raw)
        if reason == "line-count":
            append_service_log(
                "webui",
                f"transcript typo chunk rejected: job={job_id} chunk={index}/{total} "
                f"reason=line-count source_lines={len(chunk)} corrected_lines={_typo_line_count(raw)}; retrying once",
            )
            if _is_job_cancelled(job_id):
                return list(chunk)
            raw = run_chunk(job_id, chunk, reference)
            lines_out, reason, rejected = _review_typo_lines(chunk, raw)
            if reason == "line-count":
                append_service_log(
                    "webui",
                    f"transcript typo chunk rejected: job={job_id} chunk={index}/{total} "
                    f"reason=line-count source_lines={len(chunk)} corrected_lines={_typo_line_count(raw)}; "
                    "kept original chunk",
                )
        if reason == "line-length":
            shown = ",".join(str(i + 1) for i in rejected[:20])
            append_service_log(
                "webui",
                f"transcript typo lines rejected: job={job_id} chunk={index}/{total} "
                f"reason=line-length lines={len(chunk)} rejected={len(rejected)} at={shown}",
            )
        return lines_out
    except Exception as error:
        append_service_log(
            "webui",
            f"transcript typo correction failed, kept original chunk: job={job_id} chunk={index}/{total} "
            f"lines={len(chunk)} error={error}",
        )
        return list(chunk)


def _typo_concurrency() -> int:
    """Parallel chunks only when a cloud route handles the correct step; local stays sequential."""
    try:
        route = _resolve_step_route("correct")
    except Exception:
        return 1
    if not ai_routes.is_cloud_route(route):
        return 1
    return int(route.get("typo_concurrency") or 1)


def _correct_transcript_lines(
    job_id: str,
    lines: list[str],
    correct_chunk: Optional[Callable[..., str]] = None,
    reference: str = "",
    concurrency: Optional[int] = None,
) -> list[str]:
    spoken = [line.strip() for line in lines if line.strip()]
    if not spoken:
        return []
    chunks = _chunk_transcript_lines(spoken)
    total = len(chunks)
    run_chunk = correct_chunk or _llm_correct_transcript_chunk
    workers = concurrency if concurrency is not None else (1 if correct_chunk else _typo_concurrency())
    workers = max(1, min(int(workers or 1), total))

    def progress(done: int) -> None:
        if job_id in transcription_jobs and not _is_job_cancelled(job_id):
            _update_job(
                job_id,
                status="running",
                progress=93,
                message=f"Correcting transcript typos ({done}/{total})",
            )

    if workers == 1:
        corrected: list[str] = []
        for index, chunk in enumerate(chunks, start=1):
            if not _is_job_cancelled(job_id):
                progress(index)
            corrected.extend(_correct_one_typo_chunk(job_id, index, total, chunk, run_chunk, reference))
        return corrected

    # Workers only call the model; job/record updates stay on this thread.
    results: list[Optional[list[str]]] = [None] * total
    progress(0)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="typo-correct") as pool:
        futures = {
            pool.submit(_correct_one_typo_chunk, job_id, index, total, chunk, run_chunk, reference): index - 1
            for index, chunk in enumerate(chunks, start=1)
        }
        done = 0
        for future in as_completed(futures):
            position = futures[future]
            try:
                results[position] = future.result()
            except Exception:
                results[position] = list(chunks[position])
            done += 1
            progress(done)
    corrected = []
    for position, chunk in enumerate(chunks):
        corrected.extend(results[position] if results[position] is not None else chunk)
    return corrected


def _correct_asr_result(
    job_id: str,
    result: Dict[str, Any],
    correct_chunk: Optional[Callable[..., str]] = None,
    reference: Optional[str] = None,
) -> Dict[str, Any]:
    """Replace ASR text with a typo-corrected copy. Show notes stay untouched."""
    segments = result.get("segments") if isinstance(result.get("segments"), list) else []
    source_lines = [
        str(segment.get("text") or "").strip()
        for segment in segments
        if isinstance(segment, dict) and str(segment.get("text") or "").strip()
    ]
    if not source_lines:
        source_lines = [line.strip() for line in str(result.get("text") or "").splitlines() if line.strip()]
    if not source_lines:
        return result

    if reference is None:
        job = transcription_jobs.get(job_id) or {}
        reference = _typo_reference_context(job.get("source_metadata"))
    corrected_lines = _correct_transcript_lines(
        job_id, source_lines, correct_chunk=correct_chunk, reference=reference
    )
    updated_segments = []
    cursor = 0
    for segment in segments:
        if not isinstance(segment, dict):
            updated_segments.append(segment)
            continue
        text = str(segment.get("text") or "").strip()
        if not text or cursor >= len(corrected_lines):
            updated_segments.append(segment)
            continue
        updated = dict(segment)
        updated["text"] = corrected_lines[cursor]
        updated["text_length"] = len(corrected_lines[cursor])
        updated_segments.append(updated)
        cursor += 1

    updated = dict(result)
    if updated_segments:
        updated["segments"] = updated_segments
    updated["text"] = "\n".join(corrected_lines)
    return updated


def _note_transcript(text: str) -> str:
    """Keep each ASR line in Obsidian. A plain newline renders as a space."""
    lines = []
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            lines.append("")
            continue
        lines.append(f"{stripped}    ")
    return "\n".join(lines).strip()


def _article_system_prompt() -> str:
    return "不需要說明、列出細節，只需要整理逐字稿，包括釘正錯字、潤飾語句，串接逐字稿成一篇文章。"


def _article_user_prompt(record: Dict[str, Any], transcript_text: str) -> str:
    source = record.get("source") if isinstance(record.get("source"), dict) else {}
    title = record.get("title") or source.get("name") or "Untitled transcript"
    return (
        f"Title: {title}\n\n"
        "請整理以下逐字稿，修正明顯錯字並潤飾成一篇連貫文章。只輸出文章內容。\n\n"
        "逐字稿：\n"
        f"{transcript_text}"
    )


def _article_request_payload(record: Dict[str, Any], transcript_text: str) -> tuple[str, str, int]:
    system_prompt = _article_system_prompt()
    user_prompt = _article_user_prompt(record, transcript_text)
    return system_prompt, user_prompt, len(system_prompt) + len(user_prompt)


def _generate_transcription_article(
    record: Dict[str, Any],
    existing: Optional[Dict[str, Any]] = None,
    transcript_text: Optional[str] = None,
) -> Dict[str, Any]:
    transcript_text = (transcript_text or _record_transcript_text(record)).strip()
    if not transcript_text:
        raise ValueError("Transcript text is empty")

    settings = _read_app_settings()
    llm = settings.get("llm", {}) if isinstance(settings.get("llm"), dict) else {}
    model = str(llm.get("model") or llm.get("selected_model") or "").strip()
    if not model:
        models = llm.get("models")
        if isinstance(models, list):
            model = next((str(candidate).strip() for candidate in models if str(candidate).strip()), "")
    if not model:
        raise ValueError("Local LLM model is not configured")

    system_prompt, user_prompt, request_chars = _article_request_payload(record, transcript_text)
    provider = str(llm.get("provider") or "llama.cpp")
    endpoint = str(llm.get("endpoint") or "http://127.0.0.1:8080")
    api_key = str(llm.get("api_key") or "")
    server_name = str(llm.get("name") or settings.get("default_llm_server_name") or "default")
    append_service_log(
        "webui",
        "requesting Local LLM article: "
        f"server={server_name} provider={provider} "
        f"endpoint={_llm_base_endpoint(endpoint)} model={model} chars={request_chars}",
    )
    with _llm_job(str(record.get("job_id") or _llm_job_id.get())):
        article_text = _local_chat_response(
            LocalChatRequest(
                provider=provider,
                endpoint=endpoint,
                api_key=api_key or None,
                model=model,
                system=system_prompt,
                prompt=user_prompt,
                temperature=float(llm.get("temperature", 0.4) or 0.4),
                context_length=int(llm.get("contextLength", 8192) or 8192),
                disable_thinking=bool(llm.get("disable_thinking")),
                step="polish",
            )
        ).strip()
    if not article_text:
        raise RuntimeError("LLM returned an empty article")

    existing = existing if isinstance(existing, dict) else {}
    now = datetime.now(timezone.utc).isoformat()
    return {
        "text": article_text,
        "model": model,
        "provider": provider,
        "server": server_name,
        "request_chars": request_chars,
        "created_at": existing.get("created_at") or now,
        "updated_at": now,
    }


def _generate_transcription_tags(content: str, title: str, job_id: str = "") -> str:
    source = str(content or "").strip()
    if not source:
        raise ValueError("Tag source text is empty")

    settings = _read_app_settings()
    llm = settings.get("llm", {}) if isinstance(settings.get("llm"), dict) else {}
    model = str(llm.get("model") or llm.get("selected_model") or "").strip()
    if not model:
        models = llm.get("models")
        if isinstance(models, list):
            model = next((str(candidate).strip() for candidate in models if str(candidate).strip()), "")
    if not model:
        raise ValueError("Local LLM model is not configured")

    user_prompt = build_ai_tags_prompt(source, title)
    provider = str(llm.get("provider") or "llama.cpp")
    endpoint = str(llm.get("endpoint") or "http://127.0.0.1:8080")
    api_key = str(llm.get("api_key") or "")
    server_name = str(llm.get("name") or settings.get("default_llm_server_name") or "default")
    append_service_log(
        "webui",
        "requesting Local LLM tags: "
        f"server={server_name} provider={provider} "
        f"endpoint={_llm_base_endpoint(endpoint)} model={model} chars={len(user_prompt)}",
    )
    with _llm_job(job_id or _llm_job_id.get()):
        raw = _local_chat_response(
            LocalChatRequest(
                provider=provider,
                endpoint=endpoint,
                api_key=api_key or None,
                model=model,
                system=AI_TAGS_SYSTEM_PROMPT,
                prompt=user_prompt,
                temperature=float(llm.get("temperature", 0.4) or 0.4),
                context_length=int(llm.get("contextLength", 8192) or 8192),
                disable_thinking=bool(llm.get("disable_thinking")),
                step="tags",
            )
        )
    tags = normalize_ai_tags(raw)
    if not tags:
        raise RuntimeError("LLM returned no hashtags")
    return tags


def _update_transcription_record(job_id: str, title: str, record_type: Optional[str] = None) -> Optional[Dict[str, Any]]:
    clean_title = title.strip()
    if not clean_title:
        raise HTTPException(status_code=400, detail="Title cannot be empty")

    record = _read_transcription_record(job_id, record_type)
    if not record:
        return None

    record["title"] = clean_title
    record["updated_at"] = datetime.now(timezone.utc).isoformat()
    _save_transcription_record(job_id, record, record_type)

    if job_id in transcription_jobs:
        transcription_jobs[job_id]["title"] = clean_title
        transcription_jobs[job_id]["updated_at"] = record["updated_at"]
    return record


def _delete_transcription_record(job_id: str, record_type: Optional[str] = None) -> bool:
    if not _is_valid_record_id(job_id):
        return False

    job_dir = _job_dir(job_id, record_type)
    if not os.path.isdir(job_dir):
        return False

    shutil.rmtree(job_dir)
    transcription_jobs.pop(job_id, None)
    return True


def _record_summary(record: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "job_id": record.get("job_id"),
        "record_type": record.get("record_type"),
        "title": record.get("title"),
        "status": record.get("status"),
        "source": record.get("source"),
        "result": record.get("result"),
        "whisper_server_debug": record.get("whisper_server_debug"),
        "error": record.get("error"),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
    }


def _episode_preface(job: Dict[str, Any]) -> str:
    preface = str(job.get("episode_preface") or "").strip()
    if preface:
        return preface
    metadata = job.get("source_metadata") if isinstance(job.get("source_metadata"), dict) else {}
    if metadata.get("download_method") == "apple-podcast":
        return str(metadata.get("description") or "").strip()
    return ""


def _voice_clip_source_text(job: Dict[str, Any], transcript: str) -> str:
    """Original clip text. Apple episodes keep show notes above the transcript."""
    preface = _episode_preface(job)
    if preface:
        return apple_podcast.original_content(preface, transcript)
    return (transcript or "").strip()


def _begin_apple_episode_download(job_id: str, url: str, temp_path: str) -> tuple[str, str]:
    """Resolve an Apple episode and return the enclosure URL to download.

    The Apple page stays the note source. YouTube links on that page are not opened.
    """
    episode = apple_podcast.resolve_episode(url)
    audio_ext = os.path.splitext(urllib.parse.urlparse(episode.audio_url).path)[1]
    if audio_ext and os.path.splitext(temp_path)[1].lower() != audio_ext.lower():
        temp_path = os.path.splitext(temp_path)[0] + audio_ext
        _update_job_source(job_id, temp_path)
    _update_job(
        job_id,
        title=episode.title,
        source_name=episode.title,
        episode_preface=episode.description,
        source_metadata={
            "download_method": "apple-podcast",
            "title": episode.title,
            "description": episode.description,
            "webpage_url": url,
            "url": url,
            "resolved_url": episode.audio_url,
        },
        message="Episode notes loaded",
    )
    return episode.audio_url, temp_path


def _run_url_transcription_job(
    job_id: str,
    url: str,
    temp_path: str,
    options: Dict[str, Any],
) -> None:
    try:
        if _is_job_cancelled(job_id):
            return
        download_url = url
        if apple_podcast.is_apple_podcast_url(url):
            _update_job(job_id, status="downloading", progress=3, message="Reading episode notes")
            download_url, temp_path = _begin_apple_episode_download(job_id, url, temp_path)
        else:
            _update_job(job_id, status="downloading", progress=3, message="Reading media title")
            preview_metadata = _preview_url_metadata(url)
            preview_title = _metadata_title(preview_metadata)
            if preview_metadata:
                _update_job_details(
                    job_id,
                    total_bytes=_metadata_file_size(preview_metadata),
                    duration=_metadata_duration(preview_metadata),
                )
            if preview_title:
                _update_job(
                    job_id,
                    title=preview_title,
                    source_name=preview_title,
                    source_metadata=preview_metadata,
                    message="Media title loaded",
                )
            elif preview_metadata:
                _update_job(job_id, source_metadata=preview_metadata)
        if _is_job_cancelled(job_id):
            return
        _update_job(job_id, status="downloading", progress=5, message="Downloading source URL")

        def on_download_progress(downloaded_bytes: int, total_bytes: Optional[int]) -> None:
            if _is_job_cancelled(job_id):
                return
            percent = 5
            if total_bytes and total_bytes > 0:
                percent = max(5, min(35, 5 + round((downloaded_bytes / total_bytes) * 30)))
            _update_job_details(
                job_id,
                downloaded_bytes=downloaded_bytes,
                total_bytes=total_bytes,
            )
            _update_job(
                job_id,
                status="downloading",
                progress=percent,
                message=f"Downloading {format_bytes(downloaded_bytes)}",
            )

        metadata = _download_url(download_url, temp_path, progress_callback=on_download_progress)
        downloaded_path = metadata.get("downloaded_path") if isinstance(metadata.get("downloaded_path"), str) else temp_path
        metadata_title = _metadata_title(metadata)
        keep_episode_title = bool(_episode_preface(transcription_jobs[job_id]))
        if metadata and keep_episode_title:
            metadata = dict(metadata)
            existing = transcription_jobs[job_id].get("source_metadata") or {}
            metadata["download_method"] = "apple-podcast"
            metadata["description"] = existing.get("description") or metadata.get("description")
            metadata["webpage_url"] = existing.get("webpage_url") or url
            metadata["title"] = transcription_jobs[job_id].get("title") or metadata.get("title")
            metadata["url"] = url
        if metadata:
            _update_job_details(
                job_id,
                total_bytes=_metadata_file_size(metadata),
                duration=_metadata_duration(metadata),
            )
        if metadata_title and not keep_episode_title:
            _update_job(
                job_id,
                title=metadata_title,
                source_name=metadata_title,
                source_metadata=metadata,
            )
        elif metadata:
            _update_job(job_id, source_metadata=metadata)
        media_type = _guess_media_type(downloaded_path, metadata)
        if media_type:
            _update_job(job_id, source_type=media_type)
        _update_job_source(job_id, downloaded_path)
        _run_transcription_job(job_id, downloaded_path, options, complete_on_success=False)
        job = transcription_jobs.get(job_id)
        if not job or not job.get("result"):
            return

        record = _record_data(job_id, transcription_jobs[job_id])
        transcript_text = _voice_clip_source_text(
            transcription_jobs[job_id],
            _record_transcript_text(record),
        )
        _, _, article_request_chars = _article_request_payload(record, transcript_text)
        _update_job_details(job_id, article_request_chars=article_request_chars)
        _update_job(
            job_id,
            status="running",
            progress=96,
            message=f"Requesting {_step_route_label('polish')} article ({article_request_chars} chars)",
        )
        article_text = ""
        try:
            article = _generate_transcription_article(record, transcript_text=transcript_text)
            transcription_jobs[job_id]["article"] = article
            article_text = str(article.get("text") or "").strip()
            _update_job(
                job_id,
                status="running",
                progress=98,
                message="Generating AI tags",
            )
        except Exception as article_error:
            append_service_log("webui", f"AI article generation failed: {article_error}")
            _update_job(
                job_id,
                status="running",
                progress=98,
                message="Transcript ready; article generation failed, generating AI tags",
                error=None,
                article_error=str(article_error),
            )

        if _is_job_cancelled(job_id):
            return
        tag_source = article_text or transcript_text
        tag_title = str(transcription_jobs[job_id].get("title") or record.get("title") or "")
        try:
            tags = _generate_transcription_tags(tag_source, tag_title, job_id)
            if tags:
                transcription_jobs[job_id]["ai_tags"] = tags
            _update_job(
                job_id,
                status="completed",
                progress=100,
                message="Transcript, article, and tags ready" if article_text else "Transcript and tags ready",
            )
        except Exception as tags_error:
            append_service_log("webui", f"AI tag generation failed: {tags_error}")
            _update_job(
                job_id,
                status="completed",
                progress=100,
                message="Transcript ready; tag generation failed",
                error=None,
                ai_tags_error=str(tags_error),
            )
    except Exception as e:
        if _is_job_cancelled(job_id):
            _update_job(job_id, status="cancelled", progress=100, message="Stopped by user")
        else:
            _update_job(job_id, status="failed", progress=100, message="Failed", error=str(e))


def _run_transcription_job(
    job_id: str,
    source_path: str,
    options: Dict[str, Any],
    complete_on_success: bool = True,
) -> None:
    try:
        if _is_job_cancelled(job_id):
            return
        duration = _probe_media_duration(source_path)
        if duration is not None:
            _update_job_details(job_id, duration=duration)
        _update_job(job_id, status="running", progress=10, message="Starting transcription worker")

        def on_progress(progress: int, message: str) -> None:
            if _is_job_cancelled(job_id):
                return
            _update_job(job_id, status="running", progress=progress, message=message)

        def on_process(process: Any) -> None:
            _update_job(job_id, process=process)

        def on_segment(segment: Dict[str, Any]) -> None:
            job = transcription_jobs[job_id]
            job["partial_segments"].append(segment)
            segment_count = len(job["partial_segments"])
            end_value = segment.get("end")
            last_segment_end = float(end_value) if isinstance(end_value, (int, float)) else None
            details = dict(job.get("details") or {})
            details.update(
                {
                    "segment_count": segment_count,
                    **({"last_segment_end": last_segment_end} if last_segment_end is not None else {}),
                }
            )
            duration = details.get("duration")
            audio_progress = None
            if isinstance(duration, (int, float)) and duration > 0 and last_segment_end is not None:
                audio_progress = 45 + round(min(1, max(0, last_segment_end / duration)) * 45)
            _update_job(
                job_id,
                status="running",
                progress=max(job["progress"], min(90, audio_progress if audio_progress is not None else 45 + segment_count * 4)),
                message=f"Transcribing segment {segment_count}",
                details=details,
            )

        result = transcriber.transcribe(
            source_path=source_path,
            progress_callback=on_progress,
            cancel_event=transcription_jobs[job_id]["cancel_event"],
            process_callback=on_process,
            segment_callback=on_segment,
            **options,
        )
        if _is_job_cancelled(job_id):
            return
        result = _correct_asr_result(job_id, result)
        if _is_job_cancelled(job_id):
            return
        _update_job(
            job_id,
            status="completed" if complete_on_success else "running",
            progress=100 if complete_on_success else 95,
            message="Transcript ready" if complete_on_success else "Transcript ready; preparing article",
            details={
                **(transcription_jobs[job_id].get("details") or {}),
                "segment_count": len(result.get("segments") or []),
                **({"duration": result.get("duration")} if isinstance(result.get("duration"), (int, float)) else {}),
            },
            result={"success": True, **result},
        )

    except Exception as e:
        if "cancelled" in str(e).lower() or _is_job_cancelled(job_id):
            _update_job(job_id, status="cancelled", progress=100, message="Stopped by user")
        else:
            _update_job(job_id, status="failed", progress=100, message="Failed", error=str(e))

    finally:
        if job_id in transcription_jobs:
            _update_job(job_id, process=None)
        if os.path.exists(source_path) and not _is_job_stored_source(job_id, source_path):
            os.unlink(source_path)


def _is_job_stored_source(job_id: str, source_path: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(source_path), _job_dir(job_id)]) == _job_dir(job_id)
    except ValueError:
        return False


def _record_source_media_type(source: Dict[str, Any], source_path: str) -> str:
    source_type = source.get("type")
    if isinstance(source_type, str) and "/" in source_type:
        return source_type
    return _guess_media_type(source_path, source.get("metadata")) or "application/octet-stream"


def _media_file_response(source_path: str, media_type: str, range_header: Optional[str]) -> StreamingResponse:
    file_size = os.path.getsize(source_path)
    start = 0
    end = file_size - 1
    status_code = 200

    if range_header:
        range_match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if not range_match:
            raise HTTPException(
                status_code=416,
                detail="Invalid range",
                headers={"Content-Range": f"bytes */{file_size}"},
            )

        start_text, end_text = range_match.groups()
        if start_text:
            start = int(start_text)
            end = int(end_text) if end_text else file_size - 1
        elif end_text:
            suffix_length = int(end_text)
            start = max(0, file_size - suffix_length)
            end = file_size - 1
        else:
            raise HTTPException(
                status_code=416,
                detail="Invalid range",
                headers={"Content-Range": f"bytes */{file_size}"},
            )

        if start >= file_size or end < start:
            raise HTTPException(
                status_code=416,
                detail="Range not satisfiable",
                headers={"Content-Range": f"bytes */{file_size}"},
            )
        end = min(end, file_size - 1)
        status_code = 206

    content_length = end - start + 1
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Content-Disposition": "inline",
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    return StreamingResponse(
        _read_file_range(source_path, start, end),
        status_code=status_code,
        media_type=media_type,
        headers=headers,
    )


def _read_file_range(source_path: str, start: int, end: int):
    chunk_size = 1024 * 1024
    with open(source_path, "rb") as source_file:
        source_file.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            chunk = source_file.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def _guess_media_type(source_path: str, metadata: Optional[Dict[str, Any]] = None) -> Optional[str]:
    content_type = (metadata or {}).get("content_type")
    if isinstance(content_type, str) and content_type:
        return content_type.split(";")[0].strip()

    guessed, _ = mimetypes.guess_type(source_path)
    if guessed:
        return guessed

    metadata_ext = (metadata or {}).get("ext")
    if isinstance(metadata_ext, str) and metadata_ext:
        ext = f".{metadata_ext.lstrip('.').lower()}"
    else:
        ext = os.path.splitext(source_path)[1].lower()
    if ext in {".mp4", ".mov", ".m4v", ".webm", ".mkv"}:
        return "video/mp4" if ext in {".mp4", ".m4v"} else "video/webm"
    if ext in {".mp3", ".m4a", ".wav", ".aac", ".ogg", ".opus", ".flac"}:
        return "audio/mpeg" if ext == ".mp3" else "audio/wav" if ext == ".wav" else "audio/mp4"
    sniffed = _sniff_media_type(source_path)
    if sniffed:
        return sniffed
    return None


def _sniff_media_type(source_path: str) -> Optional[str]:
    try:
        with open(source_path, "rb") as source_file:
            header = source_file.read(16)
    except OSError:
        return None

    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    if header.startswith(b"ID3"):
        return "audio/mpeg"
    if header.startswith(b"OggS"):
        return "audio/ogg"
    if header.startswith(b"RIFF") and header[8:12] == b"WAVE":
        return "audio/wav"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        brand = header[8:12].lower()
        return "audio/mp4" if brand in {b"m4a ", b"m4b ", b"mp42"} else "video/mp4"
    return None


def _is_job_cancelled(job_id: str) -> bool:
    job = transcription_jobs.get(job_id)
    return bool(job and job["cancel_event"].is_set())


# Root endpoint
@app.get("/")
async def root():
    return RedirectResponse(url="/app/")


@app.get("/favicon.svg")
async def favicon():
    return FileResponse(os.path.join(STATIC_DIR, "favicon.svg"), media_type="image/svg+xml")


# Fallback for any other routes - serve index.html
@app.get("/{full_path:path}")
async def serve_app(full_path: str):
    """Serve the web application for any unknown routes"""
    index_path = os.path.join(STATIC_DIR, "index.html")

    if os.path.exists(index_path):
        return FileResponse(index_path)

    return {"error": "Application not found."}


def _ensure_yt_dlp_updated() -> None:
    """Check and update yt-dlp to the latest version if needed."""
    try:
        import yt_dlp
        current_version = getattr(yt_dlp, "__version__", "")
        if not current_version:
            try:
                result = subprocess.run(
                    [sys.executable, "-m", "yt_dlp", "--version"],
                    capture_output=True,
                    text=True,
                    timeout=5
                )
                current_version = result.stdout.strip() if result.returncode == 0 else ""
            except Exception:
                current_version = ""

        append_service_log("webui", f"yt-dlp current version: {current_version or 'unknown'}")

        latest_version = _get_latest_yt_dlp_version()

        if latest_version and current_version:
            if _is_version_older(current_version, latest_version):
                append_service_log("webui", f"yt-dlp is outdated. Current: {current_version}, Latest: {latest_version}")

                # Backup current version before update
                backup_version = current_version

                # Try pip update without --quiet to see output if failed
                try:
                    result = subprocess.run(
                        [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp", "yt-dlp-ejs"],
                        capture_output=True,
                        text=True,
                        timeout=180
                    )

                    if result.returncode == 0:
                        # Reload module to get new version
                        import importlib
                        import yt_dlp as ytdlp_module
                        importlib.reload(ytdlp_module)
                        new_version = getattr(ytdlp_module, "__version__", "")
                        if not new_version:
                            try:
                                result = subprocess.run(
                                    [sys.executable, "-m", "yt_dlp", "--version"],
                                    capture_output=True,
                                    text=True,
                                    timeout=5
                                )
                                new_version = result.stdout.strip() if result.returncode == 0 else "unknown"
                            except Exception:
                                new_version = "unknown"
                        append_service_log("webui", f"yt-dlp updated from {current_version} to {new_version}")
                    else:
                        # Update failed, log stderr for debugging
                        error_msg = result.stderr.strip() if result.stderr else (result.stdout.strip() if result.stdout else "unknown error")
                        append_service_log("webui", f"Failed to update yt-dlp from {backup_version} to {latest_version}: {error_msg}")
                        append_service_log("webui", "Please update manually: python -m pip install --upgrade yt-dlp")
                except Exception as e:
                    append_service_log("webui", f"Error updating yt-dlp: {e}")
                    append_service_log("webui", "Please update manually: python -m pip install --upgrade yt-dlp")
            else:
                append_service_log("webui", f"yt-dlp is up to date (version {current_version})")

    except ImportError:
        append_service_log("webui", "yt-dlp not installed, will try to use system yt-dlp")
    except Exception as e:
        append_service_log("webui", f"Error in yt-dlp version check: {e}")

    _ensure_yt_dlp_ejs()

    runtime = _find_js_runtime()
    if runtime:
        append_service_log("webui", f"yt-dlp JS runtime: {runtime[0]}={runtime[1]}")
    else:
        append_service_log(
            "webui",
            "yt-dlp JS runtime: not found. YouTube downloads need Deno 2.3+ (brew install deno).",
        )


def _ensure_yt_dlp_ejs() -> None:
    try:
        import yt_dlp_ejs  # noqa: F401
        return
    except ImportError:
        pass
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "yt-dlp-ejs"],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode == 0:
            append_service_log("webui", "installed yt-dlp-ejs")
        else:
            error_msg = result.stderr.strip() or result.stdout.strip() or "unknown error"
            append_service_log("webui", f"Failed to install yt-dlp-ejs: {error_msg}")
    except Exception as error:
        append_service_log("webui", f"Error installing yt-dlp-ejs: {error}")


def _get_latest_yt_dlp_version() -> Optional[str]:
    """Get the latest yt-dlp version from GitHub API."""
    import urllib.request
    import json
    
    try:
        # GitHub API for releases
        url = "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest"
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "AirType", "Accept": "application/vnd.github.v3+json"}
        )
        
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))
            tag_name = data.get("tag_name", "")
            # Remove 'v' prefix if present (e.g., "v2026.08.08" -> "2026.08.08")
            if tag_name.startswith("v"):
                tag_name = tag_name[1:]
            return tag_name if tag_name else None
    except Exception as e:
        append_service_log("webui", f"Could not fetch latest yt-dlp version from GitHub: {e}")
        return None


def _is_version_older(current: str, latest: str) -> bool:
    """Compare two version strings. Returns True if current < latest."""
    try:
        # Parse versions like "2026.08.08" or "2026.03.17"
        def parse_version(v: str) -> tuple:
            parts = v.split(".")
            result = []
            for part in parts:
                # Try to convert to int, keep as string if fails
                try:
                    result.append(int(part))
                except ValueError:
                    result.append(part)
            return tuple(result)
        
        current_parts = parse_version(current)
        latest_parts = parse_version(latest)
        
        # Compare each part
        for c, l in zip(current_parts, latest_parts):
            if isinstance(c, int) and isinstance(l, int):
                if c < l:
                    return True
                elif c > l:
                    return False
            else:
                # String comparison for non-numeric parts
                if str(c) < str(l):
                    return True
                elif str(c) > str(l):
                    return False
        
        # If all compared parts are equal, check length
        return len(current_parts) < len(latest_parts)
    except Exception:
        # Fallback: use string comparison if parsing fails
        return current < latest


if __name__ == "__main__":
    import uvicorn
    
    # Check and update yt-dlp before starting
    _ensure_yt_dlp_updated()
    
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)
