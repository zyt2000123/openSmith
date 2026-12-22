import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";

import { DEFAULT_SERVER_URL, installedRepoRoot } from "./dev-server.js";

/** Trust changes are local operator actions, not authenticated server requests. */
export function runEndpointCli(args: string[]): number {
  const root = process.env.SMITH_REPO_ROOT?.trim() || installedRepoRoot();
  if (process.env.SMITH_SERVER_URL && process.env.SMITH_SERVER_URL !== DEFAULT_SERVER_URL) {
    console.error("Run smith endpoint on the backend host with SMITH_SERVER_URL unset.");
    return 2;
  }
  const cwd = path.join(root, "server");
  if (!path.isAbsolute(root) || !existsSync(path.join(cwd, "app", "endpoint.py"))) {
    console.error("Set SMITH_REPO_ROOT to an absolute Smith installation path.");
    return 2;
  }
  const result = spawnSync("uv", ["run", "python", "-Es", "-m", "app.endpoint", ...args], { cwd, stdio: "inherit" });
  if (result.error) console.error(`Cannot run uv: ${result.error.message}`);
  return result.status ?? 1;
}
