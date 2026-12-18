import assert from "node:assert/strict";
import childProcess from "node:child_process";
import { EventEmitter } from "node:events";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { ensureLocalServer, findMissingApiOperations, REQUIRED_API_OPERATIONS, stopOwnedServer } from "./dev-server.js";

function compatiblePaths(): Record<string, Record<string, object>> {
  const paths: Record<string, Record<string, object>> = {};
  for (const operation of REQUIRED_API_OPERATIONS) {
    paths[operation.path] ??= {};
    paths[operation.path][operation.method.toLowerCase()] = {};
  }
  return paths;
}

async function assertConfiguredServerIsRejected(paths: Record<string, Record<string, object>>): Promise<void> {
  const originalFetch = globalThis.fetch;
  const originalServerUrl = process.env.SMITH_SERVER_URL;
  process.env.SMITH_SERVER_URL = "http://127.0.0.1:8140";
  globalThis.fetch = async (input) => {
    const url = String(input);
    if (url.endsWith("/api/health")) return new Response("ok");
    if (url.endsWith("/openapi.json")) return Response.json({ paths });
    throw new Error(`Unexpected request: ${url}`);
  };

  try {
    await assert.rejects(ensureLocalServer(), /Configured SMITH_SERVER_URL points to an incompatible server/);
  } finally {
    globalThis.fetch = originalFetch;
    if (originalServerUrl === undefined) delete process.env.SMITH_SERVER_URL;
    else process.env.SMITH_SERVER_URL = originalServerUrl;
  }
}

test("compatibility requires every API operation used by the shell", () => {
  const paths = compatiblePaths();
  delete paths["/api/agent/mcp"];

  assert.deepEqual(findMissingApiOperations(paths), ["GET /api/agent/mcp"]);
});

test("compatibility requires the memory maintenance endpoint polled by the HUD", () => {
  const paths = compatiblePaths();
  delete paths["/api/agent/memory/status"];

  assert.deepEqual(findMissingApiOperations(paths), ["GET /api/agent/memory/status"]);
});

test("compatibility rejects an API path with the wrong HTTP method", () => {
  const paths = compatiblePaths();
  paths["/api/agent/sessions/{session_id}/messages/stream"] = { get: {} };

  assert.deepEqual(findMissingApiOperations(paths), ["POST /api/agent/sessions/{session_id}/messages/stream"]);
});

test("startup rejects an explicitly configured server missing a shell API operation", async () => {
  const paths = compatiblePaths();
  delete paths["/api/agent/mcp"];

  await assertConfiguredServerIsRejected(paths);
});

test("a server whose health omits the staleness flag is rejected", async () => {
  const originalFetch = globalThis.fetch;
  const originalServerUrl = process.env.SMITH_SERVER_URL;
  process.env.SMITH_SERVER_URL = "http://127.0.0.1:8140";
  // Every operation the shell needs is present — this is exactly the server the
  // shape probe used to wave through: old enough to predate the flag, which is
  // itself the evidence that it is running code from another era.
  globalThis.fetch = async (input) => {
    const url = String(input);
    if (url.endsWith("/api/health")) return Response.json({ status: "ok", version: "0.2.0" });
    if (url.endsWith("/openapi.json")) return Response.json({ paths: compatiblePaths() });
    throw new Error(`Unexpected request: ${url}`);
  };

  try {
    await assert.rejects(ensureLocalServer(), /too old to report whether its code is current/);
  } finally {
    globalThis.fetch = originalFetch;
    if (originalServerUrl === undefined) delete process.env.SMITH_SERVER_URL;
    else process.env.SMITH_SERVER_URL = originalServerUrl;
  }
});

test("configured server URLs with a trailing slash preserve a sub-path prefix", async () => {
  const originalFetch = globalThis.fetch;
  const originalServerUrl = process.env.SMITH_SERVER_URL;
  const requests: string[] = [];
  process.env.SMITH_SERVER_URL = "http://127.0.0.1:8140/smith/";
  globalThis.fetch = async (input) => {
    const url = String(input);
    requests.push(url);
    if (url === "http://127.0.0.1:8140/smith/api/health") return Response.json({ status: "ok", stale: false });
    if (url === "http://127.0.0.1:8140/smith/openapi.json") return Response.json({ paths: compatiblePaths() });
    throw new Error(`Unexpected request: ${url}`);
  };

  try {
    await ensureLocalServer();
    // The third request is the staleness probe, which re-reads /api/health after
    // the API shape checks out — it has to keep the prefix too.
    assert.deepEqual(requests, [
      "http://127.0.0.1:8140/smith/api/health",
      "http://127.0.0.1:8140/smith/openapi.json",
      "http://127.0.0.1:8140/smith/api/health",
    ]);
  } finally {
    globalThis.fetch = originalFetch;
    if (originalServerUrl === undefined) delete process.env.SMITH_SERVER_URL;
    else process.env.SMITH_SERVER_URL = originalServerUrl;
  }
});

test("bare smith never launches a second backend over a stale runtime", async (t) => {
  const originalEnv = process.env;
  process.env = { ...originalEnv, SMITH_REPO_ROOT: "/nonexistent-smith-test-root" };
  delete process.env.SMITH_SERVER_URL;
  t.after(() => {
    process.env = originalEnv;
  });
  t.mock.method(globalThis, "fetch", async (input: RequestInfo | URL) =>
    String(input).endsWith("/api/health")
      ? Response.json({ status: "ok", stale: true, nonce: "already-serving" })
      : Response.json({ paths: compatiblePaths() }),
  );
  await assert.rejects(ensureLocalServer(), /smith daemon restart/);
});

test("ordinary clients cannot adopt a daemon still waiting for launch confirmation", async (t) => {
  const originalEnv = process.env;
  process.env = { ...originalEnv, SMITH_SERVER_URL: "http://127.0.0.1:8140" };
  t.after(() => {
    process.env = originalEnv;
  });
  t.mock.method(globalThis, "fetch", async (url: RequestInfo | URL) =>
    String(url).endsWith("/api/health")
      ? Response.json({ status: "starting", stale: false, nonce: "a".repeat(32) })
      : Response.json({ paths: compatiblePaths() }),
  );
  await assert.rejects(ensureLocalServer(), /waiting for confirmation/);
});

test("scheduler failure is distinct from an identity mismatch and does not block plain chat", async (t) => {
  const { connectDaemon, verifyDaemon } = await import("./dev-server.js");
  const original = process.env;
  process.env = { ...original };
  delete process.env.SMITH_SERVER_URL;
  t.after(() => {
    process.env = original;
  });
  const nonce = "a".repeat(32);
  const health = { status: "degraded", scheduler: "failed", stale: false, nonce };
  t.mock.method(globalThis, "fetch", async (url: RequestInfo | URL) =>
    Response.json(String(url).endsWith("/api/health") ? health : { paths: compatiblePaths() }),
  );
  const plain = await ensureLocalServer();
  assert.equal(plain.started, false);
  assert.match(plain.note ?? "", /scheduler/i);
  await assert.rejects(
    connectDaemon(async () => nonce),
    /scheduler.*restart/i,
  );
  await assert.rejects(verifyDaemon("b".repeat(32)), /identity/);
  health.stale = true;
  await assert.rejects(ensureLocalServer(), /older than the working tree/);
});

test("scheduler delays are not reported as a dead worker", async (t) => {
  const original = process.env;
  process.env = { ...original, SMITH_SERVER_URL: "http://127.0.0.1:8140" };
  t.after(() => {
    process.env = original;
  });
  const health = { status: "degraded", stale: false, scheduler: "memory_overdue" };
  t.mock.method(globalThis, "fetch", async (url: RequestInfo | URL) =>
    Response.json(String(url).endsWith("/api/health") ? health : { paths: compatiblePaths() }),
  );
  assert.match((await ensureLocalServer()).note ?? "", /memory maintenance.*overdue/i);
  health.scheduler = "dispatch_overdue";
  assert.match((await ensureLocalServer()).note ?? "", /polling.*overdue/i);
  health.scheduler = "retrying";
  assert.match((await ensureLocalServer()).note ?? "", /retrying/i);
  health.scheduler = "memory_retrying";
  assert.match((await ensureLocalServer()).note ?? "", /memory maintenance.*retrying/i);
});

test("the contract covers the actual doctor, steering and both kinds of side chat POSTs", async (t) => {
  const { runDoctorProbe, steerSession, createSideSession, promoteSideSession } = await import("./api.js");
  const url = "http://127.0.0.1:8140";
  const required: string[] = [];
  t.mock.method(globalThis, "fetch", async (input: string, init?: RequestInit) => {
    const path = new URL(input).pathname.replace("/parent/", "/{session_id}/").replace("/child/", "/{side_id}/");
    required.push(`${init?.method} ${path}`);
    return Response.json({});
  });
  await runDoctorProbe(url);
  await steerSession(url, "parent", "question");
  await createSideSession(url);
  await createSideSession(url, "parent");
  await promoteSideSession(url, "child");
  const missing = findMissingApiOperations({});
  assert.equal(new Set(required).size, 5);
  for (const operation of required) assert.ok(missing.includes(operation), operation);
});

test("an owned temporary server that exited by signal is not signalled again", async (t) => {
  const env = process.env;
  const root = mkdtempSync(path.join(os.tmpdir(), "smith-owned-"));
  t.after(() => {
    process.env = env;
    t.mock.restoreAll();
    syncBuiltinESMExports();
    rmSync(root, { recursive: true, force: true });
  });
  mkdirSync(path.join(root, "server/app"), { recursive: true });
  writeFileSync(path.join(root, "server/app/main.py"), "");
  process.env = { ...env, SMITH_REPO_ROOT: root };
  delete process.env.SMITH_SERVER_URL;
  const child = Object.assign(new EventEmitter(), { pid: 99999999, exitCode: null, signalCode: null as string | null });
  const sent: string[] = [];
  let nonce: string | undefined;
  t.mock.method(net, "createServer", () =>
    Object.assign(new EventEmitter(), {
      unref() {},
      listen: (_port: number, _host: string, ready: () => void) => ready(),
      close: (closed: () => void) => closed(),
    }),
  );
  t.mock.method(childProcess, "spawn", (_cmd: string, _args: string[], options: childProcess.SpawnOptions) => {
    nonce = options.env?.SMITH_SERVER_NONCE;
    return child;
  });
  t.mock.method(process, "kill", (_pid: number, signal: string) => {
    sent.push(signal);
    child.signalCode = signal;
    queueMicrotask(() => child.emit("exit", null, signal));
    return true;
  });
  syncBuiltinESMExports();
  t.mock.method(globalThis, "fetch", async (input: string) => {
    if (!nonce) throw new Error("not listening");
    if (input.endsWith("/api/health")) return Response.json({ nonce, status: "ok", stale: false });
    return Response.json({ paths: compatiblePaths() });
  });
  assert.equal((await ensureLocalServer()).started, true);
  await stopOwnedServer();
  await stopOwnedServer();
  assert.deepEqual(sent, ["SIGTERM"]);
});
