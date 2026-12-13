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

test("undo reads a preview before applying and reports partial changes by file", async (t) => {
  const { store, bridge } = connected();
  store.getState().set({ currentSession: session });
  const methods: string[] = [];
  t.mock.method(globalThis, "fetch", async (input: string, init?: RequestInit) => {
    methods.push(init?.method ?? "GET");
    if (String(input).includes("/rewind/preview")) {
      return Response.json({
        run_id: "complete-id",
        preview_token: "proof",
        files: [{ path: "a", status: "ready", action: "restore", diff: "+previous", reason: "" }],
      });
    }
    assert.deepEqual(JSON.parse(String(init?.body)), {
      run_id: "complete-id",
      preview_token: "proof",
      confirm_legacy: false,
    });
    return Response.json({
      rewound: false,
      run_id: "complete-id",
      restored_files: ["a"],
      deleted_files: [],
      failed_files: ["b"],
      conflict_files: ["c"],
    });
  });
  await bridge.applyRewind();
  assert.deepEqual(methods, []);
  await bridge.rewindCurrentSession("complete");
  assert.deepEqual(methods, ["GET"]);
  assert.match(JSON.stringify(store.getState().transcript), /\+previous/);
  await bridge.applyRewind();
  await bridge.applyRewind();
  assert.deepEqual(methods, ["GET", "POST"]);
  const transcript = JSON.stringify(store.getState().transcript);
  assert.match(transcript, /restored · a/);
  assert.match(transcript, /failed · b/);
  assert.match(transcript, /conflict · c/);
});


test("a started resume that fails restores the useful reply in the terminal", async (t) => {
  const { store, bridge } = connected();
  t.mock.method(globalThis, "fetch", async (input: string) => {
    const url = String(input);
    if (url.endsWith("/messages")) {
      return Response.json([
        { id: "u", role: "user", content: "question" },
        { id: "a", role: "assistant", content: "old answer" },
      ]);
    }
    if (url.endsWith("/resume")) {
      return new Response(
        'event: run_started\ndata: {"run_id":"run"}\n\nevent: message\ndata: {"text":"new draft"}\n\nevent: done\ndata: {"status":"failed","run_id":"run","reason":"execution_error"}\n\n',
        { headers: { "Content-Type": "text/event-stream" } },
      );
    }
    if (url.endsWith("/sessions")) return Response.json([session]);
    return Response.json({ run_id: "run", session_id: "s1", status: "incomplete" });
  });
  await bridge.resumeRun("run");
  const turn = store.getState().transcript.find((entry) => entry.kind === "turn");
  assert.equal(turn?.assistantText, "old answer");
  assert.equal(store.getState().recoverableRunId, "run");
});
