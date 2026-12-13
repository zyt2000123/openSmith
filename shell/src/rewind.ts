import type { RewindPreview, RewindResult } from "./api.js";
import { sanitizeTerminalText } from "./sanitize.js";

export function describePreview(preview: RewindPreview): string {
  const lines = [
    `Undo preview · ${preview.run_id} · no files changed`,
    "Only tracked file writes are covered. Shell commands, Git operations and external actions remain unchanged.",
  ];
  for (const file of preview.files) {
    lines.push(`${file.status} · ${file.action} ${file.path}${file.reason ? ` (${file.reason})` : ""}`);
    if (file.diff) lines.push(file.diff);
  }
  if (preview.files.some((f) => f.status === "ready")) {
    lines.push("Use /undo apply to change only ready files.");
  }
  if (preview.files.some((f) => f.status === "legacy")) {
    lines.push(
      "Unverified legacy files are skipped. Review their contents before /undo legacy applies ready AND legacy files.",
    );
  }
  return sanitizeTerminalText(lines.join("\n"));
}

export function describeRewind(result: RewindResult): { summary: string; details: string } {
  const lines: string[] = [];
  const counts: string[] = [];
  for (const [label, paths] of [
    ["restored", result.restored_files],
    ["deleted", result.deleted_files],
    ["conflict", result.conflict_files],
    ["failed", result.failed_files],
  ] as const) {
    if (paths.length) counts.push(`${paths.length} ${label}`);
    for (const path of paths) lines.push(`${label} · ${path}`);
  }
  const summary =
    result.reason === "preview_changed"
      ? "Files changed since preview. Nothing applied. Preview again with /undo."
      : counts.join(", ") || "No matching checkpoint.";
  return { summary, details: sanitizeTerminalText([summary, ...lines].join("\n")) };
}
