import path from "node:path";
import { projectCwd, type RewindPreview, type RewindResult, type RunChanges } from "./api.js";
import { sanitizeTerminalText } from "./sanitize.js";

function fileName(value: string): string {
  const relative = path.isAbsolute(value) ? path.relative(projectCwd(), value) : value;
  const label = relative && relative.length < value.length ? relative : value;
  return sanitizeTerminalText(label)
    .replaceAll("\n", "\\n")
    .replaceAll("\t", "\\t")
    .replace(/[\\`*_{}[\]<>]/g, "\\$&");
}

function diffBlock(value: string): string {
  const diff = sanitizeTerminalText(value);
  // A documentation file may contain its own closing Markdown fence.
  const length = (diff.match(/~+/g) ?? []).reduce((longest, run) => Math.max(longest, run.length), 2);
  const fence = "~".repeat(length + 1);
  return `${fence}diff\n${diff}\n${fence}`;
}

export function describePreview(preview: RewindPreview): string {
  const lines = [
    `Undo preview · ${preview.run_id} · no files changed`,
    "Only tracked file writes are covered. Shell commands, Git operations and external actions remain unchanged.",
  ];
  for (const file of preview.files) {
    lines.push(`${file.status} · ${file.action} ${fileName(file.path)}${file.reason ? ` (${file.reason})` : ""}`);
    if (file.diff) lines.push(diffBlock(file.diff));
  }
  if (preview.files.length > 20) lines.push("Only the first 20 diffs are shown.");
  if (preview.files.some((f) => f.status === "ready")) {
    lines.push("Use /undo apply to change only ready files.");
  }
  if (preview.files.some((f) => f.status === "legacy")) {
    lines.push(
      "Unverified legacy files are skipped. Review their contents before /undo legacy applies ready AND legacy files.",
    );
  }
  return sanitizeTerminalText(lines.join("\n\n"));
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
    for (const file of paths) lines.push(`- ${label} · ${fileName(file)}`);
  }
  const summary =
    result.reason === "preview_changed"
      ? "Files changed since preview. Nothing applied. Preview again with /undo."
      : counts.join(", ") || "No matching checkpoint.";
  return { summary, details: sanitizeTerminalText([summary, "", ...lines].join("\n")) };
}

export function describeChanges(result: RunChanges): string {
  const lines = [
    `File changes · ${result.run_id}`,
    "Original to current contents, including later edits. Only checkpointed file writes are shown.",
  ];
  if (!result.files.length) lines.push("No file checkpoints for this task.");
  for (const file of result.files) {
    const label = file.existed ? "modified" : "created";
    const reason = file.reason ? ` · ${file.reason}` : "";
    lines.push(`${label} · ${fileName(file.path)}${reason}`);
    if (file.diff) lines.push(diffBlock(file.diff));
  }
  if (result.files.length > 20) lines.push("Only the first 20 diffs are shown.");
  return sanitizeTerminalText(lines.join("\n\n"));
}
