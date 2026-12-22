import { NOT_READY_STATUS, type SkillSummary } from "./api.js";
import { errorMessage, type NodeBridge } from "./bridge.js";
import { LIFECYCLE_HOOKS } from "./hooks.js";
import { createSetupDraft, fieldValue, setupFieldAt } from "./setup.js";
import { isSkillEnabled } from "./skill-mention.js";
import type { AppStore, Panel } from "./store.js";

export type SlashItem = {
  id: string;
  title: string;
  command: string;
  description: string;
  category: string;
};

type CommandContext = {
  bridge: NodeBridge;
  exit: () => void;
  getState: () => AppStore;
  workingDir?: string;
};

type CommandHandler = (args: string[], context: CommandContext) => Promise<void> | void;

const HELP_TEXT = [
  "- `/help` — show this list",
  "- `/new` — start a fresh session and keep the current session in history",
  "- `/reload` — start fresh after changing SMITH.md or other context files",
  "- `/init` — create a project .smith/SMITH.md instruction template",
  "- `/clear` — delete the current session and start fresh",
  "- `/compress` — summarize and persist the active session context",
  "- `/undo [list|<run-id>]` — preview changes, then use `/undo apply` to confirm",
  "- `/mode approve` — implement the latest reviewed plan with the session model and normal approvals",
  "- `/mode plan|auto [profile]` — read-only planning or limited automatic edits; `/mode default` restores approvals",
  "- `/model` — discover relay models and configure the primary or review model",
  "- `/config [advanced]` — edit essential or routed LLM config",
  "- `/sessions` — recent sessions",
  "- `/token` — local token usage dashboard",
  "- `/runs` — project tasks · 1 changes · 2 resume · 3 preview undo · g global stats",
  "- `/trace [run-id]` — diagnose the latest run or a specific Run",
  "- `/skills` — inspect or run a standard SKILL.md skill",
  "- `/skill <name> [prompt]` — arm a skill, or run it straight away with a prompt",
  "- `/hooks` — inspect runtime lifecycle hooks",
  "- `/mcp` — inspect configured MCP servers and tools",
  "- `/doctor` — run environment and live sandbox containment diagnostics",
  "- `/resume [session-id]` — recover the latest interrupted run, or open a session; use `/resume run <run-id>` for a specific run",
  "- `/compact` — switch to compact view; Ctrl+O toggles compact/transcript",
  "- `/queue <msg>` — queue a follow-up message to run after the current task finishes",
  "- `/side [question|close|promote]` — open or manage an isolated read-only side chat (Ctrl+\\ toggles)",
  "- `/back` — return from side chat to the main conversation without interrupting either stream",
  "- `/promote [title]` — promote the current side chat into a standalone main session",
  "- `/reconnect` — retry the local server connection after a failed boot",
  "- `/exit` — quit",
].join("\n");

/** Skills are reached through `@name` and `/skill`, never through this palette. */
export function buildSlashItems(): SlashItem[] {
  const commands: SlashItem[] = [
    {
      id: "help",
      title: "/help",
      command: "/help",
      description: "Show commands.",
      category: "Commands",
    },
    { id: "exit", title: "/exit", command: "/exit", description: "Quit Smith.", category: "Commands" },
    {
      id: "new",
      title: "/new",
      command: "/new",
      description: "New session; keep history.",
      category: "Commands",
    },
    {
      id: "reload",
      title: "/reload",
      command: "/reload",
      description: "Start fresh with current context files.",
      category: "Commands",
    },
    {
      id: "init",
      title: "/init",
      command: "/init",
      description: "Create a project instruction template.",
      category: "Commands",
    },
    {
      id: "compress",
      title: "/compress",
      command: "/compress",
      description: "Persist a context summary for this session.",
      category: "Commands",
    },
    {
      id: "undo",
      title: "/undo",
      command: "/undo",
      description: "Preview a checkpoint. Use /undo apply to confirm.",
      category: "Commands",
    },
    {
      id: "mode",
      title: "/mode",
      command: "/mode",
      description: "plan | auto [profile] | default — choose approvals and model.",
      category: "Commands",
    },
    {
      id: "model",
      title: "/model",
      command: "/model",
      description: "Select or add a model profile.",
      category: "Commands",
    },
    {
      id: "config",
      title: "/config",
      command: "/config",
      description: "Edit LLM config; add `advanced` for route overrides.",
      category: "Commands",
    },
    {
      id: "sessions",
      title: "/sessions",
      command: "/sessions",
      description: "Recent sessions.",
      category: "Commands",
    },
    {
      id: "resume",
      title: "/resume",
      command: "/resume",
      description: "Resume an interrupted run or a recent session.",
      category: "Commands",
    },
    {
      id: "side",
      title: "/side",
      command: "/side",
      description: "Open a read-only side chat alongside the main conversation.",
      category: "Commands",
    },
    {
      id: "back",
      title: "/back",
      command: "/back",
      description: "Return from side chat to the main conversation.",
      category: "Commands",
    },
    {
      id: "promote",
      title: "/promote",
      command: "/promote",
      description: "Promote the current side chat into a standalone main session.",
      category: "Commands",
    },
    {
      id: "token",
      title: "/token",
      command: "/token",
      description: "Local token usage dashboard.",
      category: "Commands",
    },
    {
      id: "runs",
      title: "/runs",
      command: "/runs",
      description: "View project changes, resume tasks, preview undo or inspect global stats.",
      category: "Commands",
    },
    {
      id: "trace",
      title: "/trace",
      command: "/trace",
      description: "Diagnose the latest Agent run.",
      category: "Commands",
    },
    {
      id: "skills",
      title: "/skills",
      command: "/skills",
      description: "Inspect skills.",
      category: "Commands",
    },
    {
      id: "mcp",
      title: "/mcp",
      command: "/mcp",
      description: "Inspect MCP servers and tools.",
      category: "Commands",
    },
    {
      id: "hooks",
      title: "/hooks",
      command: "/hooks",
      description: "View runtime lifecycle hooks.",
      category: "Commands",
    },
    {
      id: "doctor",
      title: "/doctor",
      command: "/doctor",
      description: "Run environment and live sandbox containment diagnostics.",
      category: "Commands",
    },
    {
      id: "clear",
      title: "/clear",
      command: "/clear",
      description: "Delete current session.",
      category: "Commands",
    },
    {
      id: "compact",
      title: "/compact",
      command: "/compact",
      description: "Compact view.",
      category: "Commands",
    },
    {
      id: "reconnect",
      title: "/reconnect",
      command: "/reconnect",
      description: "Retry the local server connection.",
      category: "Commands",
    },
  ];

  return commands;
}

export function filterSlash(items: SlashItem[], input: string): SlashItem[] {
  if (!input.startsWith("/")) return [];

  const query = input.slice(1).trim().toLowerCase();
  if (!query) return items;
  const matches = items.filter((item) =>
    `${item.command} ${item.title} ${item.description}`.toLowerCase().includes(query),
  );
  // A description (e.g. /mode's "model") must not shadow an exact command.
  return matches.sort((a, b) => Number(b.command === input) - Number(a.command === input));
}

/** Return the highlighted slash entry only while the composer still contains a partial command. */
export function selectedSlashItem(
  input: string,
  slashMenuOpen: boolean,
  items: SlashItem[],
  index: number,
): SlashItem | null {
  const selected = items[index];
  if (!slashMenuOpen || !selected || input.split(/\s+/).length !== 1 || input === selected.command) return null;
  return selected;
}

/** The welcome screen has the same composer as chat, so it must accept the first command or prompt. */
export function acceptsComposerSubmission(panel: Panel): boolean {
  return panel === "welcome" || panel === "chat";
}

/** Check before consuming input, history or an armed skill. */
function canSubmitInput(state: AppStore, input: string): boolean {
  if (state.baseUrl || /^\/(?:reconnect|exit|help|back|compact|hooks)(?:\s|$)/.test(input)) return true;
  state.set({ statusLine: NOT_READY_STATUS });
  return false;
}

export function prepareSubmission(
  state: AppStore,
  value: string,
  panel: Panel,
  slashMenuOpen: boolean,
  items: SlashItem[],
  index: number,
) {
  const input = value.trim();
  if (!input) return;
  if (!acceptsComposerSubmission(panel)) {
    state.set({ statusLine: "Press Esc to leave this panel before sending a message." });
    return;
  }
  const command = input.startsWith("/")
    ? (selectedSlashItem(input, slashMenuOpen, items, index)?.command ?? input)
    : null;
  if (!canSubmitInput(state, command ?? input)) return;
  return { input, command };
}

export function parseSkill(raw: string, skills: SkillSummary[]): { skill: SkillSummary; prompt: string } | null {
  const match = raw.trim().match(/^\/skill\s+(\S+)(?:\s+([\s\S]+))?$/);
  if (!match) return null;

  const skill = skills.find((candidate) => candidate.name === match[1] && isSkillEnabled(candidate));
  return skill ? { skill, prompt: match[2]?.trim() || "" } : null;
}

function openConfig(args: string[], context: CommandContext): void {
  const state = context.getState();
  if (args.length > 1 || (args[0] !== undefined && args[0] !== "advanced")) {
    state.set({ statusLine: "Usage: /config [advanced]" });
    return;
  }
  const draft = createSetupDraft(state.config);
  const setupFlow = args[0] === "advanced" ? "advanced" : "initial";
  state.set({
    mode: "setup",
    setupFlow,
    setupIndex: 0,
    setupDraft: draft,
    inputValue: fieldValue(draft, setupFieldAt(0, setupFlow)),
    statusLine: setupFlow === "advanced" ? "Editing advanced config." : "Editing config.",
  });
}

async function resumeSession(args: string[], context: CommandContext): Promise<void> {
  if (args.length === 0) {
    await context.bridge.resumeRun();
    return;
  }

  if (args[0] === "run") {
    const runId = args[1];
    if (!runId || args.length !== 2) {
      context.getState().set({ statusLine: "Usage: /resume [session-id] | /resume run <run-id>" });
      return;
    }
    await context.bridge.resumeRun(runId);
    return;
  }

  if (args.length !== 1) {
    context.getState().set({ statusLine: "Usage: /resume [session-id] | /resume run <run-id>" });
    return;
  }

  const target = args[0];
  const matches = context.getState().sessions.filter((candidate) => candidate.id.startsWith(target));
  if (matches.length === 0) {
    context.getState().set({ statusLine: `Not found: ${target}` });
    return;
  }
  if (matches.length > 1) {
    context.getState().set({ statusLine: `Ambiguous session prefix: ${target}` });
    return;
  }

  const [session] = matches;
  if (session) await context.bridge.resumeSession(session);
}

function modeChangeBlocked(state: AppStore): boolean {
  return (
    state.activeChannel !== "main" ||
    state.busy ||
    state.inputLocked ||
    state.queuedMessages.length > 0 ||
    Boolean(state.pendingApproval)
  );
}

function selectApprovalMode([mode, profile, ...rest]: string[], context: CommandContext): Promise<void> | void {
  if (mode === "approve" && !profile) return context.bridge.approvePlan();
  const state = context.getState();
  if (modeChangeBlocked(state)) {
    state.set({ statusLine: "Change approvals only in an idle main session with an empty queue." });
    return;
  }
  if (rest.length || (mode !== "default" && mode !== "plan" && mode !== "auto") || (mode === "default" && profile)) {
    state.set({
      statusLine: `Current: ${state.approvalMode}. Usage: /mode plan|auto [profile|default] or /mode default`,
    });
    return;
  }
  if (mode === "default") {
    state.set({ approvalMode: mode, statusLine: "Default approvals and session model restored." });
    return;
  }
  if (!state.config?.approval_modes?.includes(mode)) {
    state.set({ statusLine: "This backend does not support approval modes. Upgrade and /reconnect." });
    return;
  }
  const modeProfiles = { ...state.modeProfiles };
  if (profile === "default") delete modeProfiles[mode];
  else if (profile) modeProfiles[mode] = profile;
  const selected = modeProfiles[mode];
  if (selected && !Object.hasOwn(state.config.models, selected)) {
    state.set({ statusLine: "Unknown model profile. Use /model add <model-id> <profile>." });
    return;
  }
  const note =
    mode === "plan"
      ? "Plan · read only. Review, then /mode approve to execute with normal approvals."
      : "Auto · ordinary project edits only. Sensitive actions still require approval.";
  state.set({ approvalMode: mode, modeProfiles, statusLine: `${note} Model: ${selected || "session default"}.` });
}

const COMMAND_HANDLERS: Record<string, CommandHandler> = {
  "/mode": selectApprovalMode,
  // process.exit 由 index.tsx 的 waitUntilExit() 在 Ink 卸载后统一触发
  "/exit": (_args, context) => context.exit(),
  "/new": async (_args, context) => {
    context.bridge.startNewSession();
  },
  "/reload": async (args, context) => {
    const state = context.getState();
    if (args.length > 0) {
      state.set({ statusLine: "Usage: /reload" });
      return;
    }
    if (context.bridge.reloadContext()) {
      state.set({ statusLine: "Context reloaded. Send the next task to start fresh." });
    }
  },
  "/init": async (args, context) => {
    const state = context.getState();
    if (args.length > 0) {
      state.set({ statusLine: "Usage: /init" });
      return;
    }

    try {
      const result = await context.bridge.initializeProject(context.workingDir ?? process.cwd());
      state.set({
        statusLine: result.created
          ? `Created ${result.path}. Add your project instructions.`
          : `Already exists: ${result.path} (not changed).`,
      });
    } catch (error) {
      state.set({ statusLine: `Project initialization failed: ${errorMessage(error)}` });
    }
  },
  "/config": (args, context) => openConfig(args, context),
  "/skills": (_args, context) => {
    const state = context.getState();
    state.set({ panel: "skill-actions", inputValue: "", skillActionIndex: 0, statusLine: "Choose an action." });
  },
  "/skill": async (args, context) => {
    const state = context.getState();
    if (args.length === 0) {
      state.set({ panel: "skill-actions", inputValue: "", skillActionIndex: 0, statusLine: "Choose an action." });
      return;
    }
    const skill = state.skills.find((candidate) => candidate.name === args[0] && isSkillEnabled(candidate));
    if (!skill) {
      state.set({ statusLine: `Unknown or disabled skill: ${args[0]}` });
      return;
    }
    const prompt = args.slice(1).join(" ").trim();
    if (prompt) {
      await context.bridge.sendMessage(prompt, skill.name);
      return;
    }
    state.set({ pendingSkill: skill, panel: "chat", statusLine: "" });
  },
  "/mcp": async (_args, context) => {
    await context.bridge.refreshMcpServers();
    const state = context.getState();
    state.set({ panel: "mcp", statusLine: `${state.mcpServers.length} MCP server(s).` });
  },
  "/hooks": (_args, context) => {
    const state = context.getState();
    state.set({
      panel: "hooks",
      inputValue: "",
      hooksIndex: 0,
      statusLine: `${LIFECYCLE_HOOKS.length} built-in lifecycle hooks.`,
    });
  },
  "/doctor": async (_args, context) => {
    await context.bridge.runDoctor(context.workingDir ?? process.cwd());
  },
  "/model": async (args, context) => {
    const state = context.getState();
    const requested = args[0];
    if (!requested) {
      await context.bridge.openModelPicker();
      return;
    }
    if (requested === "add") {
      const [model, profileName = model, ...extra] = args.slice(1);
      if (!model || !profileName || extra.length > 0) {
        state.set({ statusLine: "Usage: /model add <model-id> [profile]." });
        return;
      }
      await context.bridge.addModelProfile(model, profileName);
      return;
    }
    await context.bridge.selectModel(requested === "default" || requested === "base" ? null : requested);
  },
  "/compress": async (_args, context) => {
    await context.bridge.compressCurrentSession();
  },
  "/undo": async (args, context) => {
    if (args.length > 1) {
      context.getState().set({ statusLine: "Usage: /undo [list|<run-id>|apply|legacy]" });
      return;
    }
    const target = args[0]?.trim();
    if (target === "list" || target === "ls") {
      await context.bridge.listSessionCheckpoints();
      return;
    }
    if (target === "apply" || target === "legacy") {
      await context.bridge.applyRewind(target === "legacy");
      return;
    }
    await context.bridge.rewindCurrentSession(target || undefined);
  },
  "/sessions": (_args, context) => {
    const state = context.getState();
    if (state.activeChannel === "side") {
      state.set({ statusLine: "Unavailable in side chat. Type /back to return to main first." });
      return;
    }
    state.set({ panel: "sessions", statusLine: `${state.sessions.length} session(s).` });
  },
  "/token": async (_args, context) => {
    await context.bridge.openTokenStats();
  },
  "/runs": async (_args, context) => {
    await context.bridge.openRunExplorer();
  },
  "/trace": async (args, context) => {
    if (args.length > 1) {
      context.getState().set({ statusLine: "Usage: /trace [run-id]" });
      return;
    }
    await context.bridge.showTrace(args[0]);
  },
  "/compact": (_args, context) =>
    context.getState().set({ viewMode: "compact", panel: "chat", statusLine: "Compact view." }),
  "/queue": async (args, context) => {
    const prompt = args.join(" ").trim();
    if (!prompt) {
      context.getState().set({ statusLine: "Usage: /queue <message>" });
      return;
    }
    if (context.getState().busy) {
      context.bridge.enqueueMessage(prompt);
    } else {
      await context.bridge.sendMessage(prompt);
    }
  },
  "/side": async (args, context) => {
    const sub = args[0]?.toLowerCase();
    // L3: Only treat exact `/side close` (no trailing words) as the close
    // subcommand so questions like `/side close the loop how?` ask in side chat.
    if (sub === "close" && args.length === 1) {
      await context.bridge.closeSideChat();
      return;
    }
    if (sub === "promote") {
      const title = args.slice(1).join(" ").trim() || undefined;
      await context.bridge.promoteSideChat(title);
      return;
    }
    const question = args.join(" ").trim() || undefined;
    await context.bridge.openSideChat(question);
  },
  "/back": (_args, context) => {
    context.bridge.switchBackToMain();
  },
  "/promote": async (args, context) => {
    const title = args.join(" ").trim() || undefined;
    await context.bridge.promoteSideChat(title);
  },
  "/reconnect": async (_args, context) => {
    await context.bridge.boot();
  },
  "/clear": async (_args, context) => {
    await context.bridge.clearCurrentSession();
  },
  "/resume": resumeSession,
  "/help": (_args, context) => {
    const state = context.getState();
    state.pushSystemLine(HELP_TEXT);
    state.set({ panel: "chat", statusLine: "Help." });
  },
};

export async function runShellCommand(raw: string, context: CommandContext): Promise<void> {
  if (context.getState().mode === "chat" && !canSubmitInput(context.getState(), raw.trim())) return;
  const [command, ...args] = raw.trim().split(/\s+/);
  const handler = command ? COMMAND_HANDLERS[command] : undefined;
  if (handler) {
    await handler(args, context);
    return;
  }

  const state = context.getState();
  const skill = state.skills.find((candidate) => candidate.name === command?.slice(1) && isSkillEnabled(candidate));
  if (!skill) {
    state.set({ statusLine: `Unknown: ${command}` });
    return;
  }

  const prompt = args.join(" ").trim();
  if (prompt) {
    await context.bridge.sendMessage(prompt, skill.name);
    return;
  }

  state.set({ pendingSkill: skill, panel: "chat", statusLine: "" });
}
