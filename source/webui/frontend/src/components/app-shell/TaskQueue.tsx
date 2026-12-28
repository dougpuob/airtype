import CloseRoundedIcon from "@mui/icons-material/CloseRounded";
import { Box, Button, Chip, IconButton, LinearProgress, Typography, useMediaQuery, useTheme } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { useCancelClipRequestMutation, useDeleteClipRequestMutation, type ClipRequest } from "../../api/clipRequests";
import { serverSaveMessage, useObsidianExportMutation } from "../../api/obsidianExports";
import { clipHasNote } from "../../api/clipRequests";
import { useSettingsQuery } from "../../api/settings";
import { useClipRequestSelection } from "./ClipRequestContext";

const statusLabel: Record<string, string> = {
  queued: "Queued",
  running: "In progress",
  completed: "Done",
  failed: "Failed",
  duplicate_cancelled: "Duplicate cancelled"
};

/** Status emoji for the queue list (text-sized, replaces the old colour dot). */
const statusEmoji: Record<string, string> = {
  queued: "⚪",
  running: "🟢",
  completed: "⚫",
  failed: "🔴",
  duplicate_cancelled: "🟠"
};

const kindLabel: Record<string, string> = {
  voice: "Voice",
  article: "Article",
  post: "Post"
};

export function clipOrigin(request: Pick<ClipRequest, "origin">) {
  return request.origin === "watching" ? "watching" : "manual";
}

export function clipOriginLabel(origin: string) {
  return origin === "watching" ? "Watching" : "Manual";
}

export function clipKindLabel(kind: string) {
  return kindLabel[kind] || kind;
}

const platformNames: Array<[RegExp, string]> = [
  [/(^|\.)threads\.(net|com)$/, "Threads"],
  [/(^|\.)instagram\.com$/, "Instagram"],
  [/(^|\.)(x|twitter)\.com$/, "X"],
  [/(^|\.)(youtube\.com|youtu\.be)$/, "YouTube"],
  [/(^|\.)(bilibili\.com|b23\.tv)$/, "Bilibili"],
  [/(^|\.)facebook\.com$/, "Facebook"]
];

const reservedPaths = new Set(["p", "reel", "reels", "post", "watch", "shorts", "video", "status", "i", "home", "explore"]);

/** Platform and account parsed from a clip URL, e.g. "Threads @n.ina3373". */
export function clipAccount(source: string) {
  let url: URL;
  try {
    url = new URL(source);
  } catch {
    return "";
  }
  const host = url.hostname.replace(/^www\./, "").replace(/^m\./, "");
  const platform = platformNames.find(([pattern]) => pattern.test(host))?.[1] || host;
  const first = decodeURIComponent(url.pathname.split("/").filter(Boolean)[0] || "");
  let user = "";
  if (first.startsWith("@")) user = first;
  else if (["Threads", "Instagram", "X"].includes(platform) && first && !reservedPaths.has(first.toLowerCase())) user = `@${first}`;
  return user ? `${platform} ${user}` : platform;
}

export function TaskQueue({ onOpenRequest }: { onOpenRequest?: () => void } = {}) {
  const theme = useTheme();
  const isMobile = useMediaQuery(theme.breakpoints.down("sm"));
  const { requests, selectedId, select } = useClipRequestSelection();
  const cancelClip = useCancelClipRequestMutation();
  const deleteClip = useDeleteClipRequestMutation();
  const exportObsidian = useObsidianExportMutation();
  const queryClient = useQueryClient();
  const settingsQuery = useSettingsQuery();
  const readyCount = requests.filter((item) => item.status === "completed" && clipHasNote(item)).length;
  const saving = exportObsidian.isPending;

  async function saveAllRequests() {
    try {
      const result = await exportObsidian.mutateAsync(undefined);
      if (result.mode === "server") {
        await queryClient.invalidateQueries({ queryKey: ["clip-requests"] });
        window.alert(serverSaveMessage(result));
        return;
      }
      window.alert(`Opening AirType to save ${result.note_count} note${result.note_count === 1 ? "" : "s"} to Obsidian.`);
    } catch (error) {
      window.alert(`Save all failed: ${error instanceof Error ? error.message : String(error)}`);
    }
  }
  const navigate = useNavigate();
  const location = useLocation();

  function openRequest(id: string) {
    select(id);
    if (location.pathname !== "/v-to-text") navigate("/v-to-text");
    onOpenRequest?.();
  }

  return (
    <Box sx={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column", mt: 2, mb: 1 }}>
      <Typography
        variant="overline"
        sx={{
          color: "text.secondary",
          fontSize: 11,
          fontWeight: 700,
          letterSpacing: 0.4,
          px: 1.5,
          mb: 1,
          textTransform: "none"
        }}
      >
        Not saved to Obsidian
      </Typography>
      {(!isMobile || settingsQuery.data?.obsidian?.save_mode === "server") && readyCount > 0 ? (
        <Button
          size="small"
          variant="contained"
          disabled={saving}
          onClick={() => void saveAllRequests()}
          sx={{ mx: 1, mb: 1, textTransform: "none" }}
        >
          {exportObsidian.isPending ? "Saving…" : `Save all to Obsidian (${readyCount})`}
        </Button>
      ) : null}
      <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto", px: 0.5 }}>
        {requests.length === 0 ? (
          <Typography variant="body2" color="text.secondary" sx={{ px: 1, py: 1 }}>
            No pending requests
          </Typography>
        ) : (
          requests.map((task) => {
            const selected = task.id === selectedId;
            return (
              <Box
                key={task.id}
                onClick={() => openRequest(task.id)}
                sx={{
                  position: "relative",
                  mb: 0.75,
                  p: 1,
                  pr: 3.5,
                  border: 1,
                  borderColor: selected ? "primary.main" : "divider",
                  borderRadius: 1,
                  bgcolor: selected ? "primary.light" : "background.paper",
                  cursor: "pointer"
                }}
              >
                <IconButton
                  aria-label="Delete"
                  size="small"
                  onClick={(event) => {
                    event.stopPropagation();
                    void deleteClip.mutateAsync(task.id);
                  }}
                  sx={{
                    position: "absolute",
                    top: 2,
                    right: 2,
                    width: 22,
                    height: 22,
                    color: "text.secondary"
                  }}
                >
                  <CloseRoundedIcon sx={{ fontSize: 16 }} />
                </IconButton>
                <Box sx={{ display: "flex", alignItems: "center", gap: 0.5, minWidth: 0, mb: 0.25 }}>
                  <Box
                    component="span"
                    role="img"
                    aria-label={clipStatusLabel(task.status)}
                    title={clipStatusLabel(task.status)}
                    sx={{ flexShrink: 0, fontSize: "0.95rem", lineHeight: 1 }}
                  >
                    {statusEmoji[task.status] || "⚪"}
                  </Box>
                  <Typography variant="caption" fontWeight={600} noWrap sx={{ flexShrink: 0 }}>
                    {formatClipDateTime(task)}
                  </Typography>
                  <Chip
                    size="small"
                    variant="outlined"
                    label={clipKindLabel(task.kind)}
                    sx={{ height: 18, flexShrink: 0, "& .MuiChip-label": { px: 0.75, fontSize: 10 } }}
                  />
                  <Chip
                    size="small"
                    color={clipOrigin(task) === "watching" ? "secondary" : "primary"}
                    label={clipOriginLabel(clipOrigin(task))}
                    sx={{ height: 18, flexShrink: 0, "& .MuiChip-label": { px: 0.75, fontSize: 10 } }}
                  />
                </Box>
                <Typography
                  variant="caption"
                  fontWeight={600}
                  sx={{ display: "block", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                >
                  {clipDisplayTitle(task)}
                </Typography>
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ display: "block", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                >
                  {task.source}
                </Typography>
                {task.notes?.trim() ? (
                  <Typography
                    variant="caption"
                    color="text.primary"
                    sx={{ display: "block", mt: 0.25, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                  >
                    {task.notes}
                  </Typography>
                ) : null}
                {task.status === "running" ? (
                  <Box sx={{ mt: 0.75 }}>
                    <Typography variant="caption" color="text.secondary">
                      {task.message || "In progress"} {Math.round(task.progress || 0)}%
                    </Typography>
                    <LinearProgress
                      variant="determinate"
                      value={Math.max(0, Math.min(100, task.progress || 0))}
                      sx={{ mt: 0.5, height: 4, borderRadius: 99 }}
                    />
                  </Box>
                ) : null}
                {task.duplicate === "proceeded" ? (
                  <Typography variant="caption" sx={{ display: "block", mt: 0.5, color: "#B54708" }}>
                    Duplicate continued
                  </Typography>
                ) : null}
                {task.status === "duplicate_cancelled" && clipExistingGuid(task) ? (
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ display: "block", mt: 0.5, overflowWrap: "anywhere" }}
                  >
                    {clipExistingGuid(task)}
                  </Typography>
                ) : null}
                {task.status === "completed" && task.obsidian_save_error ? (
                  <Typography variant="caption" color="error" sx={{ display: "block", mt: 0.5, overflowWrap: "anywhere" }}>
                    {"Obsidian save failed: " + task.obsidian_save_error}
                  </Typography>
                ) : null}
                {task.status === "failed" && task.error ? (
                  <Typography variant="caption" color="error" sx={{ display: "block", mt: 0.5 }}>
                    {task.error}
                  </Typography>
                ) : null}
                {task.status === "queued" || task.status === "running" ? (
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    fullWidth
                    onClick={(event) => {
                      event.stopPropagation();
                      void cancelClip.mutateAsync(task.id);
                    }}
                    sx={{ mt: 0.75, minHeight: 28, py: 0, fontSize: 12 }}
                  >
                    Stop
                  </Button>
                ) : null}
              </Box>
            );
          })
        )}
      </Box>
    </Box>
  );
}

/**
 * `YYYY-MM-DD HH:MM:SS` (local time) for a queue item.
 * Prefers `created_at` (ISO 8601 with seconds); falls back to the request id
 * (`YYYYMMDD-HHMMSS`, with an optional `-N` suffix for same-second requests).
 */
export function formatClipDateTime(task: Pick<ClipRequest, "id" | "created_at">) {
  const pad = (value: number) => String(value).padStart(2, "0");
  const created = task.created_at ? new Date(task.created_at) : null;
  if (created && !Number.isNaN(created.getTime())) {
    return (
      `${created.getFullYear()}-${pad(created.getMonth() + 1)}-${pad(created.getDate())} ` +
      `${pad(created.getHours())}:${pad(created.getMinutes())}:${pad(created.getSeconds())}`
    );
  }
  const match = /^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})?/.exec(task.id);
  if (!match) return task.id;
  return `${match[1]}-${match[2]}-${match[3]} ${match[4]}:${match[5]}:${match[6] ?? "00"}`;
}

/** Pure title (no date/time); before the title is generated, the source account or status message. */
export function clipDisplayTitle(task: Pick<ClipRequest, "title" | "source" | "message">) {
  return task.title?.trim() || clipAccount(task.source) || task.message || task.source;
}

export function formatClipTime(id: string) {
  const match = /^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})/.exec(id);
  if (!match) return id;
  return `${match[2]}/${match[3]} ${match[4]}:${match[5]}`;
}

export function clipStatusLabel(status: string) {
  return statusLabel[status] || status.replace(/_/g, " ");
}

/** The UID already on today's list, for a duplicate-cancelled request. */
export function clipExistingGuid(task: Pick<ClipRequest, "guid" | "duplicate_of">) {
  return task.duplicate_of?.guid || task.guid || "";
}
