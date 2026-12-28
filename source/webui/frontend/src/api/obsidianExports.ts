import { useMutation, useQueryClient } from "@tanstack/react-query";
import { watchObsidianExport } from "./clipRequests";
import { apiRequest } from "./client";

export type ObsidianExportResult = {
  mode?: "localapp" | "server";
  export_id?: string;
  download_url?: string;
  open_url?: string;
  note_count: number;
  note_ids: string[];
  saved_dir?: string;
  saved_files?: { id?: string; path: string; reused?: boolean }[];
  failed?: number;
  errors?: { id: string; error: string }[];
  skipped?: number;
  rejected?: { id: string; reason: string }[];
};

export function serverSaveMessage(result: ObsidianExportResult): string {
  const count = result.note_count;
  let message = `Saved ${count} note${count === 1 ? "" : "s"} to server: ${result.saved_dir || ""}`;
  if (result.failed) {
    message += `\n${result.failed} failed: ${(result.errors || []).map((item) => item.error).join("; ")}`;
  }
  if (result.rejected?.length) {
    message += `\n${result.rejected.length} changed or unavailable while saving and were not marked as saved.`;
  }
  if (result.skipped) {
    message += `\n${result.skipped} skipped.`;
  }
  return message;
}

/** Create a Local App import manifest for one id, several ids, or every ready note. */
export function createObsidianExport(ids?: string[]) {
  return apiRequest<ObsidianExportResult>("/api/obsidian-exports", {
    method: "POST",
    body: JSON.stringify(ids ? { ids } : {})
  });
}

/** Create the export and open `airtype://obsidian-import?url=…`. */
export async function handoffObsidianExport(ids?: string[]) {
  const result = await createObsidianExport(ids);
  if (result.mode === "server") return result;
  watchObsidianExport(result.note_ids);
  if (typeof window !== "undefined" && result.open_url) {
    window.location.href = result.open_url;
  }
  return result;
}

export function useObsidianExportMutation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (ids?: string[]) => handoffObsidianExport(ids),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["clip-requests"] });
    }
  });
}
