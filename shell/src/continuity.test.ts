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

const projectRun = {
  run_id: "0123456789abcdef0123456789abcdef",
  session_id: session.id,
  status: "incomplete",
  title: "Recover the report",
  reason: "rate_limited",
  updated_at: "2026-01-01T10:00:00Z",
  resumable: true,
  resume_blocked: null,
  file_count: 2,
  edited_count: 1,
  conflict_count: 1,
  unavailable_count: 0,
  verification: "unknown" as const,
  test_runner: null,
  test_exit_code: null,
};

test("cold launch shows the local task without fetching messages or opening a model stream", async (t) => {
  const { store, bridge } = connected();
  const routes: string[] = [];
  store.getState().set({ config: { configured: true } as NonNullable<ReturnType<typeof store.getState>["config"]> });
  t.mock.method(globalThis, "fetch", async (input: string) => {
    const url = new URL(input);
    routes.push(url.pathname);
    if (url.pathname.endsWith("ensure")) return Response.json(store.getState().agent);
    if (url.pathname.endsWith("continuity")) {
      assert.equal(url.searchParams.get("working_dir"), process.cwd());
      return Response.json([{ ...projectRun, title: "Recover\u001b[2J the report" }]);
    }
    return Response.json([]);
  });
  await bridge.hydrateShell(store.getState().baseUrl);
  assert.equal(store.getState().projectRuns?.[0]?.title, "Recover the report");
  assert.equal(store.getState().panel, "welcome");
  assert.equal(store.getState().currentSession, null);
  assert.ok(!routes.some((path) => /messages|resume|stream/.test(path)));
});

test("bare resume discovers the selected session only and submits the resolved ID and working directory", async (t) => {
  const { store, bridge } = connected();
  store.getState().set({ currentSession: session });
  const posted: unknown[] = [];
  t.mock.method(globalThis, "fetch", async (input: string, init?: RequestInit) => {
    const url = new URL(input);
    if (url.pathname.endsWith("continuity")) {
      assert.equal(url.searchParams.get("session_id"), "s1");
      return Response.json([projectRun]);
    }
    if (url.pathname.endsWith("/resume")) {
      posted.push([url.pathname, JSON.parse(String(init?.body))]);
      return new Response(
        `event: run_started\ndata: {"run_id":"${projectRun.run_id}"}\n\nevent: message\ndata: {"text":"answer"}\n\nevent: done\ndata: {"status":"completed","run_id":"${projectRun.run_id}","reply_replaced":true}\n\n`,
      );
    }
    if (url.pathname.endsWith("sessions")) return Response.json([session]);
    assert.equal(url.searchParams.get("working_dir"), process.cwd());
    return Response.json(projectRun);
  });
  await bridge.resumeRun();
  await bridge.resumeRun(projectRun.run_id.slice(0, 10));
  assert.deepEqual(
    posted,
    Array.from({ length: 2 }, () => [
      `/api/agent/runs/${projectRun.run_id}/resume`,
      { working_dir: process.cwd(), session_id: "s1" },
    ]),
  );
});

test("a stale recovery target never loads an unrelated conversation", async (t) => {
  const { store, bridge } = connected();
  store.getState().set({ currentSession: session, recoverableRunId: projectRun.run_id });
  const urls: string[] = [];
  t.mock.method(globalThis, "fetch", async (input: string) => {
    urls.push(input);
    return Response.json({ ...projectRun, session_id: "s2" });
  });
  await bridge.resumeRun();
  assert.equal(urls.length, 1);
  assert.equal(store.getState().currentSession?.id, session.id);
  assert.match(store.getState().statusLine, /session/);
});

test("a completed or superseded run shows a reason and issues no resume POST", async (t) => {
  const { store, bridge } = connected();
  const reason = "This session has a newer user turn";
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (_input: string, init?: RequestInit) => {
    calls.push(init?.method ?? "GET");
    return Response.json([{ ...projectRun, resumable: false, resume_blocked: reason }]);
  });
  await bridge.resumeRun();
  assert.deepEqual(calls, ["GET"]);
  assert.match(store.getState().statusLine, /newer user turn/);
});

test("viewing changes is read only and never grants undo consent", async (t) => {
  const { store, bridge } = connected();
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (input: string, init?: RequestInit) => {
    const url = new URL(input);
    calls.push([init?.method, url.pathname].join(" "));
    return Response.json({
      run_id: projectRun.run_id,
      files: [{ path: "doc.md", existed: true, status: "conflict", edited: true, diff: "-old\n+manual" }],
    });
  });
  await bridge.openProjectRun(projectRun, "changes");
  await bridge.applyRewind();
  assert.deepEqual(calls, [`GET /api/agent/runs/${projectRun.run_id}/changes`]);
  assert.match(JSON.stringify(store.getState().transcript), /\+manual/);
});
