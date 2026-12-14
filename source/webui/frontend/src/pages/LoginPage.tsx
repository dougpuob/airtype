import KeyOutlinedIcon from "@mui/icons-material/KeyOutlined";
import { Alert, Box, Button, CircularProgress, Divider, Link, Paper, Stack, TextField, Typography } from "@mui/material";
import { FormEvent, useEffect, useState } from "react";
import type { AuthStatus } from "../api/auth";
import { useLoginMutation } from "../api/auth";
import { usePasskeyRegister, usePasskeySignIn, webauthnSupported } from "../api/webauthn";

export function LoginPage({ status }: { status: AuthStatus }) {
  const login = useLoginMutation();
  const passkey = usePasskeySignIn();
  const register = usePasskeyRegister();
  const [username, setUsername] = useState(status.username || "");
  const [password, setPassword] = useState("");
  const [setupCode, setSetupCode] = useState("");
  const [label, setLabel] = useState("");
  const webauthn = status.webauthn;
  const passkeysOn = Boolean(webauthn?.enabled);
  const passwordOn = status.password_login ?? !passkeysOn;
  const [showSetup, setShowSetup] = useState(passkeysOn && !webauthn?.registered);
  const supported = webauthnSupported();

  useEffect(() => {
    setUsername(status.username || "");
  }, [status.username]);

  useEffect(() => {
    if (passkeysOn && !webauthn?.registered) setShowSetup(true);
  }, [passkeysOn, webauthn?.registered]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await login.mutateAsync({ username: username.trim(), password }).catch(() => undefined);
  }

  async function submitSetup(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await register
      .mutateAsync({ setupCode: setupCode.trim(), label: label.trim() || "First key" })
      .catch(() => undefined);
  }

  const addressProblem = passkeysOn && (!supported || webauthn?.origin_allowed === false);

  return (
    <Box
      sx={{
        alignItems: "center",
        bgcolor: "background.default",
        display: "flex",
        justifyContent: "center",
        minHeight: "100vh",
        p: 2
      }}
    >
      <Paper sx={{ maxWidth: 400, p: 3, width: "100%" }}>
        <Stack spacing={2}>
          <Stack alignItems="center" spacing={1}>
            <Box component="img" src="/app/favicon.svg" alt="" sx={{ height: 52, width: 52 }} />
            <Typography variant="h2">{showSetup ? "Set up passkey sign-in" : "Sign in to AirType"}</Typography>
            <Typography variant="body2" color="text.secondary" textAlign="center">
              This browser will stay signed in for {status.session_days || 14} days.
            </Typography>
          </Stack>

          {addressProblem ? (
            <Alert severity="warning">
              Passkeys only work on AirType's HTTPS address. This address ({window.location.origin}) is not on the
              allowed list.
            </Alert>
          ) : null}

          {passkeysOn && showSetup ? (
            <Stack component="form" spacing={2} onSubmit={(event) => void submitSetup(event)}>
              <Typography variant="body2" color="text.secondary">
                On msm4max, run <code>python -m app.webauthn_auth setup-code</code> in <code>source/webui</code> and
                type the code here. Then touch your security key or use Touch ID / your phone.
              </Typography>
              {register.isError ? (
                <Alert severity="error">{register.error instanceof Error ? register.error.message : "Could not add the key"}</Alert>
              ) : null}
              <TextField
                autoFocus
                label="Setup code"
                placeholder="ABCDE-FGHJK"
                value={setupCode}
                onChange={(event) => setSetupCode(event.target.value)}
                inputProps={{ autoCapitalize: "characters", autoComplete: "one-time-code", spellCheck: false }}
              />
              <TextField
                label="Name for this key"
                placeholder="YubiKey 1, MacBook Touch ID, iPhone"
                value={label}
                onChange={(event) => setLabel(event.target.value)}
              />
              <Button
                disabled={register.isPending || !setupCode.trim() || addressProblem}
                startIcon={register.isPending ? <CircularProgress color="inherit" size={16} /> : <KeyOutlinedIcon />}
                type="submit"
                variant="contained"
              >
                {register.isPending ? "Waiting for your key..." : "Register passkey / security key"}
              </Button>
              {webauthn?.registered ? (
                <Link component="button" type="button" variant="body2" onClick={() => setShowSetup(false)}>
                  Back to sign in
                </Link>
              ) : null}
            </Stack>
          ) : null}

          {passkeysOn && !showSetup ? (
            <Stack spacing={1.5}>
              {passkey.isError ? (
                <Alert severity="error">{passkey.error instanceof Error ? passkey.error.message : "Could not sign in"}</Alert>
              ) : null}
              <Button
                autoFocus
                disabled={passkey.isPending || addressProblem}
                onClick={() => passkey.mutate()}
                size="large"
                startIcon={passkey.isPending ? <CircularProgress color="inherit" size={16} /> : <KeyOutlinedIcon />}
                variant="contained"
              >
                {passkey.isPending ? "Waiting for your key..." : "Sign in with passkey / security key"}
              </Button>
              <Link component="button" type="button" variant="body2" onClick={() => setShowSetup(true)}>
                Have a setup code? Add a key
              </Link>
            </Stack>
          ) : null}

          {passwordOn ? (
            <>
              {passkeysOn ? <Divider>or</Divider> : null}
              <Stack component="form" spacing={2} onSubmit={(event) => void submit(event)}>
                {login.isError ? (
                  <Alert severity="error">
                    {login.error instanceof Error ? login.error.message : "Could not sign in"}
                  </Alert>
                ) : null}
                <TextField
                  autoFocus={!passkeysOn}
                  autoComplete="username"
                  label="Username"
                  value={username}
                  onChange={(event) => setUsername(event.target.value)}
                />
                <TextField
                  autoComplete="current-password"
                  label="Password"
                  type="password"
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                />
                <Button
                  disabled={login.isPending || !username.trim() || !password}
                  startIcon={login.isPending ? <CircularProgress color="inherit" size={16} /> : undefined}
                  type="submit"
                  variant={passkeysOn ? "outlined" : "contained"}
                >
                  {login.isPending ? "Signing in..." : "Sign in with password"}
                </Button>
              </Stack>
            </>
          ) : null}
        </Stack>
      </Paper>
    </Box>
  );
}
