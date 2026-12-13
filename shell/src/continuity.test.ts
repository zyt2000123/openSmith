import assert from "node:assert/strict";
import test from "node:test";
import { NodeBridge } from "./bridge.js";
import { createAppStore } from "./store.js";

const session = { id: "s1", agent_id: "smith", title: "project", created_at: "now", message_count: 2 };

function connected() {
  const store = createAppStore();
  store.getState().set({
    baseUrl: "http://127.0.0.1:8140",
    agent: { id: "smith", name: "Smith", role: "agent" },
    sessions: [session],
  });
  return { store, bridge: new NodeBridge(store) };
}

test("changing sessions drops a retained resume target", async (t) => {
  const { store, bridge } = connected();
  store.getState().set({ recoverableRunId: "run-A" });
  t.mock.method(globalThis, "fetch", async () => Response.json([]));
  await bridge.resumeSession(session);
  assert.equal(store.getState().currentSession?.id, "s1");
  assert.equal(store.getState().recoverableRunId, null);
});

test("bare resume discovers project runs on cold start without creating a turn", async (t) => {
  const { store, bridge } = connected();
  const urls: string[] = [];
  t.mock.method(globalThis, "fetch", async (input: string) => {
    urls.push(String(input));
    return Response.json([]);
  });
  await bridge.resumeRun();
  assert.equal(urls.length, 1);
  assert.equal(new URL(urls[0]).searchParams.get("working_dir"), process.cwd());
  assert.equal(
    store.getState().transcript.some((entry) => entry.kind === "turn"),
    false,
  );
});
