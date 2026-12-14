import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import EditOutlinedIcon from "@mui/icons-material/EditOutlined";
import KeyOutlinedIcon from "@mui/icons-material/KeyOutlined";
import {
  Alert,
  Button,
  CircularProgress,
  IconButton,
  List,
  ListItem,
  ListItemIcon,
  ListItemText,
  Stack,
  TextField,
  Tooltip,
  Typography
} from "@mui/material";
import { useState } from "react";
import { useAuthStatusQuery } from "../../api/auth";
import {
  type PasskeyCredential,
  useDeletePasskey,
  usePasskeyRegister,
  usePasskeysQuery,
  useRenamePasskey,
  webauthnSupported
} from "../../api/webauthn";

function when(value: string | null) {
  if (!value) return "never";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function kind(item: PasskeyCredential) {
  if (item.transports.includes("internal") || item.transports.includes("hybrid")) return "Passkey";
  if (item.transports.some((transport) => ["usb", "nfc", "ble"].includes(transport))) return "Security key";
  return "Key";
}

/** Passkeys / security keys for the passwordless Web UI login. Hidden while the feature is off. */
export function PasskeySettings() {
  const status = useAuthStatusQuery();
  const enabled = Boolean(status.data?.webauthn?.enabled);
  const keys = usePasskeysQuery(enabled);
  const register = usePasskeyRegister();
  const rename = useRenamePasskey();
  const remove = useDeletePasskey();
  const [label, setLabel] = useState("");
  const [editing, setEditing] = useState<{ id: string; label: string } | null>(null);

  if (!enabled) return null;
  const error = register.error || rename.error || remove.error || keys.error;

  return (
    <Stack spacing={1.25}>
      <Typography variant="overline" sx={{ color: "text.secondary", fontWeight: 700, letterSpacing: 0.4, lineHeight: 1.2 }}>
        Passkeys & security keys
      </Typography>
      <Typography variant="body2" color="text.secondary">
        Sign in without a password. Add each YubiKey, this Mac's Touch ID, or your phone. Removing a key signs out the
        browsers that used it.
      </Typography>
      {!webauthnSupported() || status.data?.webauthn?.origin_allowed === false ? (
        <Alert severity="info">Open AirType from its HTTPS address to add keys from this browser.</Alert>
      ) : null}
      {error ? <Alert severity="error">{error instanceof Error ? error.message : "Request failed"}</Alert> : null}
      {keys.isLoading ? <CircularProgress size={20} /> : null}
      <List dense disablePadding>
        {(keys.data ?? []).map((item) => (
          <ListItem
            key={item.id}
            disableGutters
            secondaryAction={
              <Stack direction="row" spacing={0.5}>
                <Tooltip title="Rename">
                  <IconButton size="small" onClick={() => setEditing({ id: item.id, label: item.label })}>
                    <EditOutlinedIcon fontSize="small" />
                  </IconButton>
                </Tooltip>
                <Tooltip title={(keys.data?.length ?? 0) <= 1 ? "Add another key before removing the last one" : "Remove"}>
                  <span>
                    <IconButton
                      size="small"
                      disabled={(keys.data?.length ?? 0) <= 1 || remove.isPending}
                      onClick={() => {
                        if (window.confirm(`Remove "${item.label}"?`)) remove.mutate(item.id);
                      }}
                    >
                      <DeleteOutlineIcon fontSize="small" />
                    </IconButton>
                  </span>
                </Tooltip>
              </Stack>
            }
          >
            <ListItemIcon sx={{ minWidth: 36 }}>
              <KeyOutlinedIcon fontSize="small" />
            </ListItemIcon>
            {editing?.id === item.id ? (
              <TextField
                autoFocus
                size="small"
                value={editing.label}
                onChange={(event) => setEditing({ id: item.id, label: event.target.value })}
                onBlur={() => {
                  if (editing.label.trim() && editing.label !== item.label) rename.mutate({ id: item.id, label: editing.label });
                  setEditing(null);
                }}
                onKeyDown={(event) => {
                  if (event.key === "Enter") (event.target as HTMLInputElement).blur();
                  if (event.key === "Escape") setEditing(null);
                }}
              />
            ) : (
              <ListItemText
                primary={`${item.label} · ${kind(item)}`}
                secondary={`${item.rp_id} · added ${when(item.created_at)} · last used ${when(item.last_used_at)}`}
              />
            )}
          </ListItem>
        ))}
      </List>
      <Stack direction={{ xs: "column", sm: "row" }} spacing={1}>
        <TextField
          size="small"
          label="Name for the new key"
          placeholder="YubiKey 2, iPhone"
          value={label}
          onChange={(event) => setLabel(event.target.value)}
        />
        <Button
          variant="outlined"
          startIcon={register.isPending ? <CircularProgress color="inherit" size={16} /> : <KeyOutlinedIcon />}
          disabled={register.isPending || !webauthnSupported()}
          onClick={() =>
            register.mutate(
              { label: label.trim() || `Key ${(keys.data?.length ?? 0) + 1}` },
              { onSuccess: () => setLabel("") }
            )
          }
        >
          {register.isPending ? "Waiting for your key..." : "Add passkey / security key"}
        </Button>
      </Stack>
    </Stack>
  );
}
