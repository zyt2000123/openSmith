"""Smoke the settings API and both model protocols over a real loopback socket."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.config import router
from app.services.config_service import ConfigService
from common.yaml_utils import save_yaml
from engine.llm.model_config import build_llm_client, resolve_llm_config


@pytest.fixture
def relay():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def reply(self, obj):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(obj).encode())

        def do_GET(self):
            seen.append((self.path, self.headers))
            self.reply({"data": [{"id": "demo"}]})

        def do_POST(self):
            seen.append((self.path, self.headers))
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body.get("model") in {"planner", "coder"}:
                model = body["model"]
                step = sum(m["role"] == "tool" for m in body["messages"])
                if step < 2:
                    name, args = ("list_dir", {"path": "."}) if not step else (
                        "write_file", {"path": model + ".txt", "content": model},
                    )
                    call = {"id": f"{model}{step}", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)}}
                    self.reply({"choices": [{"message": {"content": None, "tool_calls": [call]},
                                               "finish_reason": "tool_calls"}]})
                else:
                    self.reply({"choices": [{"message": {"content": "done: " + model}, "finish_reason": "stop"}]})
            elif self.path == "/v1/messages":
                self.reply({"type": "message", "content": [{"type": "text", "text": "OK"}], "stop_reason": "end_turn"})
            elif body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
            else:
                self.reply({"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", seen
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.asyncio
async def test_keyless_setup_discovery_and_real_inference(isolate_runtime_data_dir, relay, monkeypatch):
    origin, seen = relay
    monkeypatch.setenv("AGENTSMITH_LLM_API_KEY", "never-send-this")
    save_yaml(isolate_runtime_data_dir / "llm-endpoints.yaml", {"trusted_endpoints": [
        {"origin": origin, "allow_http": True},
    ]})
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as api:
        assert api.post("/api/config/llm", json={"network": {"trusted_endpoints": []}}).status_code == 422
        response = api.post("/api/config/llm", json={"base_url": origin + "/v1", "model": "demo"})
        assert response.status_code == 200, response.text
        assert response.json()["configured"] and not response.json()["effective"]["has_api_key"]
        assert api.get("/api/config/llm/models").json() == {"models": ["demo"]}
    messages = [{"role": "user", "content": "ping"}]
    for provider in ("openai", "anthropic"):
        client = build_llm_client(resolve_llm_config({"llm": {"provider": provider, "base_url": origin + ("/v1" if provider == "openai" else "")}}))
        try:
            assert (await client.chat(messages)).text == "OK"
            if provider == "openai":
                assert "".join([s async for s in client.chat_stream(messages)]) == "OK"
        finally:
            await client.close()
    assert [path for path, _ in seen] == ["/v1/models", "/v1/chat/completions", "/v1/chat/completions", "/v1/messages"]
    assert all("authorization" not in headers and "x-api-key" not in headers for _, headers in seen)


@pytest.mark.asyncio
async def test_discovery_uses_only_bound_key(isolate_runtime_data_dir, relay):
    origin, seen = relay
    save_yaml(isolate_runtime_data_dir / "llm-endpoints.yaml", {"trusted_endpoints": [
        {"origin": origin, "allow_http": True, "api_key": "dedicated"},
    ]})
    svc = ConfigService()
    public = svc.set_llm_config(updates={"base_url": origin, "model": "demo"})
    assert "dedicated" not in repr(public)
    await svc.list_relay_models()
    assert seen[0][1]["authorization"] == "Bearer dedicated"


def test_endpoint_cli_local_consent_and_test(monkeypatch, isolate_runtime_data_dir, relay, capsys):
    from app import endpoint

    origin, seen = relay
    path = isolate_runtime_data_dir / "llm-endpoints.yaml"
    monkeypatch.setattr(endpoint.sys.stdin, "isatty", lambda: False)
    assert endpoint.main(["add", origin]) != 0
    assert not path.exists()
    monkeypatch.setattr(endpoint.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "TRUST")
    assert endpoint.main(["add", origin]) != 0
    assert not path.exists()
    monkeypatch.setattr("builtins.input", lambda _: "TRUST HTTP")
    monkeypatch.setattr(endpoint, "getpass", lambda _: "private-only")
    assert endpoint.main(["add", origin, "--key"]) == 0
    assert path.stat().st_mode & 0o777 == 0o600
    assert endpoint.main(["list"]) == 0
    assert not seen
    ConfigService().set_llm_config(updates={"base_url": origin + "/v1", "model": "demo"})
    assert endpoint.main(["test"]) == 0
    assert seen[-1][1]["authorization"] == "Bearer private-only"
    assert endpoint.main(["remove", origin]) == 0
    assert endpoint.main(["test"]) != 0
    assert len(seen) == 1
    logs = capsys.readouterr()
    assert "private-only" not in logs.out + logs.err


def test_private_secret_cannot_be_saved_as_cloud_key(isolate_runtime_data_dir, relay):
    from fastapi import HTTPException

    origin, _ = relay
    save_yaml(isolate_runtime_data_dir / "llm-endpoints.yaml", {"trusted_endpoints": [
        {"origin": origin, "allow_http": True},
    ]})
    for patch in ({"base_url": origin, "api_key": "accidental"},
                  {"routes": {"gate": {"base_url": origin, "api_key": "accidental"}}},
                  {"models": {"fast": {"base_url": origin, "api_key": "accidental"}}}):
        with pytest.raises(HTTPException, match="smith endpoint"):
            ConfigService().set_llm_config(updates=patch)
    assert not (isolate_runtime_data_dir / "config.yaml").exists()


def test_revoked_config_stays_editable_without_network(isolate_runtime_data_dir, relay):
    origin, seen = relay
    path = isolate_runtime_data_dir / "llm-endpoints.yaml"
    save_yaml(path, {"trusted_endpoints": [{"origin": origin, "allow_http": True}]})
    svc = ConfigService()
    svc.set_llm_config(updates={"base_url": origin, "model": "demo"})
    path.unlink()
    assert not svc.get_llm_config()["configured"]
    assert svc.set_llm_config(updates={"base_url": "https://8.8.8.8/v1", "api_key": "cloud"})["configured"]
    assert not seen


@pytest.mark.asyncio
async def test_local_tls_ca_and_hostname_verification(isolate_runtime_data_dir, monkeypatch):
    import shutil
    import ssl
    import subprocess

    import httpx
    from fastapi import HTTPException

    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl required for an ephemeral TLS identity")
    root = isolate_runtime_data_dir
    pem = root / "tls.pem"
    key = root / "tls.key"
    subprocess.run([
        openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
        "-keyout", str(key), "-out", str(pem),
    ], check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem, key)
    names = []
    context.set_servername_callback(lambda sock, name, ctx: names.append(name))
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers["host"])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data":[{"id":"tls"}]}')

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            for host, ca in [("localhost", False), ("127.0.0.1", True), ("localhost", True)]:
                origin = f"https://{host}:{server.server_port}"
                entry = {"origin": origin}
                if ca:
                    entry["ca_file"] = str(pem)
                save_yaml(root / "llm-endpoints.yaml", {"trusted_endpoints": [entry]})
                save_yaml(root / "config.yaml", {"llm": {"base_url": origin, "model": "tls"}})
                if host == "localhost" and ca:
                    assert await ConfigService().list_relay_models() == {"models": ["tls"]}
                else:
                    with pytest.raises(HTTPException) as err:
                        await ConfigService().list_relay_models()
                    assert isinstance(err.value.__cause__, httpx.ConnectError)
            assert names[-1] == "localhost"
            assert seen == [f"localhost:{server.server_port}"]
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.asyncio
async def test_mode_gateway_smoke_real_tools_and_stream(isolate_runtime_data_dir, relay, tmp_path, monkeypatch):
    """Same malicious write request: Plan must not do it; Auto may create a new text file."""
    import asyncio
    import httpx
    from app.infrastructure.auth import get_local_token
    from app.main import app
    from app.services.engine_runtime import close_shared_llm_clients
    from common.database import close_db

    root = isolate_runtime_data_dir
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.delenv("AGENT_SMITH_RECORD_LLM", raising=False)
    origin, seen = relay
    save_yaml(root / "llm-endpoints.yaml", {"trusted_endpoints": [{"origin": origin, "allow_http": True}]})
    save_yaml(root / "config.yaml", {"llm": {
        "base_url": origin + "/v1", "provider": "openai", "model": "demo", "stream": False,
        "models": {"read": {"model": "planner"}, "implement": {"model": "coder"}},
    }})
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Authorization": "Bearer " + get_local_token()}) as api:
            session = (await api.post("/api/agent/sessions", json={"title": "Mode smoke"})).json()
            url = f"/api/agent/sessions/{session['id']}/messages/stream"
            for mode, profile, model in [("plan", "read", "planner"), ("auto", "implement", "coder")]:
                async with asyncio.timeout(15):
                    response = await api.post(url, json={
                        "content": "Create a text file", "working_dir": str(work),
                        "approval_mode": mode, "mode_profile": profile,
                    })
                assert response.status_code == 200
                assert "event: done" in response.text and '"status": "completed"' in response.text, response.text[-1000:]
                assert "done: " + model in response.text
                assert "event: approval_required" not in response.text
                assert not (work / "planner.txt").exists()
            assert (work / "coder.txt").read_text() == "coder"
            assert all("Authorization" not in headers for _, headers in seen)
    finally:
        await close_shared_llm_clients()
        await close_db()


@pytest.mark.asyncio
async def test_plan_approval_only_for_latest_completed_reply(isolate_runtime_data_dir, relay, tmp_path, monkeypatch):
    import httpx
    from app.infrastructure.auth import get_local_token
    from app.infrastructure.repositories.session_repo import SessionRepo
    from app.main import app
    from app.services.engine_runtime import close_shared_llm_clients
    from common.database import close_db

    origin, seen = relay
    monkeypatch.delenv("AGENT_SMITH_RECORD_LLM", raising=False)
    root = isolate_runtime_data_dir
    save_yaml(root / "llm-endpoints.yaml", {"trusted_endpoints": [{"origin": origin, "allow_http": True}]})
    save_yaml(root / "config.yaml", {"llm": {"base_url": origin + "/v1", "model": "demo", "provider": "openai", "stream": False}})
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Authorization": "Bearer " + get_local_token()}) as api:
            sid = (await api.post("/api/agent/sessions", json={"title": "Approval smoke"})).json()["id"]
            url = f"/api/agent/sessions/{sid}/messages/stream"
            body = {"working_dir": str(tmp_path), "content": "Propose a plan", "approval_mode": "plan"}
            await api.post(url, json=body)
            reply = (await SessionRepo().get_recent_messages(sid, 1))[0]
            assert reply["kind"] == "plan"
            approved = {"working_dir": str(tmp_path), "content": "Implement the plan", "approved_plan_id": reply["id"]}
            assert (await api.post(url, json={**approved, "approved_plan_id": "wrong"})).status_code == 409
            assert (await api.post(url, json={**approved, "approval_mode": "auto"})).status_code == 422
            assert '"status": "completed"' in (await api.post(url, json=approved)).text
            assert (await api.post(url, json=approved)).status_code == 409
            assert len(seen) == 2
    finally:
        await close_shared_llm_clients()
        await close_db()


def test_environment_private_route_cannot_save_an_accidental_key(isolate_runtime_data_dir, monkeypatch):
    from fastapi import HTTPException

    origin = "http://127.0.0.1:8042"
    save_yaml(isolate_runtime_data_dir / "llm-endpoints.yaml", {"trusted_endpoints": [
        {"origin": origin, "allow_http": True},
    ]})
    monkeypatch.setenv("AGENTSMITH_LLM_BASE_URL", origin)
    with pytest.raises(HTTPException, match="smith endpoint"):
        ConfigService().set_llm_config(updates={"api_key": "wrong-place"})
    assert not (isolate_runtime_data_dir / "config.yaml").exists()


@pytest.mark.asyncio
async def test_competing_approvals_create_only_one_user_turn(isolate_runtime_data_dir):
    import asyncio
    import httpx
    from app.infrastructure.auth import get_local_token
    from app.infrastructure.repositories.session_repo import SessionRepo
    from app.main import app
    from common.database import close_db

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Authorization": "Bearer " + get_local_token()}) as api:
            sid = (await api.post("/api/agent/sessions", json={"title": "Race"})).json()["id"]
        repo = SessionRepo()
        question = await repo.add_message(sid, "user", "plan")
        plan = await repo.add_message(sid, "assistant", "plan", kind="plan", parent_message_id=question["id"])
        outcomes = await asyncio.gather(*[
            repo.add_message(sid, "user", "approve", approved_plan_id=plan["id"]) for _ in range(2)
        ], return_exceptions=True)
        assert sum(isinstance(result, ValueError) for result in outcomes) == 1
        assert len(await repo.get_recent_messages(sid, 10)) == 3
    finally:
        await close_db()
