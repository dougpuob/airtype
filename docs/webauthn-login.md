# Passwordless Web UI sign-in (passkeys / security keys)

Passkeys (Touch ID, iPhone) and FIDO2 security keys (YubiKey) both use WebAuthn,
so AirType supports both with one flow. **Off by default.**

## Where things live

`~/.airtype/data/webauthn/` (the Web UI data dir + `/webauthn`, override with
`AIRTYPE_WEBAUTHN_DIR`). Not in `config.json`, because the Settings page and the
Mac app rewrite `webui.auth` with a fixed set of keys.

| File | Contents |
| --- | --- |
| `settings.json` | `enabled`, `origins` (allowed browser origins), `password_login`, `rp_name` |
| `credentials.json` | user id + each key's id, public key, sign count, transports, label, dates. No passwords or secrets. |
| `setup-code.json` | SHA-256 of a pending one-time setup code (deleted when used/expired) |

WebAuthn needs HTTPS (or `http://localhost`). The RP ID is the host name of the
origin the browser used, and a key only works on the host it was registered on.

## Commands (run in `source/webui` with the server's venv)

```
../../.venv/bin/python -m app.webauthn_auth status
../../.venv/bin/python -m app.webauthn_auth enable --origin https://airtype.dougpuob.uk
../../.venv/bin/python -m app.webauthn_auth enable --origin https://airtype.dougpuob.uk --no-password-login
../../.venv/bin/python -m app.webauthn_auth setup-code          # one-time, 15 min
../../.venv/bin/python -m app.webauthn_auth list
../../.venv/bin/python -m app.webauthn_auth disable             # keys are kept
```

The server re-reads `settings.json` on every request; no restart needed.

## Rules

* The first key needs a setup code printed on msm4max (or an existing signed-in
  session). A setup code also works later as a recovery path if all keys are lost.
* More keys: Settings → General → Access → "Passkeys & security keys".
* The last key cannot be removed. Removing a key signs out browsers that used it.
* Sessions: same `airtype_session` cookie (HttpOnly, SameSite=Lax, Secure on
  HTTPS), signed with `auth-session.key`, bound to the key that signed in.

## API clients (unchanged)

Turning passkeys on does not change how non-browser clients authenticate:

* HTTP Basic with `webui.auth.username` / `password` (Mac app, scripts) keeps
  working as long as a password is set. `password_login=false` only refuses the
  browser password form (`POST /api/auth/login`).
* `X-AirType-Token` from `~/.airtype/api-token` on direct loopback.
* Open paths: `/`, `/app/*`, `/favicon.svg`, `/api/health`, `/api/auth/status`,
  `/api/auth/login`, `/api/obsidian-exports/*` (token-gated), and the four
  `/api/auth/webauthn/{login,register}/{options,verify}` ceremony routes
  (registration checks for a session or setup code itself).
