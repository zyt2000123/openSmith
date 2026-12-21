import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test, { type TestContext } from "node:test";
import { fileURLToPath } from "node:url";

import { runDaemonCli } from "./daemon.js";
import { ensureLocalServer, REQUIRED_API_OPERATIONS, stopOwnedServer } from "./dev-server.js";

const cli = fileURLToPath(new URL("../bin/smith.js", import.meta.url));
const checker = fileURLToPath(new URL("./daemon-check.js", import.meta.url));
const first = "a".repeat(32);
const second = "b".repeat(32);

function fixture(t: TestContext) {
  const home = mkdtempSync(path.join(os.tmpdir(), "smith-cli-"));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  for (const file of ["server/app/daemon.py", "server/app/main.py", "server/pyproject.toml", "common/paths.py"]) {
    mkdirSync(path.dirname(path.join(home, file)), { recursive: true });
    writeFileSync(path.join(home, file), "");
  }
  const env = { ...process.env, HOME: home, PATH: home, SMITH_REPO_ROOT: home, SMITH_SERVER_URL: "" };
  const uv = path.join(home, "uv");
  writeFileSync(uv, '#!/bin/sh\necho "$*" > "$0.args"\necho started\n', { mode: 0o700 });
  const setOwner = (value: string) => {
    writeFileSync(
      path.join(home, "python3"),
      `#!/bin/sh\ncase "$4" in\n_identity) echo '${value}';;\n*) echo "$4";;\nesac\n`,
      { mode: 0o700 },
    );
  };
  setOwner(first);
  const invoke = (...args: string[]) =>
    spawnSync(process.execPath, [cli, "daemon", ...args], { cwd: home, env, encoding: "utf8", timeout: 5000 });
  return { home, env, uv, setOwner, invoke };
}

test("management uses an isolated interpreter without uv, never opens Ink, and rejects private actions", (t) => {
  const { invoke, uv, env } = fixture(t);
  for (const action of ["status", "stop", "logs", "disable"]) {
    const result = invoke(action);
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), action);
  }
  assert.equal(existsSync(`${uv}.args`), false);
  assert.match(invoke("--help").stdout, /smith daemon/);
  assert.equal(invoke("_serve").status, 2);
  assert.equal(invoke("_identity").status, 2);
  assert.equal(invoke("stop", "extra").status, 2);
  assert.equal(invoke("enable", "extra").status, 2);
  env.SMITH_SERVER_URL = "https://example.invalid/";
  assert.match(invoke().stderr, /SMITH_SERVER_URL/);
  env.SMITH_SERVER_URL = "";
  writeFileSync(uv, "#!/bin/sh\nexit 7\n");
  assert.equal(invoke().status, 7);
  rmSync(uv);
  assert.match(invoke().stderr, /uv/);
});

test("enable passes only the installed Node and verifier to the isolated controller", (t) => {
  const { invoke, home, uv, env } = fixture(t);
  const help = invoke("--help").stdout;
  assert.match(help, /enable.*login.*crash/i);
  assert.match(help, /disable.*stop/i);
  assert.match(help, /stop.*next login/i);

  rmSync(uv);
  writeFileSync(path.join(home, "python3"), '#!/bin/sh\nprintf "%s\\n" "$@"\n');
  const result = invoke("enable");
  assert.equal(result.status, 0, result.stderr);
  const args = result.stdout.trim().split("\n");
  assert.deepEqual(args.slice(0, 2), ["-I", "-S"]);
  assert.ok(args[2].endsWith("/server/app/daemon.py"));
  assert.deepEqual(args.slice(3), ["enable", process.execPath, checker]);

  env.SMITH_SERVER_URL = "https://example.invalid/";
  assert.equal(invoke("enable").status, 2);
  rmSync(path.join(home, "server/app/main.py"));
  const disable = invoke("disable");
  assert.equal(disable.status, 0, disable.stderr);
  assert.deepEqual(disable.stdout.trim().split("\n"), [...args.slice(0, 3), "disable"]);
  env.SMITH_SERVER_URL = "";
  assert.match(invoke("enable").stderr, /SMITH_REPO_ROOT/);
});

test("the login verifier emits a single receipt only for a compatible provisional worker", (t) => {
  const { home, env } = fixture(t);
  const mock = path.join(home, "mock.mjs");
  const paths: Record<string, Record<string, object>> = {};
  for (const { path, method } of REQUIRED_API_OPERATIONS) {
    paths[path] ??= {};
    paths[path][method.toLowerCase()] = {};
  }
  function verify(nonce: string, status = "starting", contract = paths) {
    const health = { status, stale: false, nonce: first };
    writeFileSync(
      mock,
      `globalThis.fetch = async url => Response.json(
        String(url).endsWith("/api/health") ? ${JSON.stringify(health)} : ${JSON.stringify({ paths: contract })}
      );`,
    );
    return spawnSync(process.execPath, ["--import", mock, checker, nonce], {
      cwd: home,
      env,
      encoding: "utf8",
      timeout: 5000,
    });
  }
  const result = verify(first);
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout, `SMITH_VERIFIED ${first}\n`);
  for (const rejected of [verify(second), verify(""), verify(first, "ok"), verify(first, "starting", {})]) {
    assert.equal(rejected.status, 1);
    assert.equal(rejected.stdout, "");
    assert.ok(rejected.stderr);
  }
});

test("no command runs from an unrelated server directory even when the caller is in it", (t) => {
  const { env, home, invoke, uv } = fixture(t);
  rmSync(path.join(home, "common/paths.py"));
  for (const action of ["status", "start", "restart"]) {
    assert.match(invoke(action).stderr, /SMITH_REPO_ROOT/);
  }
  env.SMITH_REPO_ROOT = ".";
  assert.match(invoke("stop").stderr, /SMITH_REPO_ROOT/);
  assert.equal(existsSync(`${uv}.args`), false);
});

test("start, restart, attach and every reconnect check the current owner and the full API contract", async (t) => {
  const { env, setOwner, uv } = fixture(t);
  const original = process.env;
  process.env = env;
  t.after(() => {
    process.env = original;
  });
  const paths: Record<string, Record<string, object>> = {};
  let nonce = first;
  let stale = false;
  writeFileSync(
    uv,
    `#!/bin/sh
[ "$7" = "--confirm" ] || exit 91
echo "SMITH_READY ${first}"
IFS= read -r reply
[ "$reply" = "1" ] || exit 92
echo ok > "$0.confirmed"
echo started
`,
  );
  t.mock.method(globalThis, "fetch", async (url: RequestInfo | URL) => {
    if (String(url).endsWith("/api/health")) {
      const status = existsSync(`${uv}.confirmed`) ? "ok" : "starting";
      return Response.json({ status, stale, nonce });
    }
    if (String(url).endsWith("/openapi.json")) return Response.json({ paths });
    throw new Error("unexpected call");
  });
  t.mock.method(console, "error", () => {});
  for (const args of [[], ["start"], ["restart"]]) {
    assert.equal(await runDaemonCli(args), 1);
    assert.equal(existsSync(`${uv}.confirmed`), false);
  }
  for (const operation of REQUIRED_API_OPERATIONS) {
    paths[operation.path] ??= {};
    paths[operation.path][operation.method.toLowerCase()] = {};
  }
  nonce = second;
  assert.equal(await runDaemonCli(["start"]), 1);
  assert.equal(existsSync(`${uv}.confirmed`), false);
  nonce = first;
  assert.equal(await runDaemonCli(["start"]), 0);
  rmSync(`${uv}.confirmed`);
  assert.equal(await runDaemonCli(["restart"]), 0);
  writeFileSync(uv, "#!/bin/sh\necho already running\n");
  assert.equal(await runDaemonCli([]), "attach");
  assert.equal((await ensureLocalServer()).started, false);
  nonce = second;
  await assert.rejects(ensureLocalServer(), /identity/);
  setOwner("");
  await assert.rejects(ensureLocalServer(), /identity/);
  setOwner(second);
  assert.equal((await ensureLocalServer()).started, false);
  stale = true;
  await assert.rejects(ensureLocalServer(), /restart/);
  await stopOwnedServer();
});
