import { execFile, spawn, spawnSync } from "node:child_process";
import { existsSync, realpathSync, statSync } from "node:fs";
import path from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

import { connectDaemon, DEFAULT_SERVER_URL, installedRepoRoot, verifyDaemon } from "./dev-server.js";

const runFile = promisify(execFile);
// The Python controller completes these commands without an interactive handoff.
const controllerTimeouts = new Map([
  ["stop", 45_000],
  ["status", 25_000],
  ["logs", 25_000],
  // Include manager probes, the 40s startup handshake and failed-install rollback.
  ["enable", 130_000],
  ["disable", 65_000],
]);
const actions = ["start", "restart", ...controllerTimeouts.keys()];
const usage = `Usage: smith daemon [${actions.join("|")}]
  With no action, start or reuse the local daemon and open Smith.
  start/restart    Start or restart the backend without opening the terminal UI.
  stop             Stop the backend. If enabled, pause until next login or manual start.
  status/logs      Show daemon state or recent log lines.
  enable           Start now, launch at login and recover after crashes.
  disable          Turn off login and crash recovery and stop the service.`;

/** Never discover executable code from the user's current project. */
function controller(launch: boolean) {
  const root = process.env.SMITH_REPO_ROOT?.trim() || installedRepoRoot();
  const files = ["server/app/daemon.py", "common/paths.py"];
  if (launch) files.push("server/pyproject.toml", "server/app/main.py");
  try {
    if (!path.isAbsolute(root)) return;
    const resolved = realpathSync(root);
    for (const file of files) {
      const target = path.join(resolved, file);
      if (!statSync(target).isFile() || realpathSync(target) !== target) return;
    }
    const cwd = path.join(resolved, "server");
    const localPython = path.join(cwd, ".venv/bin/python");
    const python = existsSync(localPython) ? localPython : "python3";
    const args = ["-I", "-S", path.join(cwd, "app/daemon.py")];
    return { cwd, python, args };
  } catch {
    return;
  }
}

export async function runDaemonCli(argv: string[]): Promise<number | "attach"> {
  const action = argv[0] ?? "start";
  if (argv.length === 1 && ["-h", "--help", "help"].includes(action)) {
    console.log(usage);
    return 0;
  }
  if (argv.length > 1 || !actions.includes(action)) {
    console.error(usage);
    return 2;
  }
  const launch = action === "start" || action === "restart" || action === "enable";
  if (launch && process.env.SMITH_SERVER_URL && process.env.SMITH_SERVER_URL !== DEFAULT_SERVER_URL) {
    console.error(`smith daemon only manages ${DEFAULT_SERVER_URL}. Unset SMITH_SERVER_URL first.`);
    return 2;
  }
  return manageDaemon(action, launch, argv.length === 0);
}

async function manageDaemon(action: string, launch: boolean, attach: boolean): Promise<number | "attach"> {
  const control = controller(launch);
  if (!control) {
    console.error("Cannot find the Smith controller. Set SMITH_REPO_ROOT to an absolute Smith installation path.");
    return 1;
  }
  const { cwd, python, args } = control;
  const timeout = controllerTimeouts.get(action);
  if (timeout !== undefined) {
    const command = [...args, action];
    if (action === "enable") {
      command.push(process.execPath, fileURLToPath(new URL("./daemon-check.js", import.meta.url)));
    }
    const result = spawnSync(python, command, { cwd, stdio: "inherit", timeout });
    if (result.error) console.error(`Cannot run ${python}: ${result.error.message}`);
    return result.status ?? 1;
  }
  try {
    const result = await launchDaemon(cwd, action);
    if (result.status !== 0) return result.status;
    await connectDaemon(async () => {
      const result = await runFile(python, [...args, "_identity"], { cwd, timeout: 3_000, maxBuffer: 4096 });
      return result.stdout.trim();
    }, attach);
    process.stdout.write(result.stdout);
    return attach ? "attach" : 0;
  } catch (error) {
    console.error(error instanceof Error ? error.message : String(error));
    return 1;
  }
}

// The controller retains its exclusive lock during this exchange. Only a new
// worker needs acknowledgment; failed attachment must not stop an existing one.
async function launchDaemon(cwd: string, action: string) {
  const child = spawn("uv", ["run", "python", "-Es", "-m", "app.daemon", action, "--confirm"], {
    cwd,
    stdio: ["pipe", "pipe", "inherit"],
    // A managed restart also waits for the service manager to unload and reload.
    timeout: 110_000,
  });
  const closed = new Promise<number>((resolve) => {
    child.once("error", (error) => {
      console.error(`Cannot run uv: ${error.message}`);
      resolve(1);
    });
    child.once("close", (code) => resolve(code ?? 1));
  });
  // If the controller already timed out, its exit code is authoritative.
  child.stdin.on("error", () => child.stdin.destroy());
  const lines = createInterface({ input: child.stdout, crlfDelay: Infinity });
  let stdout = "";
  try {
    for await (const line of lines) {
      if (line.startsWith("SMITH_READY ")) {
        await verifyDaemon(line.slice("SMITH_READY ".length), true);
        child.stdin.end("1");
      } else {
        stdout += `${line}\n`;
      }
    }
  } finally {
    // EOF instead of confirmation aborts only the provisional worker.
    child.stdin.end();
    await closed;
  }
  return { status: await closed, stdout };
}
