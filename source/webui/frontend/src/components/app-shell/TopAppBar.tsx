import CircleIcon from "@mui/icons-material/Circle";
import LogoutOutlinedIcon from "@mui/icons-material/LogoutOutlined";
import MenuIcon from "@mui/icons-material/Menu";
import { AppBar, Box, Button, ButtonBase, Chip, IconButton, Stack, Toolbar, Tooltip, Typography, useMediaQuery, useTheme } from "@mui/material";
import { useNavigate } from "react-router-dom";
import { useAuthStatusQuery, useLogoutMutation } from "../../api/auth";
import { useSettingsQuery } from "../../api/settings";
import { useLocalLlmHealthQuery, useWhisperServerStatusQuery } from "../../api/serviceStatus";
import { useWorkGuard } from "../../hooks/useWorkGuard";
import { aiRouteMode } from "../../types/settings";

type TopAppBarProps = {
  sidebarWidth: number;
  onMenuClick?: () => void;
};

export function TopAppBar({ sidebarWidth, onMenuClick }: TopAppBarProps) {
  const theme = useTheme();
  const compact = useMediaQuery(theme.breakpoints.down("sm"));
  const { requestLeave } = useWorkGuard();
  const authQuery = useAuthStatusQuery();
  const logout = useLogoutMutation();
  const settingsQuery = useSettingsQuery();
  const navigate = useNavigate();
  const obsidian = settingsQuery.data?.obsidian;
  const obsidianServer = obsidian?.save_mode === "server";
  const obsidianTarget = obsidianServer
    ? "Server directory: " + (obsidian?.server_vault_path || "/mnt/obsidian/airtype")
    : "Local App vault: " + (obsidian?.vault_name || "currently open vault") + (obsidian?.default_folder ? " / " + obsidian.default_folder : "");
  const whisperStatus = useWhisperServerStatusQuery();
  const llmHealth = useLocalLlmHealthQuery(settingsQuery.data);
  const asr = serviceChipState({
    isLoading: whisperStatus.isLoading,
    isError: whisperStatus.isError,
    online: whisperStatus.data?.running === true || Boolean(whisperStatus.data?.endpoint)
  });
  const llm = serviceChipState({
    isLoading: settingsQuery.isLoading || llmHealth.isLoading,
    isError: settingsQuery.isError || llmHealth.isError,
    online: llmHealth.data?.ok === true,
    disabled: !settingsQuery.data?.llm?.provider || !settingsQuery.data?.llm?.endpoint
  });
  // Cloud: "In use" when any AI step is bound to a cloud route; no health check.
  const cloudInUse = aiRouteMode(settingsQuery.data) !== "local";
  const cloud: ChipState = settingsQuery.isLoading
    ? { label: "Checking", color: "default" }
    : cloudInUse
      ? { label: "In use", color: "info" }
      : { label: "Not in use", color: "default" };

  return (
    <AppBar
      position="static"
      color="inherit"
      elevation={0}
      sx={{
        gridColumn: "1 / -1",
        gridRow: 1,
        borderBottom: 1,
        borderColor: "divider",
        bgcolor: "rgba(255, 255, 255, 0.92)",
        backdropFilter: "blur(16px)"
      }}
    >
      <Toolbar sx={{ minHeight: "58px !important", px: { xs: 1.25, md: 2.5 }, gap: 1 }}>
        <IconButton
          aria-label="Open workspace navigation"
          edge="start"
          onClick={onMenuClick}
          sx={{ display: { xs: "inline-flex", md: "none" }, mr: 0.25 }}
        >
          <MenuIcon />
        </IconButton>
        <ButtonBase
          aria-label="Reload AirType"
          onClick={() => requestLeave(() => window.location.reload())}
          sx={{
            width: { xs: "auto", md: sidebarWidth - 20 },
            flexShrink: 0,
            minWidth: 0,
            justifyContent: "flex-start",
            gap: 1.25,
            borderRadius: 1.5,
            px: 0.5,
            py: 0.25
          }}
        >
          <Box
            component="img"
            src="/app/favicon.svg"
            alt=""
            sx={{
              width: 40,
              height: 40,
              p: 0.7,
              borderRadius: 2,
              border: 1,
              borderColor: "divider",
              bgcolor: "background.paper"
            }}
          />
          <Typography variant="h3" component="div">
            AirType
          </Typography>
        </ButtonBase>
        <Box sx={{ flex: 1 }} />
        <Stack
          direction="row"
          spacing={0.75}
          alignItems="center"
          sx={{ display: { xs: "none", sm: "flex" }, minWidth: 0, overflow: "hidden" }}
        >
          <Tooltip title="ASR (Whisper) server health (polled every 10s).">
            <span>
              <ServiceChip label={compact ? "ASR" : "ASR Server"} state={asr} />
            </span>
          </Tooltip>
          <Tooltip title="Local LLM server health (polled every 10s).">
            <span>
              <ServiceChip label={compact ? "Local" : "Home AI"} state={llm} />
            </span>
          </Tooltip>
          <Tooltip title="In use = at least one AI step uses a cloud route (Settings → AI steps). Not health-checked.">
            <span>
              <ServiceChip label="Cloud AI" state={cloud} />
            </span>
          </Tooltip>
        </Stack>
        {settingsQuery.data ? (
          <Tooltip title={obsidianTarget}>
            <Chip
              size="small"
              clickable
              variant="outlined"
              color={obsidianServer ? "primary" : "default"}
              label={obsidianServer ? "Obsidian: Server" : "Obsidian: Local App"}
              onClick={() => requestLeave(() => navigate("/settings?section=obsidian"))}
              sx={{ flexShrink: 0, borderRadius: 999 }}
            />
          </Tooltip>
        ) : null}
        {authQuery.data?.enabled ? (
          compact ? (
            <Tooltip title="Sign out">
              <IconButton
                aria-label="Sign out"
                disabled={logout.isPending}
                onClick={() => logout.mutate()}
                size="small"
              >
                <LogoutOutlinedIcon fontSize="small" />
              </IconButton>
            </Tooltip>
          ) : (
            <Button
              color="inherit"
              disabled={logout.isPending}
              onClick={() => logout.mutate()}
              startIcon={<LogoutOutlinedIcon />}
              size="small"
            >
              Sign out
            </Button>
          )
        ) : null}
      </Toolbar>
    </AppBar>
  );
}

type ChipState = {
  label: "Checking" | "Ready" | "Offline" | "In use" | "Not in use";
  color: "default" | "success" | "error" | "info";
};

function ServiceChip({ label, state }: { label: string; state: ChipState }) {
  return (
    <Chip
      size="small"
      icon={<CircleIcon sx={{ fontSize: "10px !important" }} />}
      label={`${label}: ${state.label}`}
      variant="outlined"
      color={state.color}
      sx={{
        maxWidth: { xs: 96, sm: "none" },
        "& .MuiChip-label": {
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap"
        }
      }}
    />
  );
}

function serviceChipState(input: {
  isLoading: boolean;
  isError: boolean;
  online: boolean;
  disabled?: boolean;
}): ChipState {
  if (input.isLoading) return { label: "Checking", color: "default" };
  if (input.disabled || input.isError || !input.online) return { label: "Offline", color: "error" };
  return { label: "Ready", color: "success" };
}
