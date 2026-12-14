"""Passwordless Web UI sign-in (WebAuthn passkeys / security keys).

Uses a small software authenticator, so registration and sign-in go through the
real py_webauthn verification instead of a mock.
"""

import base64
import hashlib
import json
import os
import secrets
import tempfile
import time
import unittest
from unittest import mock

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app import main, webauthn_auth

ORIGIN = "https://airtype.test"
RP_ID = "airtype.test"


def b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class SoftAuthenticator:
    """Minimal ES256 authenticator with 'none' attestation."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(16)
        self.sign_count = 0

    def _cose_key(self) -> bytes:
        numbers = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")})

    def create(self, options: dict, origin: str = ORIGIN) -> dict:
        rp_id = options["rp"]["id"]
        client_data = json.dumps(
            {"type": "webauthn.create", "challenge": options["challenge"], "origin": origin, "crossOrigin": False}
        ).encode()
        auth_data = (
            hashlib.sha256(rp_id.encode()).digest()
            + bytes([0x01 | 0x04 | 0x40])
            + self.sign_count.to_bytes(4, "big")
            + bytes(16)
            + len(self.credential_id).to_bytes(2, "big")
            + self.credential_id
            + self._cose_key()
        )
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return {
            "id": b64(self.credential_id),
            "rawId": b64(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64(client_data),
                "attestationObject": b64(attestation),
                "transports": ["usb", "nfc"],
            },
            "clientExtensionResults": {},
        }

    def get(self, options: dict, origin: str = ORIGIN) -> dict:
        self.sign_count += 1
        client_data = json.dumps(
            {"type": "webauthn.get", "challenge": options["challenge"], "origin": origin, "crossOrigin": False}
        ).encode()
        auth_data = hashlib.sha256(options["rpId"].encode()).digest() + bytes([0x01 | 0x04]) + self.sign_count.to_bytes(4, "big")
        signature = self.key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        return {
            "id": b64(self.credential_id),
            "rawId": b64(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64(client_data),
                "authenticatorData": b64(auth_data),
                "signature": b64(signature),
                "userHandle": None,
            },
            "clientExtensionResults": {},
        }


class WebAuthnModuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        webauthn_auth.configure(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_off_by_default(self) -> None:
        self.assertFalse(webauthn_auth.enabled())
        self.assertTrue(webauthn_auth.password_login_allowed())

    def test_enabled_needs_an_origin(self) -> None:
        webauthn_auth.write_settings({"enabled": True, "origins": []})
        self.assertFalse(webauthn_auth.enabled())
        webauthn_auth.write_settings({"enabled": True, "origins": ["https://AirType.Test/app/"]})
        self.assertTrue(webauthn_auth.enabled())
        self.assertEqual(webauthn_auth.read_settings()["origins"], [ORIGIN])

    def test_normalize_origin(self) -> None:
        self.assertEqual(webauthn_auth.normalize_origin("https://a.example:443/x"), "https://a.example")
        self.assertEqual(webauthn_auth.normalize_origin("https://a.example:8443"), "https://a.example:8443")
        self.assertEqual(webauthn_auth.normalize_origin("http://localhost:8013"), "http://localhost:8013")
        self.assertEqual(webauthn_auth.normalize_origin("http://msm4max.tail84298.ts.net:8003"), "")
        self.assertEqual(webauthn_auth.normalize_origin("ftp://a.example"), "")

    def test_setup_code_single_use_and_expiry(self) -> None:
        code, _ = webauthn_auth.create_setup_code()
        self.assertTrue(webauthn_auth._check_setup_code(code.lower(), consume=False))
        self.assertTrue(webauthn_auth._check_setup_code(code, consume=True))
        self.assertFalse(webauthn_auth._check_setup_code(code, consume=False))
        code, _ = webauthn_auth.create_setup_code(ttl_seconds=-1)
        self.assertFalse(webauthn_auth._check_setup_code(code, consume=False))

    def test_setup_code_locks_after_too_many_wrong_tries(self) -> None:
        code, _ = webauthn_auth.create_setup_code()
        for _ in range(webauthn_auth.SETUP_CODE_MAX_ATTEMPTS):
            webauthn_auth._check_setup_code("WRONG-CODE0", consume=False)
        self.assertFalse(webauthn_auth._check_setup_code(code, consume=False))

    def test_files_are_private_and_hold_no_code(self) -> None:
        code, _ = webauthn_auth.create_setup_code()
        path = os.path.join(self.temporary.name, "webauthn", "setup-code.json")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path, encoding="utf-8") as handle:
            self.assertNotIn(code, handle.read())

    def test_cli_enable_status_and_setup_code(self) -> None:
        with mock.patch("builtins.print"):
            self.assertEqual(webauthn_auth.main(["--data-dir", self.temporary.name, "enable", "--origin", ORIGIN, "--no-password-login"]), 0)
            self.assertEqual(webauthn_auth.main(["--data-dir", self.temporary.name, "setup-code"]), 0)
            self.assertEqual(webauthn_auth.main(["--data-dir", self.temporary.name, "enable", "--origin", "http://example.com"]), 2)
        settings = webauthn_auth.read_settings()
        self.assertTrue(settings["enabled"])
        self.assertFalse(settings["password_login"])
        self.assertTrue(webauthn_auth.setup_code_pending())


class WebAuthnRouteTests(unittest.TestCase):
    password_hash = main._hash_auth_password("pw-for-tests")

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        webauthn_auth.configure(self.temporary.name)
        self.auth = {"enabled": False, "username": "dougpuob", "password": "", "session_days": 14}
        patches = [
            mock.patch.object(main, "_webui_auth_settings", lambda: dict(self.auth)),
            mock.patch.object(main, "_auth_session_secret", lambda: b"k" * 32),
            mock.patch.object(main, "_read_app_settings", lambda: {"auth": dict(self.auth)}),
            mock.patch.object(main, "append_service_log", lambda *a, **k: None),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(main.app, base_url=ORIGIN)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def enable_webauthn(self, password_login: bool = True) -> None:
        webauthn_auth.write_settings({"enabled": True, "origins": [ORIGIN], "password_login": password_login})

    def post(self, client: TestClient, path: str, body=None, origin: str = ORIGIN):
        return client.post(path, json=body or {}, headers={"Origin": origin})

    def register_first_key(self, authenticator: SoftAuthenticator, client=None):
        client = client or self.client
        code, _ = webauthn_auth.create_setup_code()
        started = self.post(client, "/api/auth/webauthn/register/options", {"setup_code": code, "label": "YubiKey 1"})
        self.assertEqual(started.status_code, 200, started.text)
        options = started.json()["publicKey"]
        self.assertEqual(options["rp"]["id"], RP_ID)
        self.assertEqual(options["authenticatorSelection"]["residentKey"], "preferred")
        self.assertEqual(options["authenticatorSelection"]["userVerification"], "preferred")
        finished = self.post(
            client,
            "/api/auth/webauthn/register/verify",
            {"state": started.json()["state"], "credential": authenticator.create(options)},
        )
        self.assertEqual(finished.status_code, 200, finished.text)
        return code, finished

    def sign_in(self, authenticator: SoftAuthenticator, client: TestClient):
        started = self.post(client, "/api/auth/webauthn/login/options")
        self.assertEqual(started.status_code, 200, started.text)
        return self.post(
            client,
            "/api/auth/webauthn/login/verify",
            {"state": started.json()["state"], "credential": authenticator.get(started.json()["publicKey"])},
        )

    # -- flag off: same as before
    def test_flag_off_and_auth_off_leaves_everything_open(self) -> None:
        self.assertEqual(self.client.get("/api/settings").status_code, 200)
        status = self.client.get("/api/auth/status").json()
        self.assertFalse(status["enabled"])
        self.assertTrue(status["authenticated"])
        self.assertFalse(status["webauthn"]["enabled"])
        self.assertEqual(self.post(self.client, "/api/auth/webauthn/login/options").status_code, 404)
        self.assertEqual(self.client.get("/api/auth/webauthn/credentials").status_code, 404)

    def test_flag_off_password_auth_unchanged(self) -> None:
        self.auth.update(enabled=True, password=self.password_hash)
        self.assertEqual(self.client.get("/api/settings").status_code, 401)
        self.assertEqual(self.client.get("/api/settings", auth=("dougpuob", "pw-for-tests")).status_code, 200)
        login = self.client.post("/api/auth/login", json={"username": "dougpuob", "password": "pw-for-tests"})
        self.assertEqual(login.status_code, 200)
        self.assertEqual(self.client.get("/api/settings").status_code, 200)
        self.assertTrue(self.client.get("/api/auth/status").json()["password_login"])

    def test_password_login_response_includes_webauthn_status(self) -> None:
        self.auth.update(enabled=True, password=self.password_hash)
        self.enable_webauthn()
        login = self.post(self.client, "/api/auth/login", {"username": "dougpuob", "password": "pw-for-tests"})
        self.assertEqual(login.status_code, 200, login.text)
        body = login.json()
        self.assertTrue(body["authenticated"])
        self.assertEqual(body["method"], "password")
        self.assertEqual(
            body["webauthn"],
            {"enabled": True, "registered": False, "origin_allowed": True},
        )
        self.assertIn("password_login", body)
        self.assertIn(main.AUTH_SESSION_COOKIE, login.cookies)
        status = self.client.get("/api/auth/status", headers={"Origin": ORIGIN}).json()
        self.assertEqual(status["webauthn"], body["webauthn"])
        self.assertTrue(status["authenticated"])

    # -- flag on
    def test_first_key_needs_setup_code(self) -> None:
        self.enable_webauthn()
        self.assertEqual(self.client.get("/api/settings").status_code, 401)
        status = self.client.get("/api/auth/status").json()
        self.assertTrue(status["enabled"])
        self.assertFalse(status["webauthn"]["registered"])
        self.assertTrue(status["webauthn"]["origin_allowed"])
        self.assertEqual(self.post(self.client, "/api/auth/webauthn/register/options", {}).status_code, 401)
        self.assertEqual(
            self.post(self.client, "/api/auth/webauthn/register/options", {"setup_code": "AAAAA-BBBBB"}).status_code, 401
        )

    def test_register_with_setup_code_signs_in_and_code_is_single_use(self) -> None:
        self.enable_webauthn()
        code, finished = self.register_first_key(SoftAuthenticator())
        self.assertTrue(finished.json()["authenticated"])
        self.assertEqual(finished.json()["credential"]["label"], "YubiKey 1")
        self.assertNotIn("public_key", finished.json()["credential"])
        cookie = finished.headers["set-cookie"].lower()
        self.assertIn("httponly", cookie)
        self.assertIn("secure", cookie)
        self.assertIn("samesite=lax", cookie)
        self.assertEqual(self.client.get("/api/settings").status_code, 200)
        self.assertEqual(self.client.get("/api/auth/status").json()["method"], "webauthn")
        fresh = TestClient(main.app, base_url=ORIGIN)
        self.assertEqual(self.post(fresh, "/api/auth/webauthn/register/options", {"setup_code": code}).status_code, 401)

    def test_sign_in_with_registered_key(self) -> None:
        self.enable_webauthn()
        key = SoftAuthenticator()
        self.register_first_key(key)
        browser = TestClient(main.app, base_url=ORIGIN)
        self.assertEqual(browser.get("/api/settings").status_code, 401)
        signed_in = self.sign_in(key, browser)
        self.assertEqual(signed_in.status_code, 200, signed_in.text)
        self.assertEqual(browser.get("/api/settings").status_code, 200)
        stored = webauthn_auth.primary_user()["credentials"][0]
        self.assertEqual(stored["sign_count"], 1)
        self.assertIsNotNone(stored["last_used_at"])

    def test_unknown_key_and_replayed_state_are_refused(self) -> None:
        self.enable_webauthn()
        self.register_first_key(SoftAuthenticator())
        browser = TestClient(main.app, base_url=ORIGIN)
        started = self.post(browser, "/api/auth/webauthn/login/options").json()
        stranger = SoftAuthenticator()
        refused = self.post(
            browser, "/api/auth/webauthn/login/verify", {"state": started["state"], "credential": stranger.get(started["publicKey"])}
        )
        self.assertEqual(refused.status_code, 401)
        again = self.post(
            browser, "/api/auth/webauthn/login/verify", {"state": started["state"], "credential": stranger.get(started["publicKey"])}
        )
        self.assertEqual(again.status_code, 400)
        self.assertEqual(browser.get("/api/settings").status_code, 401)

    def test_origin_not_in_list_is_refused(self) -> None:
        self.enable_webauthn()
        self.register_first_key(SoftAuthenticator())
        other = TestClient(main.app, base_url="https://evil.test")
        self.assertEqual(self.post(other, "/api/auth/webauthn/login/options", origin="https://evil.test").status_code, 400)
        self.assertEqual(other.post("/api/auth/webauthn/login/options").status_code, 400)  # no Origin header

    def test_signature_from_wrong_origin_is_refused(self) -> None:
        self.enable_webauthn()
        key = SoftAuthenticator()
        self.register_first_key(key)
        browser = TestClient(main.app, base_url=ORIGIN)
        started = self.post(browser, "/api/auth/webauthn/login/options").json()
        forged = key.get(started["publicKey"], origin="https://evil.test")
        self.assertEqual(
            self.post(browser, "/api/auth/webauthn/login/verify", {"state": started["state"], "credential": forged}).status_code,
            401,
        )

    def test_second_key_only_from_signed_in_session(self) -> None:
        self.enable_webauthn()
        self.register_first_key(SoftAuthenticator())
        stranger = TestClient(main.app, base_url=ORIGIN)
        self.assertEqual(self.post(stranger, "/api/auth/webauthn/register/options", {}).status_code, 401)
        started = self.post(self.client, "/api/auth/webauthn/register/options", {"label": "Touch ID"})
        self.assertEqual(started.status_code, 200)
        self.assertEqual(len(started.json()["publicKey"]["excludeCredentials"]), 1)
        second = SoftAuthenticator()
        finished = self.post(
            self.client,
            "/api/auth/webauthn/register/verify",
            {"state": started.json()["state"], "credential": second.create(started.json()["publicKey"])},
        )
        self.assertEqual(finished.status_code, 200, finished.text)
        listed = self.client.get("/api/auth/webauthn/credentials").json()["credentials"]
        self.assertEqual([item["label"] for item in listed], ["YubiKey 1", "Touch ID"])
        self.assertTrue(all("public_key" not in item for item in listed))

    def test_credentials_api_requires_session_and_supports_rename_delete(self) -> None:
        self.enable_webauthn()
        first = SoftAuthenticator()
        self.register_first_key(first)
        stranger = TestClient(main.app, base_url=ORIGIN)
        self.assertEqual(stranger.get("/api/auth/webauthn/credentials").status_code, 401)
        credential_id = b64(first.credential_id)
        self.assertEqual(stranger.delete(f"/api/auth/webauthn/credentials/{credential_id}").status_code, 401)
        renamed = self.client.patch(f"/api/auth/webauthn/credentials/{credential_id}", json={"label": "  Yubi   blue "})
        self.assertEqual(renamed.json()["credential"]["label"], "Yubi blue")
        self.assertEqual(self.client.delete(f"/api/auth/webauthn/credentials/{credential_id}").status_code, 409)

    def test_removing_a_key_signs_out_its_sessions(self) -> None:
        self.enable_webauthn()
        first, second = SoftAuthenticator(), SoftAuthenticator()
        self.register_first_key(first)
        started = self.post(self.client, "/api/auth/webauthn/register/options", {}).json()
        self.post(self.client, "/api/auth/webauthn/register/verify", {"state": started["state"], "credential": second.create(started["publicKey"])})
        other_browser = TestClient(main.app, base_url=ORIGIN)
        self.assertEqual(self.sign_in(second, other_browser).status_code, 200)
        self.assertEqual(other_browser.get("/api/settings").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/auth/webauthn/credentials/{b64(second.credential_id)}").status_code, 200)
        self.assertEqual(other_browser.get("/api/settings").status_code, 401)
        self.assertEqual(self.client.get("/api/settings").status_code, 200)

    def test_turning_flag_off_ends_passkey_sessions(self) -> None:
        self.enable_webauthn()
        self.register_first_key(SoftAuthenticator())
        self.auth.update(enabled=True, password=self.password_hash)
        webauthn_auth.write_settings({"enabled": False, "origins": [ORIGIN]})
        self.assertEqual(self.client.get("/api/settings").status_code, 401)

    def test_forged_passkey_cookie_is_refused(self) -> None:
        self.enable_webauthn()
        key = SoftAuthenticator()
        self.register_first_key(key)
        user = webauthn_auth.primary_user()
        payload = main._base64url_encode(
            json.dumps({"username": "x", "expires_at": int(time.time()) + 999, "method": "webauthn", "uid": user["id"], "cid": b64(key.credential_id)}).encode()
        )
        browser = TestClient(main.app, base_url=ORIGIN)
        browser.cookies.set(main.AUTH_SESSION_COOKIE, f"{payload}.AAAA")
        self.assertEqual(browser.get("/api/settings").status_code, 401)

    def test_api_clients_keep_working_with_flag_on(self) -> None:
        self.auth.update(enabled=True, password=self.password_hash)
        self.enable_webauthn(password_login=False)
        api = TestClient(main.app, base_url=ORIGIN)
        # Mac app / scripts: HTTP Basic with webui.auth username + password.
        self.assertEqual(api.get("/api/settings", auth=("dougpuob", "pw-for-tests")).status_code, 200)
        self.assertEqual(api.get("/api/settings", auth=("dougpuob", "nope")).status_code, 401)
        # Open paths stay open.
        self.assertEqual(api.get("/api/health").status_code, 200)
        self.assertEqual(api.get("/api/auth/status").status_code, 200)
        self.assertTrue(main._public_auth_path("/api/obsidian-exports/abc"))  # token-gated, unchanged
        self.assertNotEqual(api.get("/app/").status_code, 401)
        # Browser password form is refused when password_login is off.
        refused = api.post("/api/auth/login", json={"username": "dougpuob", "password": "pw-for-tests"})
        self.assertEqual(refused.status_code, 403)
        self.assertFalse(api.get("/api/auth/status").json()["password_login"])

    def test_password_form_still_works_when_allowed(self) -> None:
        self.auth.update(enabled=True, password=self.password_hash)
        self.enable_webauthn(password_login=True)
        browser = TestClient(main.app, base_url=ORIGIN)
        self.assertEqual(browser.post("/api/auth/login", json={"username": "dougpuob", "password": "pw-for-tests"}).status_code, 200)
        self.assertEqual(browser.get("/api/settings").status_code, 200)
        # A password session may add the first passkey without a setup code.
        self.assertEqual(self.post(browser, "/api/auth/webauthn/register/options", {}).status_code, 200)


if __name__ == "__main__":
    unittest.main()
