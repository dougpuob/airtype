import { useEffect, useState } from "react";
import {
  Alert, Box, Button, Chip, Dialog, DialogActions, DialogContent, DialogTitle,
  FormControlLabel, List, ListItemButton, ListItemText, Radio, RadioGroup, Stack, TextField, Typography
} from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { apiRequest } from "../../api/client";
import type { AppSettings } from "../../types/settings";

type ObsidianSettings = NonNullable<AppSettings["obsidian"]>;

type BrowseResult = {
  path: string;
  parent: string | null;
  directories: { name: string; path: string }[];
  exists: boolean;
  is_dir: boolean;
  writable: boolean;
  error: string | null;
  roots: { label: string; path: string }[];
};

function useDirectory(path: string, enabled: boolean) {
  return useQuery({
    queryKey: ["obsidian-browse", path],
    queryFn: () => apiRequest<BrowseResult>("/api/obsidian/browse?path=" + encodeURIComponent(path)),
    enabled,
    retry: false,
    staleTime: 0
  });
}

export function ObsidianSaveSettings({ value, onChange }: {
  value?: ObsidianSettings;
  onChange: (values: ObsidianSettings) => void;
}) {
  const mode = value?.save_mode || "localapp";
  const path = value?.server_vault_path ?? "/mnt/obsidian/airtype";
  const [checkedPath, setCheckedPath] = useState(path);
  const [open, setOpen] = useState(false);
  const [browsePath, setBrowsePath] = useState(path);

  useEffect(() => {
    const timer = window.setTimeout(() => setCheckedPath(path), 300);
    return () => window.clearTimeout(timer);
  }, [path]);

  const status = useDirectory(checkedPath, mode === "server" && Boolean(checkedPath.trim()));
  const browser = useDirectory(browsePath, open);

  function openBrowser() {
    setBrowsePath(status.data?.is_dir ? status.data.path : (status.data?.roots[0]?.path || "/"));
    setOpen(true);
  }

  const current = checkedPath === path && path.trim() ? status.data : undefined;

  return (
    <Stack spacing={1.5} sx={{ mb: 2 }}>
      <RadioGroup
        row
        aria-label="Obsidian save method"
        value={mode}
        onChange={(event) => onChange({ save_mode: event.target.value === "server" ? "server" : "localapp" })}
      >
        <FormControlLabel value="server" control={<Radio size="small" />} label="Server directory (direct save)" />
        <FormControlLabel value="localapp" control={<Radio size="small" />} label="Local App (airtype:// handoff)" />
      </RadioGroup>

      {mode === "server" ? (
        <>
          <Stack direction={{ xs: "column", sm: "row" }} spacing={1}>
            <TextField
              fullWidth
              size="small"
              label="Server directory"
              placeholder="/mnt/obsidian/airtype"
              value={path}
              onChange={(event) => onChange({ server_vault_path: event.target.value })}
              helperText="Absolute path on the server. Notes are written directly into this folder."
            />
            <Button variant="outlined" onClick={openBrowser} sx={{ flexShrink: 0, alignSelf: "flex-start" }}>
              Browse…
            </Button>
          </Stack>
          <Box sx={{ p: 1.5, border: 1, borderColor: "divider", borderRadius: 1 }}>
            <Typography variant="body2" sx={{ overflowWrap: "anywhere" }}>
              Saved on server at: <Box component="code" sx={{ fontFamily: "monospace" }}>{current?.path || path || "(not set)"}</Box>
            </Typography>
            <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 1, flexWrap: "wrap" }} useFlexGap>
              {current ? (
                <>
                  <Chip size="small" color={current.exists && current.is_dir ? "success" : "warning"}
                    label={!current.exists ? "Does not exist" : current.is_dir ? "Exists" : "Not a directory"} />
                  <Chip size="small" color={current.writable ? "success" : "error"}
                    label={current.writable ? "Writable" : "Not writable"} />
                </>
              ) : null}
              <Button size="small" onClick={() => { setCheckedPath(path); void status.refetch(); }} disabled={!path.trim()}>
                Check again
              </Button>
            </Stack>
            {current?.error ? <Alert severity="warning" sx={{ mt: 1 }}>{current.error}</Alert> : null}
            {checkedPath === path && status.error ? (
              <Alert severity="error" sx={{ mt: 1 }}>{status.error instanceof Error ? status.error.message : String(status.error)}</Alert>
            ) : null}
          </Box>
        </>
      ) : null}

      <Dialog open={open} onClose={() => setOpen(false)} fullWidth maxWidth="sm">
        <DialogTitle>Choose a server directory</DialogTitle>
        <DialogContent>
          <Stack direction="row" spacing={1} sx={{ mb: 1.5, flexWrap: "wrap" }} useFlexGap>
            {(browser.data?.roots || status.data?.roots || []).map((root) => (
              <Chip key={root.path} label={root.label + ": " + root.path} onClick={() => setBrowsePath(root.path)} variant="outlined" />
            ))}
          </Stack>
          <Typography variant="body2" sx={{ fontFamily: "monospace", overflowWrap: "anywhere", mb: 1 }}>
            {browser.data?.path || browsePath}
          </Typography>
          <Button size="small" disabled={!browser.data?.parent || browser.isFetching}
            onClick={() => { if (browser.data?.parent) setBrowsePath(browser.data.parent); }}>
            ↑ Parent folder
          </Button>
          {browser.error ? <Alert severity="error">{browser.error instanceof Error ? browser.error.message : String(browser.error)}</Alert> : null}
          {browser.data?.error ? <Alert severity="warning">{browser.data.error}</Alert> : null}
          {browser.isFetching ? <Typography variant="body2" sx={{ py: 1 }}>Loading…</Typography> : null}
          <List dense sx={{ maxHeight: 360, overflowY: "auto" }}>
            {(browser.data?.directories || []).map((directory) => (
              <ListItemButton key={directory.path} onClick={() => setBrowsePath(directory.path)}>
                <ListItemText primary={"📁 " + directory.name} />
              </ListItemButton>
            ))}
          </List>
          {browser.data?.is_dir && !browser.data.error && browser.data.directories.length === 0 ? (
            <Typography variant="body2" color="text.secondary">No subfolders</Typography>
          ) : null}
          {browser.data?.is_dir ? (
            <Typography variant="body2" color={browser.data.writable ? "success.main" : "error.main"}>
              {browser.data.writable ? "This folder is writable." : "This folder is not writable."}
            </Typography>
          ) : null}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setOpen(false)}>Cancel</Button>
          <Button variant="contained" disabled={!browser.data?.is_dir || browser.isFetching || Boolean(browser.error)}
            onClick={() => {
              if (browser.data) {
                onChange({ server_vault_path: browser.data.path });
                setCheckedPath(browser.data.path);
              }
              setOpen(false);
            }}>
            Use this folder
          </Button>
        </DialogActions>
      </Dialog>
    </Stack>
  );
}
