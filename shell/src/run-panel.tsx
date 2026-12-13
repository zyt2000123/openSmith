import { Box, Text } from "ink";

import type { AgentHealth, ObservabilityRun, ProjectRun, RunIncident } from "./api.js";
import { getVisibleList, RUNS_PANEL_VISIBLE_ITEMS } from "./list-navigation.js";
import { PanelContainer } from "./panel-container.js";
import { ACCENT, ERROR, INFO, MUTED, SUCCESS, WARNING } from "./theme.js";
import { formatTokenCount } from "./token-stats.js";

function localTime(value: string | null | undefined): string {
  if (!value) return "";
  const time = new Date(value);
  if (Number.isNaN(time.getTime())) return "";
  return time.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
    timeZoneName: "short",
  });
}

function outcomeColor(outcome: string | null | undefined): string {
  if (outcome === "completed") return INFO;
  if (outcome === "failed") return ERROR;
  if (outcome === "incomplete" || outcome === "cancelled") return WARNING;
  return MUTED;
}

function finiteDisplayNumber(value: number | null | undefined): number {
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

function RunExplorerContent({
  runs,
  health,
  incidents,
}: {
  runs: ObservabilityRun[];
  health: AgentHealth | null;
  incidents: RunIncident[] | null;
}) {
  return (
    <>
      {health ? (
        <Box marginTop={1} gap={2}>
          <Text color={health.success_rate >= 0.8 ? INFO : WARNING}>
            success {(health.success_rate * 100).toFixed(0)}% ({health.completed_count}/{health.run_count})
          </Text>
          <Text color={MUTED}>{formatTokenCount(health.tokens_per_run)} tokens/run</Text>
          <Text color={MUTED}>{finiteDisplayNumber(health.average_backtracks).toFixed(1)} backtracks/run</Text>
        </Box>
      ) : (
        <Text color={WARNING}>Health summary is unavailable.</Text>
      )}
      {incidents === null ? (
        <Box marginTop={1}>
          <Text color={WARNING}>Incident summary is unavailable.</Text>
        </Box>
      ) : incidents.length ? (
        <Box flexDirection="column" marginTop={1}>
          <Text color={WARNING}>Incidents</Text>
          {incidents.slice(0, 3).map((incident) => (
            <Text
              key={`${incident.run_id}:${incident.category}`}
              color={incident.severity === "error" ? ERROR : WARNING}
            >
              {incident.severity.toUpperCase()} · {incident.category} · {incident.run_id.slice(0, 10)} ·{" "}
              {incident.message}
            </Text>
          ))}
        </Box>
      ) : (
        <Box marginTop={1}>
          <Text color={INFO}>No active incident in the displayed window.</Text>
        </Box>
      )}
      <Box marginTop={1}>
        <Text color={MUTED}>Recent runs</Text>
      </Box>
      {runs.map((run) => (
        <Box key={run.run_id} flexDirection="column" marginTop={1}>
          <Box gap={1}>
            <Text color={outcomeColor(run.outcome)} bold>
              {run.outcome || "unknown"}
            </Text>
            <Text color={MUTED}>{localTime(run.finished_at)}</Text>
            <Text color={MUTED}>{run.run_id.slice(0, 10)}</Text>
          </Box>
          <Text color={MUTED}>
            {run.event_count} events · {run.tool_call_count} tools · {run.backtrack_count} backtracks ·{" "}
            {formatTokenCount(run.total_tokens)} tokens
            {run.forced_skill ? ` · skill ${run.forced_skill}` : ""}
            {run.reason ? ` · ${run.reason}` : ""}
          </Text>
        </Box>
      ))}
    </>
  );
}

function Evidence({ item }: { item: ProjectRun }) {
  const files = [
    item.file_count ? `${item.file_count} checkpointed file${item.file_count === 1 ? "" : "s"}` : "No file checkpoints",
    item.edited_count ? `${item.edited_count} edited later` : null,
    item.conflict_count > item.edited_count ? `${item.conflict_count} conflicts` : null,
    item.unavailable_count ? `${item.unavailable_count} uncertain` : null,
  ]
    .filter(Boolean)
    .join(" · ");
  const hasTest = item.test_runner && typeof item.test_exit_code === "number" && item.verification !== "unknown";
  return (
    <Text>
      <Text color={item.conflict_count || item.unavailable_count ? WARNING : MUTED}>{files}</Text>
      <Text color={MUTED}> · </Text>
      {hasTest ? (
        <Text color={item.verification === "passed" ? SUCCESS : ERROR}>
          {item.test_runner} · exit {item.test_exit_code}
        </Text>
      ) : (
        <Text color={MUTED}>Tests unverified</Text>
      )}
    </Text>
  );
}

function Outcome({ item }: { item: ProjectRun }) {
  return (
    <Text color={outcomeColor(item.status)}>
      {item.status}
      {item.reason ? ` · ${item.reason.replaceAll("_", " ")}` : ""}
    </Text>
  );
}

export function LastProjectTask({ item }: { item: ProjectRun }) {
  return (
    <Box flexDirection="column" marginBottom={1}>
      <Text wrap="truncate-end">
        <Text color={ACCENT} bold>
          Last task here{" "}
        </Text>
        <Text color={INFO}>{item.title}</Text>
      </Text>
      <Text>
        <Outcome item={item} />
        <Text color={MUTED}> · </Text>
        <Evidence item={item} />
      </Text>
      <Text color={MUTED}>{item.resumable ? "/resume from the saved turn · " : ""}/runs for changes and undo</Text>
    </Box>
  );
}

function ProjectTasks({ items, index, error }: { items: ProjectRun[] | null; index: number; error?: string | null }) {
  if (error) return <Text color={WARNING}>Project history unavailable · {error}</Text>;
  if (!items) return <Text color={MUTED}>Reading local tasks…</Text>;
  const selected = items[index];
  if (!selected) return <Text color={MUTED}>No retained tasks in this project yet.</Text>;
  const visible = getVisibleList(items, index, RUNS_PANEL_VISIBLE_ITEMS);
  return (
    <>
      {visible.items.map((item, offset) => {
        const active = visible.startIndex + offset === index;
        return (
          <Text key={item.run_id} wrap="truncate-end" color={active ? ACCENT : MUTED} bold={active}>
            {active ? "› " : "  "}
            {item.run_id.slice(0, 10)} {item.title}
          </Text>
        );
      })}
      <Box flexDirection="column" marginTop={1}>
        <Text color={MUTED}>
          {index + 1}/{items.length} · {localTime(selected.updated_at)} · {selected.run_id}
        </Text>
        <Text>
          <Outcome item={selected} />
          <Text color={MUTED}> · session {selected.session_id}</Text>
        </Text>
        <Evidence item={selected} />
        <Text color={selected.resumable ? INFO : WARNING}>
          {selected.resumable
            ? "Continue from the saved turn. New approvals may be required."
            : selected.resume_blocked}
        </Text>
      </Box>
      <Box marginTop={1}>
        <Text color={INFO}>1 changes · 2 resume · 3 preview undo · t trace</Text>
      </Box>
    </>
  );
}

export function RunExplorerPanel({
  runs,
  health,
  incidents,
  projectRuns = null,
  projectRunIndex = 0,
  projectRunsError,
  runView = "all",
}: {
  projectRuns?: ProjectRun[] | null;
  projectRunIndex?: number;
  projectRunsError?: string | null;
  runView?: "project" | "all";
  runs: ObservabilityRun[] | null;
  health: AgentHealth | null;
  incidents: RunIncident[] | null;
}) {
  if (runView === "project") {
    return (
      <PanelContainer
        title="Project tasks"
        description="↑ ↓ select · Enter to compare files"
        footer="g all projects · Esc back"
      >
        <ProjectTasks items={projectRuns} index={projectRunIndex} error={projectRunsError} />
      </PanelContainer>
    );
  }
  const content =
    runs === null ? (
      <Text color={MUTED}>Loading observability…</Text>
    ) : runs.length === 0 ? (
      <Text color={MUTED}>No completed or interrupted runs recorded yet.</Text>
    ) : (
      <RunExplorerContent runs={runs} health={health} incidents={incidents} />
    );

  return (
    <PanelContainer
      title="Observability · all projects"
      description="Local run health · `/trace <run-id>` for RCA"
      footer="g project tasks · Esc back"
    >
      {content}
    </PanelContainer>
  );
}
