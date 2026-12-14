"""Passwordless Web UI sign-in with WebAuthn (passkeys and FIDO2 security keys).

Passkeys (Touch ID, iPhone) and FIDO2 security keys (YubiKey) use the same
WebAuthn standard, so one flow covers both.

Everything lives in its own folder, ``<webui data dir>/webauthn/`` by default
(override with ``AIRTYPE_WEBAUTHN_DIR``), not in config.json, because the Web UI
Settings page and the Mac app rewrite ``webui.auth`` with a fixed set of keys:

* ``settings.json``   feature flag and allowed origins (off by default)
* ``credentials.json`` users and their public keys (no passwords, no secrets)
* ``setup-code.json`` hash of the one-time setup code, while one is pending

The ``webauthn`` (py_webauthn) package is imported lazily, so the server still
starts when the flag is off and the package is not installed.

CLI (run from source/webui with the server's venv)::

    python -m app.webauthn_auth status
    python -m app.webauthn_auth enable --origin https://airtype.dougpuob.uk
    python -m app.webauthn_auth setup-code
    python -m app.webauthn_auth list
    python -m app.webauthn_auth disable
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

SETTINGS_FILE = "settings.json"
CREDENTIALS_FILE = "credentials.json"
SETUP_CODE_FILE = "setup-code.json"
DEFAULT_SETTINGS: Dict[str, Any] = {
    "enabled": False,
    "rp_name": "AirType",
    "origins": [],
    # When false, the browser password form is refused while WebAuthn is on.
    # HTTP Basic auth for API clients (the Mac app) keeps working either way.
    "password_login": True,
}
SETUP_CODE_TTL_SECONDS = 15 * 60
SETUP_CODE_MAX_ATTEMPTS = 10
CHALLENGE_TTL_SECONDS = 5 * 60
CEREMONY_TIMEOUT_MS = 120_000
MAX_LABEL_LENGTH = 60
_SETUP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

_lock = threading.RLock()
_base_dir: Optional[Path] = None
_challenges: Dict[str, Dict[str, Any]] = {}
_file_cache: Dict[str, Tuple[float, int, Any]] = {}


class WebAuthnError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


# ---------------------------------------------------------------- storage


def configure(data_dir: str | os.PathLike[str]) -> None:
    global _base_dir
    override = os.environ.get("AIRTYPE_WEBAUTHN_DIR", "").strip()
    _base_dir = Path(override).expanduser() if override else Path(data_dir).expanduser() / "webauthn"
    _file_cache.clear()
    _challenges.clear()


def base_dir() -> Path:
    if _base_dir is None:
        configure(Path("~/.airtype/data").expanduser())
    assert _base_dir is not None
    return _base_dir


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _read_json(name: str, default: Any) -> Any:
    path = base_dir() / name
    try:
        stat = path.stat()
    except OSError:
        _file_cache.pop(str(path), None)
        return json.loads(json.dumps(default))
    cached = _file_cache.get(str(path))
    if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
        return json.loads(json.dumps(cached[2]))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return json.loads(json.dumps(default))
    _file_cache[str(path)] = (stat.st_mtime, stat.st_size, data)
    return json.loads(json.dumps(data))


def _write_json(name: str, data: Any) -> None:
    directory = base_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(directory, 0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{name}.", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, directory / name)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    _file_cache.pop(str(directory / name), None)


# ---------------------------------------------------------------- settings


def normalize_origin(value: str) -> str:
    """Return ``scheme://host[:port]`` for an allowed origin, or "" if unusable."""
    parsed = urlparse(str(value or "").strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host or scheme not in {"https", "http"}:
        return ""
    if scheme == "http" and host not in {"localhost", "127.0.0.1"}:
        return ""  # WebAuthn only runs in a secure context.
    port = parsed.port
    default_port = 443 if scheme == "https" else 80
    netloc = host if port in (None, default_port) else f"{host}:{port}"
    return f"{scheme}://{netloc}"


def read_settings() -> Dict[str, Any]:
    raw = _read_json(SETTINGS_FILE, {})
    raw = raw if isinstance(raw, dict) else {}
    settings = {**DEFAULT_SETTINGS, **raw}
    settings["enabled"] = bool(settings.get("enabled"))
    settings["password_login"] = bool(settings.get("password_login", True))
    settings["rp_name"] = str(settings.get("rp_name") or "AirType")[:64]
    origins = settings.get("origins") if isinstance(settings.get("origins"), list) else []
    normalized: List[str] = []
    for origin in origins:
        value = normalize_origin(origin)
        if value and value not in normalized:
            normalized.append(value)
    settings["origins"] = normalized
    return settings


def write_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    with _lock:
        _write_json(SETTINGS_FILE, {**DEFAULT_SETTINGS, **settings})
    return read_settings()


def enabled() -> bool:
    settings = read_settings()
    return settings["enabled"] and bool(settings["origins"])


def password_login_allowed() -> bool:
    return not enabled() or read_settings()["password_login"]


def rp_id_for_origin(origin: str) -> Optional[str]:
    normalized = normalize_origin(origin)
    if not normalized or normalized not in read_settings()["origins"]:
        return None
    return urlparse(normalized).hostname


# ---------------------------------------------------------------- credential store


def _read_store() -> Dict[str, Any]:
    store = _read_json(CREDENTIALS_FILE, {"version": 1, "users": []})
    if not isinstance(store, dict) or not isinstance(store.get("users"), list):
        store = {"version": 1, "users": []}
    return store


def _write_store(store: Dict[str, Any]) -> None:
    _write_json(CREDENTIALS_FILE, store)


def _all_credentials(store: Dict[str, Any]) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    pairs = []
    for user in store["users"]:
        for credential in user.get("credentials") or []:
            pairs.append((user, credential))
    return pairs


def has_credentials() -> bool:
    return bool(_all_credentials(_read_store()))


def credential_exists(user_id: str, credential_id: str) -> bool:
    for user, credential in _all_credentials(_read_store()):
        if user.get("id") == user_id and credential.get("id") == credential_id:
            return True
    return False


def _get_or_create_user(store: Dict[str, Any], user_name: str) -> Dict[str, Any]:
    # Single-user for now: the first user owns everything. Records carry a user
    # id so more users can be added later without migrating the file.
    if store["users"]:
        return store["users"][0]
    user = {
        "id": b64url_encode(secrets.token_bytes(32)),
        "name": user_name or "airtype",
        "display_name": user_name or "AirType",
        "created_at": _now_iso(),
        "credentials": [],
    }
    store["users"].append(user)
    return user


def primary_user() -> Optional[Dict[str, Any]]:
    store = _read_store()
    return store["users"][0] if store["users"] else None


def public_credential(credential: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": credential.get("id"),
        "label": credential.get("label") or "",
        "rp_id": credential.get("rp_id") or "",
        "transports": list(credential.get("transports") or []),
        "device_type": credential.get("device_type") or "",
        "backed_up": bool(credential.get("backed_up")),
        "created_at": credential.get("created_at"),
        "last_used_at": credential.get("last_used_at"),
    }


def list_credentials(user_id: str) -> List[Dict[str, Any]]:
    return [
        public_credential(credential)
        for user, credential in _all_credentials(_read_store())
        if user.get("id") == user_id
    ]


def _clean_label(label: str, fallback: str) -> str:
    text = " ".join(str(label or "").split())[:MAX_LABEL_LENGTH]
    return text or fallback


def rename_credential(user_id: str, credential_id: str, label: str) -> Dict[str, Any]:
    with _lock:
        store = _read_store()
        for user, credential in _all_credentials(store):
            if user.get("id") == user_id and credential.get("id") == credential_id:
                credential["label"] = _clean_label(label, credential.get("label") or "Key")
                _write_store(store)
                return public_credential(credential)
    raise WebAuthnError(404, "Key not found")


def delete_credential(user_id: str, credential_id: str) -> None:
    with _lock:
        store = _read_store()
        for user in store["users"]:
            if user.get("id") != user_id:
                continue
            credentials = user.get("credentials") or []
            remaining = [item for item in credentials if item.get("id") != credential_id]
            if len(remaining) == len(credentials):
                break
            if not remaining:
                raise WebAuthnError(409, "This is the last key. Add another key before removing it.")
            user["credentials"] = remaining
            _write_store(store)
            return
    raise WebAuthnError(404, "Key not found")


# ---------------------------------------------------------------- setup code


def _hash_code(code: str) -> str:
    cleaned = "".join(ch for ch in str(code or "").upper() if ch.isalnum())
    return hashlib.sha256(cleaned.encode("ascii", "ignore")).hexdigest()


def create_setup_code(ttl_seconds: int = SETUP_CODE_TTL_SECONDS) -> Tuple[str, int]:
    raw = "".join(secrets.choice(_SETUP_ALPHABET) for _ in range(10))
    code = f"{raw[:5]}-{raw[5:]}"
    expires_at = int(time.time()) + ttl_seconds
    with _lock:
        _write_json(SETUP_CODE_FILE, {"sha256": _hash_code(code), "expires_at": expires_at, "attempts": 0})
    return code, expires_at


def _check_setup_code(code: str, consume: bool) -> bool:
    if not code:
        return False
    with _lock:
        record = _read_json(SETUP_CODE_FILE, {})
        if not isinstance(record, dict) or not record.get("sha256"):
            return False
        if int(record.get("expires_at") or 0) <= int(time.time()):
            _remove_setup_code()
            return False
        ok = hmac.compare_digest(_hash_code(code), str(record["sha256"]))
        if not ok:
            record["attempts"] = int(record.get("attempts") or 0) + 1
            if record["attempts"] >= SETUP_CODE_MAX_ATTEMPTS:
                _remove_setup_code()
            else:
                _write_json(SETUP_CODE_FILE, record)
            return False
        if consume:
            _remove_setup_code()
        return True


def _remove_setup_code() -> None:
    path = base_dir() / SETUP_CODE_FILE
    with contextlib.suppress(OSError):
        path.unlink()
    _file_cache.pop(str(path), None)


def setup_code_pending() -> bool:
    record = _read_json(SETUP_CODE_FILE, {})
    return isinstance(record, dict) and int(record.get("expires_at") or 0) > int(time.time())


# ---------------------------------------------------------------- ceremonies


def _lib():
    try:
        import webauthn  # type: ignore
        from webauthn.helpers import structs  # type: ignore
    except ImportError as error:  # pragma: no cover - depends on install
        raise WebAuthnError(503, "The 'webauthn' Python package is not installed on the server.") from error
    return webauthn, structs


def _new_state(record: Dict[str, Any]) -> str:
    now = time.time()
    with _lock:
        for key in [key for key, value in _challenges.items() if value["expires_at"] <= now]:
            _challenges.pop(key, None)
        state = secrets.token_urlsafe(24)
        _challenges[state] = {**record, "expires_at": now + CHALLENGE_TTL_SECONDS}
    return state


def _take_state(state: str, kind: str, origin: str) -> Dict[str, Any]:
    with _lock:
        record = _challenges.pop(str(state or ""), None)
    if not record or record["kind"] != kind or record["expires_at"] <= time.time():
        raise WebAuthnError(400, "This sign-in request expired. Try again.")
    if normalize_origin(origin) != record["origin"]:
        raise WebAuthnError(400, "Origin changed during sign-in.")
    return record


def _require_rp(origin: str) -> Tuple[str, str]:
    if not enabled():
        raise WebAuthnError(404, "Passkey sign-in is turned off.")
    rp_id = rp_id_for_origin(origin)
    if not rp_id:
        raise WebAuthnError(
            400,
            "This address is not allowed for passkeys. Open AirType from one of the configured HTTPS addresses.",
        )
    return rp_id, normalize_origin(origin)


def registration_options(
    origin: str,
    *,
    user_name: str,
    authorized: bool,
    setup_code: str = "",
    label: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """Start adding a key. Needs a signed-in session or a valid setup code."""
    rp_id, normalized_origin = _require_rp(origin)
    via_setup = False
    if not authorized:
        if not _check_setup_code(setup_code, consume=False):
            raise WebAuthnError(401, "Setup code is missing, wrong, or expired.")
        via_setup = True
    webauthn, structs = _lib()
    with _lock:
        store = _read_store()
        created = not store["users"]
        user = _get_or_create_user(store, user_name)
        if created:
            _write_store(store)
    exclude = [
        structs.PublicKeyCredentialDescriptor(
            id=b64url_decode(item["id"]),
            transports=_transports(structs, item.get("transports")),
        )
        for item in user.get("credentials") or []
        if item.get("rp_id") == rp_id
    ]
    options = webauthn.generate_registration_options(
        rp_id=rp_id,
        rp_name=read_settings()["rp_name"],
        user_id=b64url_decode(user["id"]),
        user_name=user["name"],
        user_display_name=user.get("display_name") or user["name"],
        timeout=CEREMONY_TIMEOUT_MS,
        authenticator_selection=structs.AuthenticatorSelectionCriteria(
            resident_key=structs.ResidentKeyRequirement.PREFERRED,
            user_verification=structs.UserVerificationRequirement.PREFERRED,
        ),
        exclude_credentials=exclude,
    )
    state = _new_state(
        {
            "kind": "register",
            "challenge": options.challenge,
            "rp_id": rp_id,
            "origin": normalized_origin,
            "user_id": user["id"],
            "via_setup": via_setup,
            "setup_code": setup_code if via_setup else "",
            "label": label,
        }
    )
    return state, json.loads(webauthn.options_to_json(options))


def _transports(structs: Any, values: Any) -> Optional[list]:
    result = []
    for value in values or []:
        try:
            result.append(structs.AuthenticatorTransport(value))
        except ValueError:
            continue
    return result or None


def registration_verify(state: str, credential: Dict[str, Any], origin: str, label: str = "") -> Tuple[Dict[str, Any], Dict[str, Any]]:
    record = _take_state(state, "register", origin)
    _require_rp(origin)
    if record["via_setup"] and not _check_setup_code(record["setup_code"], consume=False):
        raise WebAuthnError(401, "Setup code expired. Make a new one on msm4max.")
    webauthn, _ = _lib()
    try:
        verified = webauthn.verify_registration_response(
            credential=credential,
            expected_challenge=record["challenge"],
            expected_rp_id=record["rp_id"],
            expected_origin=record["origin"],
            require_user_verification=False,
        )
    except Exception as error:  # library raises several exception types
        raise WebAuthnError(400, f"The key could not be registered: {error}") from error
    credential_id = b64url_encode(verified.credential_id)
    transports = []
    response = credential.get("response") if isinstance(credential, dict) else None
    if isinstance(response, dict) and isinstance(response.get("transports"), list):
        transports = [str(item) for item in response["transports"]][:8]
    with _lock:
        store = _read_store()
        user = next((item for item in store["users"] if item.get("id") == record["user_id"]), None)
        if user is None:
            raise WebAuthnError(409, "User record disappeared. Try again.")
        if any(item.get("id") == credential_id for _, item in _all_credentials(store)):
            raise WebAuthnError(409, "This key is already registered.")
        count = len(user.get("credentials") or []) + 1
        new_credential = {
            "id": credential_id,
            "public_key": b64url_encode(verified.credential_public_key),
            "sign_count": int(verified.sign_count),
            "transports": transports,
            "label": _clean_label(label or record.get("label") or "", f"Key {count}"),
            "rp_id": record["rp_id"],
            "aaguid": str(getattr(verified, "aaguid", "") or ""),
            "device_type": str(getattr(getattr(verified, "credential_device_type", ""), "value", "") or ""),
            "backed_up": bool(getattr(verified, "credential_backed_up", False)),
            "created_at": _now_iso(),
            "last_used_at": None,
        }
        user.setdefault("credentials", []).append(new_credential)
        _write_store(store)
    if record["via_setup"]:
        _check_setup_code(record["setup_code"], consume=True)
    return user, public_credential(new_credential)


def authentication_options(origin: str) -> Tuple[str, Dict[str, Any]]:
    rp_id, normalized_origin = _require_rp(origin)
    webauthn, structs = _lib()
    # List every key for this address so both discoverable passkeys and
    # non-discoverable security keys work.
    allow = [
        structs.PublicKeyCredentialDescriptor(
            id=b64url_decode(item["id"]),
            transports=_transports(structs, item.get("transports")),
        )
        for _, item in _all_credentials(_read_store())
        if item.get("rp_id") == rp_id
    ]
    if not allow:
        raise WebAuthnError(409, "No passkey or security key is registered for this address yet.")
    options = webauthn.generate_authentication_options(
        rp_id=rp_id,
        timeout=CEREMONY_TIMEOUT_MS,
        allow_credentials=allow,
        user_verification=structs.UserVerificationRequirement.PREFERRED,
    )
    state = _new_state(
        {"kind": "login", "challenge": options.challenge, "rp_id": rp_id, "origin": normalized_origin}
    )
    return state, json.loads(webauthn.options_to_json(options))


def authentication_verify(state: str, credential: Dict[str, Any], origin: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    record = _take_state(state, "login", origin)
    _require_rp(origin)
    credential_id = str((credential or {}).get("rawId") or (credential or {}).get("id") or "")
    store = _read_store()
    match = next(
        ((user, item) for user, item in _all_credentials(store) if item.get("id") == credential_id),
        None,
    )
    if match is None or match[1].get("rp_id") != record["rp_id"]:
        raise WebAuthnError(401, "This key is not registered with AirType.")
    user, stored = match
    webauthn, _ = _lib()
    try:
        verified = webauthn.verify_authentication_response(
            credential=credential,
            expected_challenge=record["challenge"],
            expected_rp_id=record["rp_id"],
            expected_origin=record["origin"],
            credential_public_key=b64url_decode(stored["public_key"]),
            credential_current_sign_count=int(stored.get("sign_count") or 0),
            require_user_verification=False,
        )
    except Exception as error:
        raise WebAuthnError(401, f"Sign-in failed: {error}") from error
    with _lock:
        store = _read_store()
        for user_item, item in _all_credentials(store):
            if item.get("id") == credential_id:
                item["sign_count"] = int(verified.new_sign_count)
                item["last_used_at"] = _now_iso()
                user, stored = user_item, item
                break
        _write_store(store)
    return user, public_credential(stored)


# ---------------------------------------------------------------- CLI


def _cli_data_dir() -> Path:
    config_path = Path("~/.airtype/config.json").expanduser()
    if config_path.exists():
        from .config_schema import read_webui_data_dir

        return Path(read_webui_data_dir(config_path))
    return Path("~/.airtype/data").expanduser()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.webauthn_auth", description=__doc__.split("\n\n")[0])
    parser.add_argument("--data-dir", help="Web UI data dir (default: from ~/.airtype/config.json)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Show whether passkey sign-in is on and how many keys exist")
    enable = sub.add_parser("enable", help="Turn passkey sign-in on for the given HTTPS origin(s)")
    enable.add_argument("--origin", action="append", required=True, help="e.g. https://airtype.dougpuob.uk (repeatable)")
    group = enable.add_mutually_exclusive_group()
    group.add_argument("--no-password-login", action="store_true", help="Refuse the browser password form (API Basic auth still works)")
    group.add_argument("--password-login", action="store_true", help="Keep the browser password form as a fallback (default)")
    sub.add_parser("disable", help="Turn passkey sign-in off (keys are kept)")
    code = sub.add_parser("setup-code", help="Print a one-time code for adding a key from a browser")
    code.add_argument("--minutes", type=int, default=SETUP_CODE_TTL_SECONDS // 60)
    sub.add_parser("list", help="List registered keys (no secrets)")
    args = parser.parse_args(argv)

    configure(Path(args.data_dir).expanduser() if args.data_dir else _cli_data_dir())
    settings = read_settings()
    if args.command == "status":
        user = primary_user()
        print(f"folder:          {base_dir()}")
        print(f"enabled:         {settings['enabled']}")
        print(f"origins:         {', '.join(settings['origins']) or '(none)'}")
        print(f"password_login:  {settings['password_login']}")
        print(f"keys:            {len(user.get('credentials') or []) if user else 0}")
        print(f"setup code open: {setup_code_pending()}")
        return 0
    if args.command == "enable":
        origins = [normalize_origin(item) for item in args.origin]
        bad = [raw for raw, value in zip(args.origin, origins) if not value]
        if bad:
            print(f"Not a usable origin (needs https://, or http://localhost): {', '.join(bad)}", file=sys.stderr)
            return 2
        password_login = settings["password_login"]
        if args.no_password_login:
            password_login = False
        elif args.password_login:
            password_login = True
        saved = write_settings({**settings, "enabled": True, "origins": origins, "password_login": password_login})
        print(f"Passkey sign-in is ON for: {', '.join(saved['origins'])} (password form allowed: {saved['password_login']})")
        if not has_credentials():
            print("No keys yet. Run: python -m app.webauthn_auth setup-code")
        return 0
    if args.command == "disable":
        write_settings({**settings, "enabled": False})
        print("Passkey sign-in is OFF. Registered keys were kept.")
        return 0
    if args.command == "setup-code":
        minutes = max(1, min(60, int(args.minutes)))
        code_value, expires_at = create_setup_code(minutes * 60)
        expires = datetime.fromtimestamp(expires_at).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        print(f"One-time setup code: {code_value}")
        print(f"Valid until {expires} ({minutes} min), single use.")
        if not settings["enabled"]:
            print("Note: passkey sign-in is still OFF. Run 'enable --origin ...' first.")
        return 0
    if args.command == "list":
        user = primary_user()
        if not user or not user.get("credentials"):
            print("No keys registered.")
            return 0
        for item in user["credentials"]:
            print(
                f"- {item.get('label')!s:<24} rp_id={item.get('rp_id')} "
                f"created={item.get('created_at')} last_used={item.get('last_used_at') or '-'} "
                f"id={str(item.get('id'))[:12]}..."
            )
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
