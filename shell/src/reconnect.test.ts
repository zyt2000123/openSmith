import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";

import { fetchMemoryMaintenance } from "./api.js";
import { NodeBridge } from "./bridge.js";
import { prepareSubmission, runShellCommand } from "./commands.js";
import { connectDaemon, DEFAULT_SERVER_URL, REQUIRED_API_OPERATIONS } from "./dev-server.js";
import { createAppStore, createEmptyChannelState } from "./store.js";

function fixtureForTest(t: TestContext) {
  const env = process.env;
  process.env = { ...env, SMITH_SERVER_URL: DEFAULT_SERVER_URL };
  t.after(() => {
    process.env = env;
  });
  const store = createAppStore();
  const bridge = new NodeBridge(store);
  const getState = store.getState;
  const paths: Record<string, Record<string, object>> = {};
  for (const { path, method } of REQUIRED_API_OPERATIONS) {
    paths[path] ??= {};
    paths[path][method.toLowerCase()] = {};
  }
  const requests: string[] = [];
  const health = { status: "ok", stale: false, nonce: "a".repeat(32), scheduler: "running" };
  const config = { configured: true, provider: "openai", model: "mock", routes: {}, models: {}, timeout_profiles: {} };
  const fixture = { health, config, failedProfile: false };
  t.mock.method(globalThis, "fetch", async (input: string, init?: RequestInit) => {
    const { pathname } = new URL(input);
    if (pathname === "/openapi.json") return Response.json({ paths });
    if (pathname === "/api/health") return Response.json(health);
    requests.push(`${init?.method ?? "GET"} ${pathname}`);
    if (pathname === "/api/config/llm") return Response.json(config);
    if (pathname === "/api/agent/ensure") {
      if (fixture.failedProfile) return new Response("profile unavailable", { status: 503 });
      return Response.json({ id: "smith", name: "Smith", role: "Smith" });
    }
    if (pathname.endsWith("/stream")) return new Response("mock stream", { status: 409 });
    return Response.json([]);
  });
  const reconnect = () => runShellCommand("/reconnect", { bridge, getState, exit: () => {} });
  return { bridge, getState, requests, reconnect, fixture };
}

test("a failed plain reconnect revokes the old session even when profile loading fails after health", async (t) => {
  const { bridge, getState, fixture, requests, reconnect } = fixtureForTest(t);
  await bridge.boot();
  assert.ok(getState().agent);
  fixture.failedProfile = true;
  await reconnect();
  assert.match(getState().statusLine, /profile unavailable/);
  requests.length = 0;
  assert.equal(await bridge.sendMessage("do not send"), false);
  await bridge.runDoctor("/tmp");
  assert.equal(requests.length, 0);
  fixture.failedProfile = false;
  fixture.health.stale = true;
  await reconnect();
  assert.match(getState().statusLine, /older/);
  assert.equal(getState().baseUrl, "");
  fixture.health.stale = false;
  await reconnect();
  assert.equal(getState().baseUrl, DEFAULT_SERVER_URL);
});

test("degraded setup preserves a separate warning and restores a chat draft after save", async (t) => {
  const { bridge, getState, fixture, reconnect } = fixtureForTest(t);
  await bridge.boot();
  fixture.config.configured = false;
  fixture.health.status = "degraded";
  fixture.health.scheduler = "failed";
  const connecting = reconnect();
  getState().set({ inputValue: "keep my draft" });
  await connecting;
  assert.equal(getState().mode, "setup");
  assert.match(getState().statusLine, /initial setup/i);
  assert.match(getState().welcomeNotice?.text ?? "", /scheduler/i);
  getState().set({ inputValue: "secret setup value" });
  fixture.config.configured = true;
  await bridge.saveConfig({});
  assert.equal(getState().inputValue, "keep my draft");
  assert.match(getState().welcomeNotice?.text ?? "", /scheduler/i);
  fixture.health.status = "ok";
  await reconnect();
  assert.equal(getState().welcomeNotice, null);
});

test("daemon reconnect blocks both channels, old HUD polls and approvals, preserving drafts and history", async (t) => {
  const { bridge, getState, fixture, requests, reconnect } = fixtureForTest(t);
  let owner = fixture.health.nonce;
  await connectDaemon(async () => owner, true);
  await bridge.boot();
  const session = { id: "existing", title: "main", agent_id: "smith", created_at: "", message_count: 1 };
  const side = createEmptyChannelState({ ...session, session_kind: "side", id: "side" });
  getState().set({ panel: "chat", currentSession: session, backgroundChannel: side });
  getState().pushTurn("history");
  bridge.enqueueMessage("queued");
  const transcript = getState().transcript;
  const previousUrl = getState().baseUrl;
  requests.length = 0;
  fixture.health.nonce = "b".repeat(32);
  // The request already holds a URL and is asynchronously reading its token.
  const pendingHud = assert.rejects(fetchMemoryMaintenance(previousUrl), /reconnect/);
  const connecting = reconnect();
  getState().set({ inputValue: "  still typing  " });
  assert.equal(getState().baseUrl, "");
  assert.equal(await bridge.sendMessage("too early"), false);
  await Promise.all([connecting, pendingHud]);
  assert.match(getState().welcomeNotice?.text ?? "", /identity changed/);
  assert.equal(getState().agent, null);
  for (const input of ["  draft  ", "/queue another", "/side question", "/config", "/skill git inspect"]) {
    getState().set({ inputValue: input });
    assert.equal(prepareSubmission(getState(), input, "welcome", false, [], 0), undefined);
    assert.equal(getState().inputValue, input);
    assert.match(getState().statusLine, /Ctrl\+R/);
    assert.deepEqual(getState().inputHistory, []);
  }
  getState().set({ inputValue: "  still typing  " });
  assert.equal(prepareSubmission(getState(), "/reconnect", "welcome", false, [], 0)?.command, "/reconnect");
  assert.equal(await bridge.sendMessage("main"), false);
  assert.equal(await bridge.sendMessage("side", undefined, "side"), false);
  assert.equal(await bridge.steerMessage("steer"), false);
  assert.equal(await bridge.openSideChat("question"), false);
  assert.equal(await bridge.promoteSideChat(), false);
  await bridge.refreshSkills();
  await bridge.openRunExplorer();
  await assert.rejects(fetchMemoryMaintenance(previousUrl));
  getState().set({
    pendingApproval: {
      runId: "r",
      approvalId: "a",
      tool: "shell",
      reason: "confirm",
      level: "execute",
      arguments: {},
    },
  });
  await bridge.resolveApproval(true);
  assert.equal(getState().pendingApproval?.approvalId, "a");
  getState().set({ pendingApproval: null });
  assert.equal(requests.length, 0);
  assert.equal(getState().inputValue, "  still typing  ");
  assert.equal(getState().transcript, transcript);
  assert.equal(getState().backgroundChannel?.session?.id, "side");
  assert.equal(getState().queuedMessages[0]?.text, "queued");
  owner = fixture.health.nonce;
  await reconnect();
  assert.equal(getState().inputValue, "  still typing  ");
  assert.equal(getState().currentSession?.id, "existing");
  assert.equal(getState().panel, "chat");
  assert.equal(
    requests.some((path) => path.endsWith("/stream")),
    false,
  );
  bridge.removeLatestQueuedMessage();
  assert.equal(await bridge.sendMessage("explicit retry"), true);
  assert.ok(requests.includes("POST /api/agent/sessions/existing/messages/stream"));
});
