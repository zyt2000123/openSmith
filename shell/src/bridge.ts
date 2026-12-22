/**
 * NodeBridge — all backend communication goes through here.
 * UI components never call api.ts directly; they call bridge methods.
 */

import type { StoreApi } from "zustand/vanilla";

import { createToolActivity } from "./activity.js";
import {
  CONTEXT_DISPLAY_WINDOW,
  compressSession,
  createSession,
  createSideSession,
  deleteSession,
  ensureAgentProfile,
  getLlmConfig,
  getObservabilityHealth,
  getRun,
  getRunChanges,
  getRunDiagnosis,
  getRunImprovementProposal,
  getTokenStats,
  initializeProjectInstructions,
  type LlmConfigInput,
  listCheckpoints,
  listMcpServers,
  listMessages,
  listObservabilityRuns,
  listProjectRuns,
  listRelayModels,
  listRunIncidents,
  listSessions,
  listSkills,
  NOT_READY_STATUS,
  type ProjectRun,
  previewRewind,
  projectCwd,
  promoteSideSession,
  type RewindPreview,
  type RunDiagnosis,
  type RunImprovementProposal,
  type RunState,
  resolveRunApproval,
  resumeApiRequests,
  rewindSession,
  runDoctorProbe,
  type Session,
  type StreamEvent,
  type StreamTerminalStatus,
  setLlmConfig,
  setSkillEnabled,
  steerSession,
  streamMessage,
  streamRunResume,
  suspendApiRequests,
  updateSessionModel,
} from "./api.js";
import { ensureLocalServer } from "./dev-server.js";
import { createModelPicker, type ModelPickerTarget } from "./model-picker.js";
import { MAX_QUEUED_MESSAGES, type QueuedMessage } from "./queue.js";
import { describeChanges, describePreview, describeRewind } from "./rewind.js";
import { sanitizeTerminalText } from "./sanitize.js";
import { createSetupDraft, fieldValue, setupFieldAt } from "./setup.js";
import { type AppStore, type ChatChannel, createEmptyChannelState, TRANSCRIPT_LIMIT } from "./store.js";
import { clearTerminal } from "./term.js";
import {
  appendQueuedSteering,
  limitTranscript,
  removeApprovalNotice,
  restartLatestTurn,
  restoreTranscript,
} from "./transcript-state.js";

export function errorMessage(error: unknown): string {
  return sanitizeTerminalText(error instanceof Error ? error.message : String(error));
}

function formatTraceStatus(diagnosis: RunDiagnosis, proposal: RunImprovementProposal | null): string {
  const heading = `Trace · ${diagnosis.run_id.slice(0, 10)} · ${diagnosis.status === "healthy" ? "healthy" : "attention"}`;
  const details = [
    `Summary: ${diagnosis.summary}`,
    diagnosis.failure_node ? `Node: ${diagnosis.failure_node}` : null,
    diagnosis.primary_category ? `Category: ${diagnosis.primary_category}` : null,
    diagnosis.evidence.length ? `Evidence: ${diagnosis.evidence.join(", ")}` : null,
    diagnosis.recommendation ? `Next: ${diagnosis.recommendation}` : null,
    proposal?.status === "proposed" ? `Proposal: ${proposal.title} (approval required)` : null,
    proposal?.suggested_change ? `Change: ${proposal.suggested_change}` : null,
    proposal === null ? "Proposal: unavailable; RCA remains available." : null,
  ].filter((line): line is string => Boolean(line));
  return [heading, ...details].join("\n");
}

// 逐 token 流式下每个 text_delta 触发一次 Ink 全量重绘；按 40ms 合帧。
function createTextBatcher(emit: (text: string) => void) {
  let pending = "";
  let timer: ReturnType<typeof setTimeout> | null = null;

  const flush = () => {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
    if (!pending) return;
    const batched = pending;
    pending = "";
    emit(batched);
  };

  return {
    push(text: string): void {
      pending += text;
      if (!timer) timer = setTimeout(flush, 40);
    },
    flush,
    discard(): void {
      if (timer) clearTimeout(timer);
      timer = null;
      pending = "";
    },
  };
}

function createProvisionalBatcher(emit: (provisionId: string, text: string) => void) {
  const pending = new Map<string, string>();
  let timer: ReturnType<typeof setTimeout> | null = null;

  const flush = (provisionId?: string) => {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }

    if (provisionId !== undefined) {
      const text = pending.get(provisionId);
      if (!text) return;
      pending.delete(provisionId);
      emit(provisionId, text);
      return;
    }

    for (const [id, text] of pending) {
      emit(id, text);
    }
    pending.clear();
  };

  return {
    push(provisionId: string, text: string): void {
      if (!provisionId || !text) return;
      pending.set(provisionId, `${pending.get(provisionId) ?? ""}${text}`);
      if (!timer) timer = setTimeout(flush, 40);
    },
    flush,
    discard(): void {
      if (timer) clearTimeout(timer);
      timer = null;
      pending.clear();
    },
  };
}

type TextBatcher = ReturnType<typeof createTextBatcher>;
type ProvisionalBatcher = ReturnType<typeof createProvisionalBatcher>;
type TerminalOutcome = { id?: string; status: StreamTerminalStatus; reason?: string; replyReplaced?: boolean };

export function terminalStatusMessage(status: StreamTerminalStatus, reason?: string): string {
  if (status === "incomplete" && reason === "awaiting_user_input") {
    return "Waiting for your input. Reply to continue the workflow.";
  }
  if (status === "incomplete" && reason === "model_output_limit") {
    return "Model output limit reached; the answer may be incomplete.";
  }
  if (reason === "blocked") {
    return "Agent was blocked; see the transcript for the reason.";
  }
  if (status === "incomplete") {
    return "Agent did not complete the task; see the transcript for the reason.";
  }
  return "Agent execution failed; see the transcript and server log for details.";
}

function applyBatchedStreamEvent(
  event: StreamEvent,
  messageBatcher: TextBatcher,
  provisionalBatcher: ProvisionalBatcher,
  applyEvent: (event: StreamEvent) => void,
): TerminalOutcome | null {
  if (event.type === "message") {
    provisionalBatcher.flush();
    messageBatcher.push(event.text);
    return null;
  }

  if (event.type === "provisional_text_delta") {
    messageBatcher.flush();
    provisionalBatcher.push(event.provisionId, event.text);
    return null;
  }

  messageBatcher.flush();
  if (event.type === "provisional_commit" || event.type === "provisional_retract") {
    provisionalBatcher.flush(event.provisionId);
  } else {
    provisionalBatcher.flush();
  }
  applyEvent(event);
  if (event.type !== "done") return null;
  return { id: event.id, status: event.status, reason: event.reason, replyReplaced: event.replyReplaced };
}

export class NodeBridge {
  private pendingPlan: { sessionId: string; replyId: string } | null = null;
  private undoPreview: { sessionId: string; origin?: string; cwd: string; preview: RewindPreview } | null = null;
  private activeRequests: Record<ChatChannel, AbortController | null> = {
    main: null,
    side: null,
  };
  private steeringInFlight: Record<ChatChannel, boolean> = {
    main: false,
    side: false,
  };
  private pendingSteers: Record<ChatChannel, Array<{ steerId: string; content: string }>> = {
    main: [],
    side: [],
  };
  private settledSteerIds: Record<ChatChannel, Set<string>> = {
    main: new Set(),
    side: new Set(),
  };
  private tokenStatsRequestId = 0;
  private observabilityRequestId = 0;
  private booting = false;
  private serverNote?: string;

  constructor(private store: StoreApi<AppStore>) {}

  private get activeRequest(): AbortController | null {
    return this.activeRequests[this.s.activeChannel];
  }

  private set activeRequest(controller: AbortController | null) {
    this.activeRequests[this.s.activeChannel] = controller;
  }

  private get s() {
    return this.store.getState();
  }

  enqueueMessage(text: string, skillName?: string, targetChannel?: ChatChannel): boolean {
    const normalized = text.trim();
    if (!normalized) return false;

    const channel = targetChannel ?? this.s.activeChannel;
    const chState = this.s.getChannelState(channel);
    const queuedMessages = chState?.queuedMessages ?? this.s.queuedMessages;
    if (queuedMessages.length >= MAX_QUEUED_MESSAGES) {
      if (channel === this.s.activeChannel) {
        this.s.set({ statusLine: `Queue is full (${MAX_QUEUED_MESSAGES}). Press Esc to remove the newest message.` });
      }
      return false;
    }

    const item: QueuedMessage = {
      id: `queue-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      text: normalized,
      ...(skillName ? { skillName } : {}),
    };
    this.s.updateChannel(channel, { queuedMessages: [...queuedMessages, item] });
    if (channel === this.s.activeChannel) {
      this.s.set({ statusLine: `Queued ${queuedMessages.length + 1}/${MAX_QUEUED_MESSAGES}.` });
    }
    return true;
  }

  private forceEnqueueMessage(text: string, channel: ChatChannel, skillName?: string): boolean {
    const normalized = text.trim();
    if (!normalized) return false;
    const chState = this.s.getChannelState(channel);
    const queuedMessages = chState?.queuedMessages ?? (channel === this.s.activeChannel ? this.s.queuedMessages : []);
    const item: QueuedMessage = {
      id: `queue-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      text: normalized,
      ...(skillName ? { skillName } : {}),
    };
    this.s.updateChannel(channel, { queuedMessages: [...queuedMessages, item] });
    return true;
  }

  async steerMessage(text: string, skillName?: string): Promise<boolean> {
    const normalized = text.trim();
    if (!normalized) return false;
    if (!this.s.baseUrl) {
      this.s.set({ statusLine: NOT_READY_STATUS });
      return false;
    }

    // M9: Pin the originating channel before any async boundary so switching
    // between main and side mid-POST never cross-wires transcript or queue state.
    const channel: ChatChannel = this.s.activeChannel;
    if (this.steeringInFlight[channel]) {
      return this.enqueueMessage(normalized, skillName, channel);
    }

    if (!this.activeRequests[channel]) {
      // M7: Do not block the caller for the entire lifetime of the fallback run.
      void this.sendMessage(normalized, skillName, channel);
      return true;
    }

    const baseUrl = this.s.baseUrl;
    const chState = this.s.getChannelState(channel);
    const session = chState?.session ?? null;
    const runId = chState?.recoverableRunId ?? null;
    if (!baseUrl || !session) {
      return this.enqueueMessage(normalized, skillName, channel);
    }

    this.steeringInFlight[channel] = true;
    try {
      const result = await steerSession(baseUrl, session.id, normalized, runId);
      if (result.accepted) {
        const steerId = result.steer_id ?? `st_${Date.now()}`;
        // L2: If steering_applied or steering_deferred already arrived over SSE
        // before the POST response returned, do not re-add it to pendingSteers
        // or re-append a stuck "[Steer queued]" block.
        if (!this.settledSteerIds[channel].has(steerId)) {
          this.pendingSteers[channel].push({ steerId, content: normalized });
          const latestState = this.s.getChannelState(channel);
          if (latestState) {
            this.s.updateChannel(channel, {
              transcript: appendQueuedSteering(latestState.transcript, steerId, normalized),
            });
          }
        }
        if (channel === this.s.activeChannel) {
          this.s.set({
            statusLine:
              result.status === "queued_while_waiting_approval"
                ? "Steer queued; will apply after approval is resolved."
                : "Steer injected; will apply before the next step.",
          });
        }
        return true;
      }

      if (result.status === "no_active_run") {
        // Race window where the run ended right as the user pressed Enter.
        if (!this.activeRequests[channel]) {
          void this.sendMessage(normalized, skillName, channel);
          return true;
        }
        return this.enqueueMessage(normalized, skillName, channel);
      }

      if (result.status === "inbox_full") {
        const queued = this.enqueueMessage(normalized, skillName, channel);
        if (queued && channel === this.s.activeChannel) {
          this.s.set({ statusLine: "Steering inbox full; queued for next turn." });
        }
        return queued;
      }

      return this.enqueueMessage(normalized, skillName, channel);
    } catch (error) {
      const queued = this.enqueueMessage(normalized, skillName, channel);
      if (queued && channel === this.s.activeChannel) {
        this.s.set({ statusLine: `Steer unavailable (${errorMessage(error)}); queued for next turn.` });
      }
      return queued;
    } finally {
      this.steeringInFlight[channel] = false;
    }
  }

  removeQueuedMessage(index: number): QueuedMessage | null {
    const queuedMessages = this.s.queuedMessages;
    const removed = queuedMessages[index];
    if (!removed) return null;

    this.s.set({ queuedMessages: queuedMessages.filter((_item, itemIndex) => itemIndex !== index) });
    return removed;
  }

  removeLatestQueuedMessage(): QueuedMessage | null {
    return this.removeQueuedMessage(this.s.queuedMessages.length - 1);
  }

  cancelRequest(): boolean {
    const channel: ChatChannel = this.s.activeChannel;
    const controller = this.activeRequests[channel];
    if (!controller || controller.signal.aborted) return false;

    controller.abort();
    const pendingApproval = this.s.pendingApproval;
    this.s.interruptTurnForChannel(channel, "cancelled");
    const afterInterrupt = this.s.getChannelState(channel);
    this.s.updateChannel(channel, {
      pendingApproval: null,
      approvalResolving: false,
      busy: false,
      compressing: false,
      runStartedAt: null,
      ...(pendingApproval && afterInterrupt
        ? { transcript: removeApprovalNotice(afterInterrupt.transcript, pendingApproval.approvalId) }
        : {}),
    });

    // M10: Preserve accepted-but-unapplied steers by requeuing them on cancel
    // so Esc behaves consistently with queued follow-up messages.
    const unapplied = this.pendingSteers[channel];
    this.pendingSteers[channel] = [];
    let requeued = 0;
    for (const steer of unapplied) {
      if (this.forceEnqueueMessage(steer.content, channel)) {
        requeued += 1;
      }
    }
    this.s.set({
      statusLine: requeued > 0 ? `Cancelled. Moved ${requeued} pending steer(s) to queue.` : "Cancelled.",
    });
    return true;
  }

  async resolveApproval(approved: boolean): Promise<void> {
    if (!this.s.baseUrl) {
      this.s.set({ statusLine: NOT_READY_STATUS });
      return;
    }
    const pending = this.s.pendingApproval;
    if (!pending) {
      this.s.set({ statusLine: "No approval is waiting." });
      return;
    }
    if (this.s.approvalResolving) return;
    const approvalId = pending.approvalId;
    const baseUrl = this.s.baseUrl;

    this.s.set({
      approvalResolving: true,
      statusLine: approved ? "Allowing the requested action…" : "Denying the requested action…",
    });
    try {
      await resolveRunApproval(baseUrl, pending.runId, approvalId, approved);
      if (this.s.pendingApproval?.approvalId !== approvalId) return;
      this.s.set({
        pendingApproval: null,
        transcript: removeApprovalNotice(this.s.transcript, pending.approvalId),
        statusLine: approved ? "Approval granted. Continuing…" : "Approval denied. Continuing safely…",
      });
    } catch (error) {
      if (this.s.pendingApproval?.approvalId === approvalId) {
        this.s.set({ statusLine: `Approval update failed: ${errorMessage(error)}` });
      }
    } finally {
      if (this.s.pendingApproval?.approvalId === approvalId) this.s.set({ approvalResolving: false });
    }
  }

  async boot(): Promise<void> {
    // /reconnect can be pressed repeatedly; without this each press would spawn
    // another uvicorn, and only the last one stays tracked for cleanup. Say so, or
    // the caller's "Reconnecting…" would sit there for a boot it never started.
    if (this.booting) {
      this.s.set({ statusLine: "Already reconnecting; waiting for the local server." });
      return;
    }
    // Reconnecting on the idle channel must not interrupt a running turn on
    // the other one or lose an approval, a queued message or a pending steer.
    if (
      this.s.inputLocked ||
      this.activeRequests.main ||
      this.activeRequests.side ||
      this.steeringInFlight.main ||
      this.steeringInFlight.side
    ) {
      this.s.set({ statusLine: "Wait for both chats to finish or cancel the running task before reconnecting." });
      return;
    }
    this.booting = true;
    suspendApiRequests();
    this.undoPreview = null;
    this.s.set({
      baseUrl: "",
      agent: null,
      welcomeNotice: null,
      statusLine: this.s.mode === "boot" ? "Booting Smith…" : "Reconnecting…",
    });
    try {
      const server = await ensureLocalServer();
      resumeApiRequests();
      this.serverNote = server.note;
      this.s.set({
        statusLine: server.note ?? (server.started ? "Local server started." : "Connected to local server."),
      });

      const config = await getLlmConfig(server.baseUrl);
      this.s.set({ config });
      if (!config.configured) {
        const setupDraft = createSetupDraft(config);
        this.s.set({
          baseUrl: server.baseUrl,
          welcomeNotice: server.note ? { text: server.note, tone: "error" } : null,
          chatDraft: this.s.inputValue,
          mode: "setup",
          setupFlow: "initial",
          setupDraft,
          setupIndex: 0,
          inputValue: fieldValue(setupDraft, setupFieldAt(0, "initial")),
          statusLine: config.effective?.missing.length
            ? `Complete the missing settings · ${config.effective.missing.join(", ")}`
            : "Run the initial setup to wake Smith up.",
        });
        return;
      }

      await this.hydrateShell(server.baseUrl);
    } catch (error) {
      suspendApiRequests();
      const message = errorMessage(error);
      this.s.set({
        baseUrl: "",
        agent: null,
        mode: "chat",
        panel: "welcome",
        statusLine: `Boot failed: ${message}`,
        // Without a baseUrl every other command dead-ends, so name the way back out.
        welcomeNotice: { text: `${message}\nFix the problem, then press Ctrl+R or run /reconnect.`, tone: "error" },
      });
    } finally {
      this.booting = false;
    }
  }

  async hydrateShell(baseUrl: string): Promise<void> {
    const config = this.s.config;
    if (!config) throw new Error("LLM configuration is unavailable.");

    const agent = await ensureAgentProfile(baseUrl);
    const warnings: string[] = [];
    const [sessions, skills, recent] = await Promise.all([
      listSessions(baseUrl).catch((error: unknown) => {
        warnings.push(`Sessions unavailable: ${errorMessage(error)}`);
        return [];
      }),
      listSkills(baseUrl).catch((error: unknown) => {
        warnings.push(`Skills unavailable: ${errorMessage(error)}`);
        return [];
      }),
      listProjectRuns(baseUrl, undefined, 1).catch(() => null),
    ]);

    this.s.set({ projectRuns: recent, projectRunIndex: 0, projectRunsError: null });
    this.s.hydrate({
      baseUrl,
      agent,
      sessions,
      skills,
      mcpServers: this.s.mcpServers,
      config,
      notices: this.serverNote ? [this.serverNote, ...warnings] : warnings,
    });
  }

  async saveConfig(input: LlmConfigInput): Promise<void> {
    const { baseUrl } = this.s;
    this.s.set({ busy: true, inputLocked: true, statusLine: "Saving configuration…" });
    try {
      const saved = await setLlmConfig(baseUrl, input);
      this.s.set({ config: saved });
      if (!saved.configured) {
        this.s.set({
          mode: "setup",
          setupIndex: 0,
          inputValue: fieldValue(this.s.setupDraft, setupFieldAt(0, this.s.setupFlow)),
          statusLine: saved.effective?.missing.length
            ? `Missing or invalid: ${saved.effective.missing.join(", ")}. For private models run smith endpoint add.`
            : "Interactive LLM route still needs an API key, base URL, and model.",
        });
        return;
      }
      await this.hydrateShell(baseUrl);
    } catch (error) {
      this.s.set({ statusLine: `Save failed: ${errorMessage(error)}` });
    } finally {
      this.s.set({ busy: false, inputLocked: false });
    }
  }

  async refreshSkills(): Promise<void> {
    const { baseUrl, agent } = this.s;
    if (baseUrl && agent) this.s.set({ skills: await listSkills(baseUrl) });
  }

  async setSkillEnabled(skillName: string, enabled: boolean): Promise<void> {
    const { baseUrl } = this.s;
    if (!baseUrl) return;

    this.s.set({ inputLocked: true, statusLine: `${enabled ? "Enabling" : "Disabling"} ${skillName}…` });
    try {
      const updated = await setSkillEnabled(baseUrl, skillName, enabled);
      const state = this.s;
      const isEnabled = updated.enabled !== false;
      state.set({
        skills: state.skills.map((skill) => (skill.name === updated.name ? updated : skill)),
        pendingSkill: !isEnabled && state.pendingSkill?.name === updated.name ? null : state.pendingSkill,
        statusLine: `${isEnabled ? "Enabled" : "Disabled"}: ${updated.name}`,
      });
    } catch (error) {
      this.s.set({ statusLine: `Skill update failed: ${errorMessage(error)}` });
    } finally {
      this.s.set({ inputLocked: false });
    }
  }

  async refreshMcpServers(): Promise<void> {
    const { baseUrl, agent } = this.s;
    if (!baseUrl || !agent) return;
    if (this.s.inputLocked) return;
    this.s.set({ inputLocked: true, statusLine: "Loading MCP servers…" });
    try {
      this.s.set({ mcpServers: await listMcpServers(baseUrl) });
    } catch (error) {
      this.s.pushSystemLine(`MCP unavailable: ${errorMessage(error)}`, "error");
    } finally {
      this.s.set({ inputLocked: false });
    }
  }

  async initializeProject(workingDir: string) {
    const { baseUrl } = this.s;
    if (!baseUrl) throw new Error("Shell is not ready yet.");
    return initializeProjectInstructions(baseUrl, workingDir);
  }

  async runDoctor(workingDir?: string): Promise<void> {
    const { baseUrl } = this.s;
    if (!baseUrl) {
      this.s.set({ panel: "chat", statusLine: NOT_READY_STATUS });
      return;
    }
    if (this.s.inputLocked) return;
    this.s.set({ inputLocked: true, statusLine: "Running sandbox diagnostics…" });
    try {
      const report = await runDoctorProbe(baseUrl, workingDir);
      const { formatDoctorReport } = await import("./doctor.js");
      this.s.pushSystemLine(formatDoctorReport(report), report.ok ? "info" : "error");
      this.s.set({
        panel: "chat",
        statusLine: report.ok
          ? `Doctor OK (${report.sandbox_backend}, ${report.duration_ms}ms).`
          : `Doctor found issues (${report.sandbox_backend}).`,
      });
    } catch (error) {
      this.s.pushSystemLine(`Doctor failed: ${errorMessage(error)}`, "error");
      this.s.set({ panel: "chat", statusLine: "Doctor failed." });
    } finally {
      this.s.set({ inputLocked: false });
    }
  }

  async openTokenStats(): Promise<void> {
    const { baseUrl } = this.s;
    if (!baseUrl) {
      // Land on chat rather than the caller's panel: Tab cycles through here, and
      // staying put would make the key look dead. Name the way out, or the panel
      // just vanishes with no hint why.
      this.s.set({ panel: "chat", statusLine: NOT_READY_STATUS });
      return;
    }
    const requestId = ++this.tokenStatsRequestId;
    this.s.set({ panel: "tokens", tokenStats: null, statusLine: "Loading token statistics…" });
    try {
      const tokenStats = await getTokenStats(baseUrl);
      if (requestId !== this.tokenStatsRequestId || this.s.panel !== "tokens") return;
      this.s.set({ tokenStats, panel: "tokens", statusLine: "Token statistics ready." });
    } catch (error) {
      if (requestId !== this.tokenStatsRequestId || this.s.panel !== "tokens") return;
      this.s.pushSystemLine(`Token statistics unavailable: ${errorMessage(error)}`, "error");
      this.s.set({ panel: "chat", statusLine: "Token statistics unavailable." });
    }
  }

  async openRunExplorer(): Promise<void> {
    const { baseUrl } = this.s;
    if (!baseUrl) {
      this.s.set({ panel: "chat", statusLine: NOT_READY_STATUS });
      return;
    }
    const requestId = ++this.observabilityRequestId;
    this.s.set({
      panel: "runs",
      runView: "project",
      projectRuns: null,
      projectRunIndex: 0,
      projectRunsError: null,
      observabilityRuns: null,
      observabilityHealth: null,
      observabilityIncidents: null,
      statusLine: "Loading project tasks…",
    });
    const [project, runs, health, incidents] = await Promise.allSettled([
      listProjectRuns(baseUrl, undefined, 50),
      listObservabilityRuns(baseUrl),
      getObservabilityHealth(baseUrl),
      listRunIncidents(baseUrl),
    ]);
    if (requestId !== this.observabilityRequestId || this.s.panel !== "runs") return;
    const local = project.status === "fulfilled" ? project.value : [];
    const next = local.findIndex((item) => item.resumable);
    this.s.set({
      projectRuns: local,
      projectRunIndex: Math.max(0, next),
      projectRunsError: project.status === "rejected" ? errorMessage(project.reason) : null,
      observabilityRuns: runs.status === "fulfilled" ? runs.value : [],
      observabilityHealth: health.status === "fulfilled" ? health.value : null,
      observabilityIncidents: incidents.status === "fulfilled" ? incidents.value : null,
      statusLine: `${local.length} project task(s).`,
    });
  }

  async openProjectRun(item: ProjectRun, action: "changes" | "resume" | "undo" | "trace"): Promise<void> {
    this.s.set({ panel: "chat" });
    if (this.s.activeChannel !== "main" || this.s.busy || this.s.inputLocked || this.s.compressing) {
      this.s.set({ statusLine: "Return to an idle main chat to inspect or resume a task." });
      return;
    }
    this.undoPreview = null;
    if (action === "trace") return this.showTrace(item.run_id);
    if (action === "resume") {
      if (!item.resumable) {
        this.s.set({ statusLine: item.resume_blocked || "This task cannot be resumed." });
        return;
      }
      return this.resumeRun(item.run_id, item.session_id);
    }
    this.s.set({ inputLocked: true, statusLine: "Checking project files…" });
    try {
      if (action === "changes") {
        const changes = await getRunChanges(this.s.baseUrl, item.run_id);
        this.s.pushSystemLine(describeChanges(changes));
        this.s.set({ statusLine: "Read-only comparison. Use /runs to preview an undo." });
        return;
      }
      const run = await getRun(this.s.baseUrl, item.run_id);
      if (run.session_id !== item.session_id || run.run_id !== item.run_id)
        throw new Error("Task no longer matches its session.");
    } catch (error) {
      this.s.set({ statusLine: `Task unavailable · ${errorMessage(error)}` });
      return;
    } finally {
      this.s.set({ inputLocked: false });
    }
    return this.rewindCurrentSession(item.run_id, item.session_id);
  }

  async showTrace(requestedRunId?: string): Promise<void> {
    const { baseUrl, currentSession } = this.s;
    if (!baseUrl) {
      this.s.set({ statusLine: NOT_READY_STATUS });
      return;
    }
    this.s.set({ statusLine: "Loading run trace…" });
    try {
      const runs = requestedRunId ? [] : await listObservabilityRuns(baseUrl, 20);
      const runId =
        requestedRunId ?? runs.find((run) => run.session_id === currentSession?.id)?.run_id ?? runs[0]?.run_id;
      if (!runId) {
        this.s.set({ statusLine: "No recorded runs yet." });
        return;
      }
      const [diagnosisResult, proposalResult] = await Promise.allSettled([
        getRunDiagnosis(baseUrl, runId),
        getRunImprovementProposal(baseUrl, runId),
      ]);
      if (diagnosisResult.status === "rejected") throw diagnosisResult.reason;
      const diagnosis = diagnosisResult.value;
      const proposal = proposalResult.status === "fulfilled" ? proposalResult.value : null;
      this.s.pushSystemLine(formatTraceStatus(diagnosis, proposal));
      this.s.set({ panel: "chat", statusLine: `Trace for ${runId.slice(0, 10)}.` });
    } catch (error) {
      this.s.pushSystemLine(`Trace unavailable: ${errorMessage(error)}`, "error");
      this.s.set({ statusLine: "Trace unavailable." });
    }
  }

  async selectModel(modelProfile: string | null): Promise<void> {
    const { baseUrl, config, currentSession } = this.s;
    if (modelProfile !== null && !config?.models?.[modelProfile]) {
      this.s.set({ statusLine: `Unknown model profile: ${modelProfile}` });
      return;
    }
    if (this.s.inputLocked || this.s.compressing) return;
    if (!currentSession) {
      this.s.set({
        selectedModelProfile: modelProfile,
        statusLine: modelProfile ? `Model selected: ${modelProfile}.` : "Default model selected.",
      });
      return;
    }

    this.s.set({ inputLocked: true, statusLine: "Updating the session model…" });
    try {
      const session = await updateSessionModel(baseUrl, currentSession.id, modelProfile);
      this.s.set({
        selectedModelProfile: modelProfile,
        ...(session ? { currentSession: session } : {}),
        statusLine: modelProfile ? `Model selected: ${modelProfile}.` : "Default model selected.",
      });
    } catch (error) {
      this.s.set({ statusLine: `Model selection failed: ${errorMessage(error)}` });
    } finally {
      this.s.set({ inputLocked: false });
    }
  }

  async openModelPicker(): Promise<void> {
    const { baseUrl, config } = this.s;
    if (!config?.configured) {
      this.s.set({ statusLine: "Configure the default relay before loading models." });
      return;
    }
    if (this.s.inputLocked || this.s.compressing) return;

    this.s.set({ busy: true, inputLocked: true, statusLine: "Loading models from the relay…" });
    try {
      const catalog = await listRelayModels(baseUrl);
      if (catalog.models.length === 0) {
        this.s.set({ statusLine: "The relay returned no models. Use /model add <model-id> [profile]." });
        return;
      }
      this.s.set({
        modelPicker: createModelPicker(catalog.models),
        inputValue: "",
        statusLine: `${catalog.models.length} relay model(s). Choose one and press Enter.`,
      });
    } catch (error) {
      this.s.set({ statusLine: `Model discovery failed: ${errorMessage(error)}` });
    } finally {
      this.s.set({ busy: false, inputLocked: false });
    }
  }

  async applyDiscoveredModel(model: string, target: ModelPickerTarget): Promise<void> {
    const { baseUrl, config } = this.s;
    const modelId = model.trim();
    if (!config?.configured || !modelId) {
      this.s.set({ statusLine: "The selected model is unavailable." });
      return;
    }
    if (this.s.inputLocked || this.s.compressing) return;

    this.s.set({ busy: true, inputLocked: true, statusLine: "Updating model configuration…" });
    try {
      const saved = await setLlmConfig(
        baseUrl,
        target === "primary" ? { model: modelId } : { routes: { gate: { model: modelId } } },
      );
      this.s.set({
        config: saved,
        modelPicker: null,
        statusLine:
          target === "primary" ? `Primary model updated to ${modelId}.` : `Review model updated to ${modelId}.`,
      });
    } catch (error) {
      this.s.set({ statusLine: `Model configuration failed: ${errorMessage(error)}` });
    } finally {
      this.s.set({ busy: false, inputLocked: false });
    }
  }

  async addModelProfile(model: string, profileName = model): Promise<void> {
    const { baseUrl, config } = this.s;
    const modelId = model.trim();
    const name = profileName.trim();
    if (!config?.configured) {
      this.s.set({ statusLine: "Configure the default relay before adding models." });
      return;
    }
    if (!modelId || !name) {
      this.s.set({ statusLine: "Model ID and profile name are required." });
      return;
    }
    if (name === "default" || name === "base") {
      this.s.set({ statusLine: `Profile name ${name} is reserved.` });
      return;
    }

    this.s.set({ busy: true, inputLocked: true, statusLine: `Adding model profile ${name}…` });
    try {
      const saved = await setLlmConfig(baseUrl, {
        models: { [name]: { model: modelId } },
      });
      const action = config.models[name] ? "Updated" : "Added";
      this.s.set({
        config: saved,
        statusLine: `${action} ${name} (${modelId}). It reuses the default relay; switch with /model ${name}.`,
      });
    } catch (error) {
      this.s.set({ statusLine: `Model add failed: ${errorMessage(error)}` });
    } finally {
      this.s.set({ busy: false, inputLocked: false });
    }
  }

  async compressCurrentSession(): Promise<void> {
    if (this.s.activeChannel === "side") {
      this.s.set({ statusLine: "Unavailable in side chat. Type /back to return to main, or /promote first." });
      return;
    }
    const { baseUrl, currentSession, busy } = this.s;
    if (busy) {
      this.s.set({ statusLine: "Wait for the current task to finish before compressing." });
      return;
    }
    if (!currentSession) {
      this.s.set({ statusLine: "No active session to compress." });
      return;
    }
    const controller = new AbortController();
    this.activeRequest = controller;
    this.s.set({ busy: true, compressing: true, panel: "chat", statusLine: "Automatically compressing context" });
    try {
      const result = await compressSession(baseUrl, currentSession.id, controller.signal);
      this.s.pushSystemLine(`Context compressed: ${result.message_count} messages summarized.`);
      this.s.set({ statusLine: "Context compressed. The next request will use the saved summary." });
    } catch (error) {
      if (controller.signal.aborted) return;
      this.s.pushSystemLine(`Context compression failed: ${errorMessage(error)}`, "error");
      this.s.set({ statusLine: "Context compression failed." });
    } finally {
      this.finishRequest(controller);
    }
  }

  async listSessionCheckpoints(): Promise<void> {
    if (this.s.activeChannel === "side") {
      this.s.set({ statusLine: "Unavailable in side chat. Type /back to return to main first." });
      return;
    }
    const { baseUrl, currentSession } = this.s;
    if (!currentSession) {
      this.s.set({ statusLine: "No active session." });
      return;
    }
    try {
      const checkpoints = await listCheckpoints(baseUrl, currentSession.id);
      if (checkpoints.length === 0) {
        this.s.pushSystemLine("No file checkpoints recorded for this session.");
        this.s.set({ panel: "chat", statusLine: "No checkpoints." });
        return;
      }
      const lines = checkpoints.map(
        (cp) => `- \`${cp.run_id}\` (${cp.file_count} file${cp.file_count === 1 ? "" : "s"}, ${cp.created_at})`,
      );
      this.s.pushSystemLine(
        `File checkpoints (newest first):\n${lines.join("\n")}\nRun \`/undo\` or \`/undo <run-id>\` to preview.`,
      );
      this.s.set({ panel: "chat", statusLine: `${checkpoints.length} checkpoint(s) available.` });
    } catch (error) {
      this.s.pushSystemLine(`Failed to list checkpoints: ${errorMessage(error)}`, "error");
      this.s.set({ statusLine: "Failed to list checkpoints." });
    }
  }

  async rewindCurrentSession(runId?: string, targetSessionId?: string): Promise<void> {
    const { baseUrl, currentSession, busy, inputLocked, activeChannel } = this.s;
    if (busy || inputLocked || activeChannel === "side") {
      this.s.set({ statusLine: "Return to an idle main chat to preview changes." });
      return;
    }
    const sessionId = targetSessionId ?? currentSession?.id;
    if (!sessionId) {
      this.s.set({ statusLine: "No active session. Select a run with /runs." });
      return;
    }
    this.undoPreview = null;
    this.s.set({ inputLocked: true });
    try {
      const preview = await previewRewind(baseUrl, sessionId, runId);
      if (!preview.run_id || !preview.preview_token || !preview.files.length) {
        this.s.set({ panel: "chat", statusLine: "No matching file checkpoint." });
        return;
      }
      this.undoPreview = { sessionId, origin: currentSession?.id, cwd: projectCwd(), preview };
      this.s.pushSystemLine(describePreview(preview));
      this.s.set({ panel: "chat", statusLine: "Preview only. No files changed." });
    } catch (error) {
      this.s.pushSystemLine(`Preview failed · ${errorMessage(error)}`, "error");
      this.s.set({ panel: "chat", statusLine: "Could not preview changes." });
    } finally {
      this.s.set({ inputLocked: false });
    }
  }

  async applyRewind(confirmLegacy = false): Promise<void> {
    const pending = this.undoPreview;
    const { currentSession, activeChannel, baseUrl, busy, inputLocked } = this.s;
    if (activeChannel !== "main" || busy || inputLocked) {
      this.s.set({ statusLine: "Return to an idle main chat before undoing changes." });
      return;
    }
    if (
      !pending?.preview.run_id ||
      !pending.preview.preview_token ||
      pending.origin !== currentSession?.id ||
      pending.cwd !== projectCwd()
    ) {
      this.s.set({ statusLine: "Preview the checkpoint first with /undo." });
      return;
    }
    this.undoPreview = null;
    this.s.set({ inputLocked: true });
    try {
      const result = await rewindSession(
        baseUrl,
        pending.sessionId,
        pending.preview.run_id,
        pending.preview.preview_token,
        confirmLegacy,
      );
      const { summary, details } = describeRewind(result);
      this.s.pushSystemLine(details, result.rewound ? undefined : "error");
      this.s.set({ panel: "chat", statusLine: summary });
    } catch (error) {
      this.s.pushSystemLine(`Rewind failed · ${errorMessage(error)}`, "error");
      this.s.set({ statusLine: "Rewind failed. Preview again with /undo." });
    } finally {
      this.s.set({ inputLocked: false });
    }
  }

  startNewSession(): boolean {
    if (this.s.activeChannel === "side") {
      this.s.set({ statusLine: "Unavailable in side chat. Type /back to return to main, or /side close." });
      return false;
    }
    if ((this.activeRequest && !this.activeRequest.signal.aborted) || this.s.compressing || this.s.inputLocked) {
      this.s.set({ statusLine: "Cancel the current task before starting a new session." });
      return false;
    }

    this.undoPreview = null;
    clearTerminal();
    this.s.startFreshSession();
    return true;
  }

  reloadContext(): boolean {
    // PromptAssembler reads context files for each new run. A fresh session makes
    // the reload boundary explicit while preserving the old session in history.
    return this.startNewSession();
  }

  async clearCurrentSession(): Promise<boolean> {
    if (this.s.activeChannel === "side") {
      this.s.set({ statusLine: "Unavailable in side chat. Use /side close to discard it, or /back first." });
      return false;
    }
    if ((this.activeRequest && !this.activeRequest.signal.aborted) || this.s.compressing || this.s.inputLocked) {
      this.s.set({ statusLine: "Cancel the current task before clearing the session." });
      return false;
    }

    const { baseUrl, currentSession } = this.s;
    this.undoPreview = null;
    if (!currentSession) {
      clearTerminal();
      this.s.startFreshSession();
      return true;
    }

    this.s.set({ inputLocked: true, statusLine: "Clearing current session…" });
    try {
      await deleteSession(baseUrl, currentSession.id);
      this.s.set({ sessions: this.s.sessions.filter((session) => session.id !== currentSession.id) });
    } catch (error) {
      this.s.pushSystemLine(`Session deletion failed: ${errorMessage(error)}`, "error");
      this.s.set({ statusLine: "Session was not cleared because deletion failed." });
      return false;
    } finally {
      this.s.set({ inputLocked: false });
    }

    clearTerminal();
    this.s.startFreshSession();
    return true;
  }

  async resumeSession(session: Session): Promise<void> {
    if (this.s.activeChannel === "side") {
      this.s.set({ statusLine: "Unavailable in side chat. Type /back to return to main before resuming a session." });
      return;
    }
    if ((this.activeRequest && !this.activeRequest.signal.aborted) || this.s.compressing || this.s.inputLocked) {
      this.s.set({ statusLine: "Finish the current shell operation before resuming a session." });
      return;
    }
    await this.loadSession(session);
  }

  private async loadSession(session: Session): Promise<boolean> {
    this.pendingPlan = null;
    const { baseUrl } = this.s;
    this.s.set({ inputLocked: true, statusLine: `Loading ${session.id}…` });
    try {
      const messages = await listMessages(baseUrl, session.id);
      const transcript = limitTranscript(restoreTranscript(messages), TRANSCRIPT_LIMIT);
      this.undoPreview = null;
      clearTerminal();
      this.s.set({
        currentSession: session,
        recoverableRunId: null,
        pendingApproval: null,
        approvalResolving: false,
        selectedModelProfile: session.model_profile ?? null,
        approvalMode: "default",
        modeProfiles: {},
        transcript,
        transcriptEpoch: this.s.transcriptEpoch + 1,
        turnCount: transcript.filter((entry) => entry.kind === "turn").length,
        toolActivity: createToolActivity(),
        turnTokenUsage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
        tokenUsage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
        contextUsage: {
          context_tokens: 0,
          context_window: CONTEXT_DISPLAY_WINDOW,
          context_percent: 0,
          estimated: true,
        },
        queuedMessages: [],
        panel: "chat",
        statusLine: `Resumed ${session.id} (${messages.length} messages).`,
      });
      return true;
    } catch (error) {
      const message = errorMessage(error);
      if (/HTTP 404\b/.test(message)) {
        this.s.set({ sessions: this.s.sessions.filter((item) => item.id !== session.id) });
      }
      this.s.pushSystemLine(`Could not resume ${session.id}: ${message}`, "error");
      this.s.set({ statusLine: "Resume failed. The current session was kept." });
      return false;
    } finally {
      this.s.set({ inputLocked: false });
    }
  }

  async resumeRun(requestedRunId?: string, expectedSessionId?: string): Promise<void> {
    if (this.s.activeChannel === "side") {
      this.s.set({ statusLine: "Unavailable in side chat. Type /back to return to main before recovering a run." });
      return;
    }
    if ((this.activeRequest && !this.activeRequest.signal.aborted) || this.s.compressing || this.s.inputLocked) {
      this.s.set({ statusLine: "Finish the current shell operation before recovering a run." });
      return;
    }
    if (!this.s.baseUrl) {
      this.s.set({ statusLine: "No recoverable run is known. Use /resume run <run-id>." });
      return;
    }
    const target = await this.prepareRunRecovery(requestedRunId, expectedSessionId);
    if (!target) return;

    const controller = this.startRequest();
    try {
      await this.streamResumedRun(this.s.baseUrl, target.runId, target.session.id, controller.signal);
      if (controller.signal.aborted) return;
      this.s.closeTurn();
      await this.refreshSessions(this.s.baseUrl, target.session, false, controller.signal);
    } catch (error) {
      if (!controller.signal.aborted) this.reportRequestError(error);
    } finally {
      this.finishRequest(controller);
    }
  }

  private async latestRecoveryTarget(expected?: string): Promise<ProjectRun | null> {
    const [latest] = await listProjectRuns(this.s.baseUrl, expected, 1);
    // Do not silently skip a completed task and start an older session.
    if (!latest?.resumable || (expected && latest.session_id !== expected)) {
      this.s.set({ statusLine: latest?.resume_blocked || "No recoverable task here. Use /runs to choose a task." });
      return null;
    }
    return latest;
  }

  private async prepareRunRecovery(
    requested?: string,
    selectedSession?: string,
  ): Promise<{ session: Session; runId: string } | null> {
    this.s.set({ inputLocked: true, statusLine: "Checking the original task…" });
    let runId = requested ?? this.s.recoverableRunId;
    let expected = requested ? selectedSession : this.s.currentSession?.id;
    try {
      if (!runId) {
        const latest = await this.latestRecoveryTarget(expected);
        if (!latest) return null;
        runId = latest.run_id;
        expected = latest.session_id;
      }
      const run = await getRun(this.s.baseUrl, runId);
      if (expected && run.session_id !== expected) {
        this.s.set({
          statusLine: "Recovery target belongs to another session. Use /runs to choose it.",
          recoverableRunId: null,
        });
        return null;
      }
      if (!this.isResumableRun(run)) return null;
      const session = await this.sessionForRun(run, run.run_id);
      if (!session) return null;
      if (this.s.currentSession?.id !== session.id && !(await this.loadSession(session))) return null;
      this.restoreRunMode(run);
      return { session, runId: run.run_id };
    } catch (error) {
      this.s.pushSystemLine(`Could not recover ${runId || "project task"}: ${errorMessage(error)}`, "error");
      this.s.set({ statusLine: "Run recovery failed. The current session was kept." });
      return null;
    } finally {
      this.s.set({ inputLocked: false });
    }
  }

  private restoreRunMode(run: RunState): void {
    this.pendingPlan = null;
    const mode = run.approval_mode ?? "default";
    if (mode !== "default") {
      this.s.set({
        approvalMode: mode,
        modeProfiles: { ...this.s.modeProfiles, [mode]: run.mode_profile ?? undefined },
      });
    }
  }

  private isResumableRun(run: RunState): boolean {
    const mode = run.approval_mode ?? "default";
    if (mode !== this.s.approvalMode) {
      this.s.set({ statusLine: `Before resuming, switch explicitly with /mode ${sanitizeTerminalText(mode)}.` });
      return false;
    }
    if (run.resume_blocked) {
      this.s.set({ statusLine: run.resume_blocked });
      return false;
    }
    if (!run.session_id) {
      this.s.set({ statusLine: `Run ${run.run_id} is missing its session and cannot be recovered.` });
      return false;
    }
    if (new Set(["cancelled", "failed", "incomplete"]).has(run.status)) return true;

    this.s.set({ statusLine: `Run ${run.run_id} cannot be recovered from ${run.status}.` });
    return false;
  }

  private async sessionForRun(run: RunState, runId: string): Promise<Session | null> {
    const sessionId = run.session_id;
    if (!sessionId) return null;

    let session = this.s.sessions.find((candidate) => candidate.id === sessionId);
    if (!session) {
      const sessions = await listSessions(this.s.baseUrl);
      this.s.set({ sessions });
      session = sessions.find((candidate) => candidate.id === sessionId);
    }
    if (session) return session;

    this.s.set({ statusLine: `Run ${runId} refers to a session that is no longer available.` });
    return null;
  }

  async openSideChat(question?: string): Promise<boolean> {
    const { baseUrl, agent, activeChannel, backgroundChannel, currentSession } = this.s;
    if (!baseUrl || !agent) {
      this.s.set({ statusLine: NOT_READY_STATUS });
      return false;
    }

    if (activeChannel === "side") {
      if (question?.trim()) {
        return this.sendMessage(question.trim(), undefined, "side");
      }
      this.s.set({ statusLine: "Already in side chat. Type /back or Ctrl+\\ to return." });
      return true;
    }

    if (backgroundChannel?.session) {
      clearTerminal();
      this.s.switchChannel("side");
      if (question?.trim()) {
        return this.sendMessage(question.trim(), undefined, "side");
      }
      return true;
    }

    try {
      const sideSession = await createSideSession(baseUrl, currentSession?.id ?? null, {
        title: question?.trim().split(/\n+/)[0]?.slice(0, 40) || "Side chat",
        reuseExisting: true,
      });
      clearTerminal();
      this.s.switchChannel("side", createEmptyChannelState(sideSession));
      if (question?.trim()) {
        return this.sendMessage(question.trim(), undefined, "side");
      }
      return true;
    } catch (error) {
      this.s.set({ statusLine: `Could not open side chat: ${errorMessage(error)}` });
      return false;
    }
  }

  switchBackToMain(): boolean {
    if (this.s.activeChannel !== "side") {
      this.s.set({ statusLine: "Already in main conversation." });
      return false;
    }
    clearTerminal();
    this.s.switchChannel("main");
    return true;
  }

  async closeSideChat(): Promise<boolean> {
    const sideState = this.s.getChannelState("side");
    const sideController = this.activeRequests.side;
    if (sideController && !sideController.signal.aborted) {
      sideController.abort();
      this.activeRequests.side = null;
    }

    const sideSession = sideState?.session;
    if (sideSession && sideSession.session_kind === "side" && this.s.baseUrl) {
      try {
        await deleteSession(this.s.baseUrl, sideSession.id, { expectedKind: "side" });
      } catch {
        // Best-effort server cleanup
      }
    }
    clearTerminal();
    this.s.closeSideChannel();
    return true;
  }

  async promoteSideChat(title?: string): Promise<boolean> {
    const { baseUrl } = this.s;
    const sideState = this.s.getChannelState("side");
    const sideSession = sideState?.session;
    if (!baseUrl || !sideSession) {
      this.s.set({ statusLine: "No active side chat to promote. Open one with /side first." });
      return false;
    }
    if (this.activeRequests.side && !this.activeRequests.side.signal.aborted) {
      this.s.set({ statusLine: "Wait for the side chat reply to finish before promoting." });
      return false;
    }
    if (this.activeRequests.main && !this.activeRequests.main.signal.aborted) {
      this.s.set({ statusLine: "Wait for or cancel the running main task before promoting side chat to main." });
      return false;
    }

    try {
      const promoted = await promoteSideSession(baseUrl, sideSession.id, {
        title: title?.trim() || undefined,
        keepParentContext: true,
      });
      clearTerminal();
      this.s.promoteSideToMain(promoted);
      try {
        const sessions = await listSessions(baseUrl);
        this.s.set({ sessions });
      } catch {
        // Best-effort refresh
      }
      return true;
    } catch (error) {
      this.s.set({ statusLine: `Promote failed: ${errorMessage(error)}` });
      return false;
    }
  }

  async approvePlan(): Promise<void> {
    const plan = this.pendingPlan;
    if (
      !plan ||
      this.s.approvalMode !== "plan" ||
      this.s.activeChannel !== "main" ||
      this.s.currentSession?.id !== plan.sessionId ||
      this.activeRequests.main ||
      this.s.inputLocked ||
      this.s.compressing ||
      this.s.queuedMessages.length ||
      this.s.pendingApproval
    ) {
      this.s.set({ statusLine: "No current, completed plan to approve in this session." });
      return;
    }
    this.s.set({ approvalMode: "default" });
    await this.sendMessage(
      "I approve the preceding plan. Implement it with normal tool approvals.",
      undefined,
      "main",
      plan.replyId,
    );
  }

  async sendMessage(
    text: string,
    skillName?: string,
    targetChannel?: ChatChannel,
    approvedPlanId?: string,
  ): Promise<boolean> {
    const channel: ChatChannel = targetChannel ?? this.s.activeChannel;
    const channelState = this.s.getChannelState(channel);
    if (this.s.inputLocked || channelState?.compressing) {
      this.s.set({ statusLine: "Wait for the current shell operation to finish." });
      return false;
    }
    if (this.activeRequests[channel]) return this.enqueueMessage(text, skillName, channel);

    const ready = this.getReadySession(channel);
    if (!ready) return false;
    if (channel === "main") this.pendingPlan = null;

    const controller = this.startRequest(channel);
    try {
      this.s.pushTurnForChannel(channel, text);
      const session = await this.getOrCreateSession(
        ready.baseUrl,
        ready.currentSession,
        text,
        controller.signal,
        channel,
      );
      if (controller.signal.aborted) return true;
      await this.streamResponse(ready.baseUrl, session, text, skillName, controller.signal, channel, approvedPlanId);
      if (controller.signal.aborted) return true;
      this.s.closeTurnForChannel(channel);
      if (channel === "main") {
        await this.refreshSessions(ready.baseUrl, session, ready.currentSession === null, controller.signal);
      }
    } catch (error) {
      if (!controller.signal.aborted) this.reportRequestError(error, channel);
    } finally {
      this.finishRequest(controller, channel);
    }
    return true;
  }

  private getReadySession(
    channel: ChatChannel = this.s.activeChannel,
  ): { baseUrl: string; currentSession: Session | null } | null {
    const { baseUrl, agent } = this.s;
    const currentSession = this.s.getChannelState(channel)?.session ?? null;
    if (baseUrl && agent) return { baseUrl, currentSession };

    this.s.set({ statusLine: NOT_READY_STATUS });
    return null;
  }

  private startRequest(channel: ChatChannel = this.s.activeChannel): AbortController {
    this.undoPreview = null;
    const controller = new AbortController();
    this.activeRequests[channel] = controller;
    this.pendingSteers[channel] = [];
    this.settledSteerIds[channel].clear();
    this.s.updateChannel(channel, {
      busy: true,
      compressing: false,
      runStartedAt: Date.now(),
    });
    if (channel === this.s.activeChannel) {
      this.s.set({ panel: "chat", statusLine: "Processing…" });
    }
    return controller;
  }

  private finishRequest(controller: AbortController, channel: ChatChannel = this.s.activeChannel): void {
    if (this.activeRequests[channel] !== controller) return;

    this.activeRequests[channel] = null;
    this.pendingSteers[channel] = [];
    this.settledSteerIds[channel].clear();
    const next = this.takeQueuedMessage(channel);
    if (next) {
      this.s.updateChannel(channel, { pendingApproval: null, approvalResolving: false });
      void this.sendMessage(next.text, next.skillName, channel).then((accepted) => {
        if (accepted) return;
        const currentQueue = this.s.getChannelState(channel)?.queuedMessages ?? [];
        this.s.updateChannel(channel, { queuedMessages: [next, ...currentQueue] });
        if (!this.activeRequests[channel]) this.goIdle(channel);
      });
      return;
    }
    this.goIdle(channel);
  }

  private goIdle(channel: ChatChannel = this.s.activeChannel): void {
    this.s.updateChannel(channel, {
      pendingApproval: null,
      approvalResolving: false,
      busy: false,
      compressing: false,
      runStartedAt: null,
    });
  }

  private takeQueuedMessage(channel: ChatChannel = this.s.activeChannel): QueuedMessage | null {
    const chState = this.s.getChannelState(channel);
    const next = chState?.queuedMessages[0];
    if (!next) return null;

    this.s.updateChannel(channel, { queuedMessages: chState.queuedMessages.slice(1) });
    return next;
  }

  private async getOrCreateSession(
    baseUrl: string,
    currentSession: Session | null,
    text: string,
    signal: AbortSignal,
    channel: ChatChannel = this.s.activeChannel,
  ): Promise<Session> {
    if (currentSession) return currentSession;

    const title = text.trim().split(/\n+/)[0]?.slice(0, 40) || "Smith Session";
    const session =
      channel === "side"
        ? await createSideSession(baseUrl, this.s.getChannelState("main")?.session?.id ?? null, { title, signal })
        : await createSession(baseUrl, title, this.s.selectedModelProfile, { signal });
    if (signal.aborted) {
      try {
        await deleteSession(baseUrl, session.id);
      } catch (error) {
        this.s.pushSystemLineForChannel(
          channel,
          `Cancelled before the first reply; an empty session may remain on the server (${errorMessage(error)}).`,
          "error",
        );
      }
      throw signal.reason ?? new DOMException("The request was aborted.", "AbortError");
    }
    this.s.updateChannel(channel, { session });
    return session;
  }

  private async streamResponse(
    baseUrl: string,
    session: Session,
    text: string,
    skillName: string | undefined,
    signal: AbortSignal,
    channel: ChatChannel = this.s.activeChannel,
    approvedPlanId?: string,
  ): Promise<void> {
    const mode = channel === "main" ? this.s.approvalMode : "default";
    if (mode !== "default" && !this.s.config?.approval_modes?.includes(mode)) {
      throw new Error("Backend does not support the selected mode. Reconnect before sending.");
    }
    const terminalStatus = await this.consumeStream(
      streamMessage(baseUrl, session.id, text, {
        approvedPlanId,
        ...(mode !== "default" ? { approvalMode: mode, modeProfile: this.s.modeProfiles[mode] } : {}),
        skillName,
        workingDir: projectCwd(),
        signal,
      }),
      signal,
      channel,
    );
    this.reportTerminalStatus(terminalStatus, signal, channel);
    if (mode === "plan") this.offerPlanApproval(session.id, terminalStatus, signal);
  }

  private offerPlanApproval(sessionId: string, terminal: TerminalOutcome | null, signal: AbortSignal): void {
    if (terminal?.status === "completed" && terminal.id && !signal.aborted && terminal.replyReplaced !== false) {
      this.pendingPlan = { sessionId, replyId: terminal.id };
      if (this.s.activeChannel === "main") {
        this.s.set({
          statusLine: "Review the plan. /mode approve executes with the session model and normal approvals.",
        });
      }
    }
  }

  private async streamResumedRun(
    baseUrl: string,
    runId: string,
    sessionId: string,
    signal: AbortSignal,
  ): Promise<void> {
    const saved = this.s.getChannelState("main");
    let terminal: TerminalOutcome | null = null;
    try {
      terminal = await this.consumeStream(
        this.resetTranscriptWhenResumeStarts(streamRunResume(baseUrl, runId, { signal, sessionId }), runId),
        signal,
        "main",
      );
    } finally {
      // The streamed retry is tentative until the server commits it. Restore
      // the previous turn on transport errors too, without reviving approval UI.
      const current = this.s.getChannelState("main");
      if (
        saved &&
        current &&
        saved.session?.id === current.session?.id &&
        (terminal?.status !== "completed" || terminal.replyReplaced === false)
      ) {
        this.s.updateChannel("main", {
          transcript: saved.transcript,
          toolActivity: saved.toolActivity,
          turnTokenUsage: saved.turnTokenUsage,
          tokenUsage: saved.tokenUsage,
          contextUsage: saved.contextUsage,
          recoverableRunId: terminal?.status === "completed" ? null : runId,
          pendingApproval: null,
          approvalResolving: false,
        });
        if (this.s.activeChannel === "main") {
          clearTerminal();
          this.s.set({ transcriptEpoch: this.s.transcriptEpoch + 1 });
        }
      }
    }
    this.reportTerminalStatus(terminal, signal, "main");
    if (this.s.approvalMode === "plan") this.offerPlanApproval(sessionId, terminal, signal);
  }

  private async *resetTranscriptWhenResumeStarts(
    events: AsyncIterable<StreamEvent>,
    runId: string,
  ): AsyncGenerator<StreamEvent, void, void> {
    let reset = false;
    for await (const event of events) {
      if (!reset && event.type === "run_started") {
        // Resuming into the current session skips loadSession, so this is the only
        // place that rewinds the turn. Replayed events re-add every tool call and
        // token, so the counters have to start from zero alongside the transcript.
        // tokenUsage (the HUD session-total) must reset too, or the replayed token
        // events would inflate it on top of the pre-pause total.
        clearTerminal();
        this.s.set({
          transcript: restartLatestTurn(this.s.transcript),
          transcriptEpoch: this.s.transcriptEpoch + 1,
          toolActivity: createToolActivity(),
          turnTokenUsage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
          tokenUsage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
          recoverableRunId: runId,
        });
        reset = true;
      }
      yield event;
    }
  }

  private async consumeStream(
    events: AsyncIterable<StreamEvent>,
    signal: AbortSignal,
    channel: ChatChannel = this.s.activeChannel,
  ): Promise<TerminalOutcome | null> {
    let terminal: TerminalOutcome | null = null;
    const messageBatcher = createTextBatcher((batched) =>
      this.s.applyEventForChannel(channel, { type: "message", text: batched }),
    );
    const provisionalBatcher = createProvisionalBatcher((provisionId, batched) =>
      this.s.applyEventForChannel(channel, { type: "provisional_text_delta", provisionId, text: batched }),
    );

    try {
      for await (const event of events) {
        if (signal.aborted) break;
        const outcome = applyBatchedStreamEvent(event, messageBatcher, provisionalBatcher, (next) =>
          this.s.applyEventForChannel(channel, next),
        );
        if (outcome) terminal = outcome;
        if (event.type === "steering_applied" && event.steerIds.length > 0) {
          const applied = new Set(event.steerIds);
          for (const id of event.steerIds) this.settledSteerIds[channel].add(id);
          this.pendingSteers[channel] = this.pendingSteers[channel].filter((item) => !applied.has(item.steerId));
        }
        if (event.type === "steering_deferred" && event.items.length > 0) {
          const deferredIds = new Set(event.steerIds);
          for (const id of event.steerIds) this.settledSteerIds[channel].add(id);
          this.pendingSteers[channel] = this.pendingSteers[channel].filter((item) => !deferredIds.has(item.steerId));
          let requeued = 0;
          for (const item of event.items) {
            if (this.forceEnqueueMessage(item.content, channel)) {
              requeued += 1;
            }
          }
          if (channel === this.s.activeChannel) {
            this.s.set({
              statusLine:
                requeued > 0
                  ? "Run finished before steer could apply; queued for next turn."
                  : "Run finished before steer could apply; could not requeue empty steer.",
            });
          }
        }
      }
    } finally {
      // 取消后该轮已被 closeTurn 定格，迟到的文本不再写入。
      if (signal.aborted) {
        messageBatcher.discard();
        provisionalBatcher.discard();
      } else {
        messageBatcher.flush();
        provisionalBatcher.flush();
      }
    }

    if (signal.aborted) return null;

    return terminal;
  }

  private reportTerminalStatus(
    terminal: TerminalOutcome | null,
    signal: AbortSignal,
    channel: ChatChannel = this.s.activeChannel,
  ): void {
    if (signal.aborted) return;
    if (!terminal) throw new Error("SSE stream ended before completion.");
    if (terminal.status === "completed") {
      if (channel === this.s.activeChannel) {
        this.s.set({ statusLine: "Ready. Type the next task or /help." });
      }
      return;
    }

    if (terminal.status === "incomplete" && terminal.reason === "awaiting_user_input") {
      if (channel === this.s.activeChannel) {
        this.s.set({ statusLine: terminalStatusMessage(terminal.status, terminal.reason) });
      }
      return;
    }

    const message = terminalStatusMessage(terminal.status, terminal.reason);
    this.s.pushSystemLineForChannel(channel, `[warning] ${message}`, "error");
    if (channel === this.s.activeChannel) {
      this.s.set({ statusLine: message });
    }
  }

  private async refreshSessions(
    baseUrl: string,
    session: Session,
    selectSession: boolean,
    signal: AbortSignal,
  ): Promise<void> {
    try {
      const sessions = await listSessions(baseUrl, { signal });
      if (signal.aborted) return;
      this.s.set({ sessions });
      if (!selectSession) return;

      const currentSession = sessions.find((item) => item.id === session.id);
      if (currentSession) this.s.updateChannel("main", { session: currentSession });
    } catch (error) {
      if (signal.aborted) return;
      this.s.pushSystemLineForChannel("main", `Session list unavailable: ${errorMessage(error)}`);
    }
  }

  private reportRequestError(error: unknown, channel: ChatChannel = this.s.activeChannel): void {
    const message = errorMessage(error);
    const pendingApproval = this.s.getChannelState(channel)?.pendingApproval ?? null;
    this.s.interruptTurnForChannel(channel, "error");
    // M8: Read channel state AFTER interruptTurnForChannel so removing the
    // approval notice does not overwrite the interrupted transcript with a
    // stale pre-interrupt snapshot where tools still appear running.
    const afterInterrupt = this.s.getChannelState(channel);
    this.s.updateChannel(channel, {
      pendingApproval: null,
      approvalResolving: false,
      ...(pendingApproval && afterInterrupt
        ? { transcript: removeApprovalNotice(afterInterrupt.transcript, pendingApproval.approvalId) }
        : {}),
    });
    this.s.pushSystemLineForChannel(channel, `[error] ${message}`, "error");
    if (channel === this.s.activeChannel) {
      this.s.set({ statusLine: "Request failed. See the transcript for details." });
    }
  }
}
