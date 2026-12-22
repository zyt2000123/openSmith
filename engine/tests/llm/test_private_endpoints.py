"""Private model policy must fail closed, including between validation and send."""
from __future__ import annotations

import socket

import httpx
import pytest

from common.sensitive_rules import runtime_credential_paths
from common.yaml_utils import YamlConfigError, save_yaml
from engine.llm.model_config import build_llm_client, interactive_settings, resolve_llm_config


def configure(root, origin="http://127.0.0.1:8079", **options):
    rule = {"origin": origin, **options}
    if origin.startswith("http:"):
        rule.setdefault("allow_http", True)
    save_yaml(root / "llm-endpoints.yaml", {"trusted_endpoints": [rule]})
    save_yaml(root / "config.yaml", {"llm": {
        "base_url": origin + "/v1", "model": "local", "api_key": "cloud-only",
        "routes": {"gate": {"api_key": "gate-only"}},
        "models": {"fast": {"model": "small", "api_key": "profile-only"}},
    }})


def test_local_keyless_overrides_all_inherited_keys(isolate_runtime_data_dir, monkeypatch):
    root = isolate_runtime_data_dir
    configure(root)
    monkeypatch.setenv("AGENTSMITH_LLM_API_KEY", "env-only")
    for opts in ({}, {"usage": "gate"}, {"usage": "background"}, {"model_profile": "fast"}):
        assert resolve_llm_config(**opts)["api_key"] == ""
    _, status = interactive_settings()
    assert status["configured"] and not status["has_api_key"]
    assert "cloud-only" not in str(status)
    assert root / "llm-endpoints.yaml" in runtime_credential_paths(root)


@pytest.mark.parametrize("provider,header,expected", [
    ("openai", "Authorization", "Bearer dedicated"), ("anthropic", "x-api-key", "dedicated"),
])
@pytest.mark.asyncio
async def test_dedicated_credentials(isolate_runtime_data_dir, provider, header, expected):
    configure(isolate_runtime_data_dir, "https://[fd12::1]:8443", api_key="dedicated")
    selected = resolve_llm_config({"llm": {"provider": provider}})
    client = build_llm_client(selected)
    try:
        assert client.adapter._http.headers[header] == expected
        assert "dedicated" not in repr(interactive_settings()[1])
    finally:
        await client.close()


@pytest.mark.parametrize("origin", [
    "http://169.254.169.254", "http://100.100.100.200", "https://[fd00:ec2::254]",
    "http://0.0.0.0", "http://[::]", "http://224.0.0.1", "http://[fe80::1]",
    "http://[::ffff:169.254.169.254]", "http://198.18.0.1", "http://192.0.2.1",
    "https://8.8.8.8", "http://8.8.8.8", "http://127.0.0.1:0", "http://[::1%25lo]",
    "http://user:pass@127.0.0.1", "http://127.0.0.1/path", "http://127.0.0.1?bad",
    "http://127.0.0.1#bad", "http://127.0.0.1\\@localhost", "http://*.internal",
])
def test_trust_cannot_authorize_unsafe_destinations(isolate_runtime_data_dir, origin):
    configure(isolate_runtime_data_dir, origin)
    with pytest.raises(YamlConfigError):
        build_llm_client(resolve_llm_config())


@pytest.mark.parametrize("options", [
    {"allow_http": False}, {"allow_http": "true"}, {"verify": False},
    {"api_key": "bad\r\nheader"}, {"ca_file": "ignored.pem"},
])
def test_malformed_trust_is_rejected(isolate_runtime_data_dir, options):
    configure(isolate_runtime_data_dir, **options)
    with pytest.raises(YamlConfigError):
        build_llm_client(resolve_llm_config())


def test_no_session_grants_and_exact_origin(isolate_runtime_data_dir):
    root = isolate_runtime_data_dir
    configure(root)
    for origin in ("http://127.0.0.1:8080", "https://127.0.0.1:8079", "http://localhost:8079"):
        override = {"llm": {"base_url": origin, "network": {"trusted_endpoints": [{"origin": origin}]}}}
        with pytest.raises(YamlConfigError):
            build_llm_client(resolve_llm_config(override))


def dns(monkeypatch, *addresses):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in addresses
    ])


@pytest.mark.asyncio
async def test_transport_revalidates_pins_and_revocation(isolate_runtime_data_dir, monkeypatch):
    root = isolate_runtime_data_dir
    configure(root, "https://gateway.internal:8443", addresses=["10.0.0.9"])
    dns(monkeypatch, "10.0.0.9")
    client = build_llm_client(resolve_llm_config())
    sent = []

    async def capture(self, request):
        sent.append((request.url.host, request.headers["host"], request.extensions.get("sni_hostname")))
        return httpx.Response(200, json={})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", capture)
    try:
        await client.adapter._http.get("/models")
        assert sent == [("10.0.0.9", "gateway.internal:8443", "gateway.internal")]
        for answers in [("10.0.0.8",), ("127.0.0.1",), ("10.0.0.9", "8.8.8.8"), ()]:
            dns(monkeypatch, *answers)
            with pytest.raises(httpx.RequestError):
                await client.adapter._http.get("/models")
        dns(monkeypatch, "10.0.0.9")
        (root / "llm-endpoints.yaml").unlink()
        with pytest.raises(httpx.RequestError):
            await client.adapter._http.get("/models")
        assert len(sent) == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_public_dns_cannot_change_to_private_on_send(monkeypatch):
    dns(monkeypatch, "8.8.8.8")
    client = build_llm_client({"base_url": "https://relay.example", "model": "m", "api_key": "public"})

    async def unexpected(self, request):
        pytest.fail("transport reached despite target change")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected)
    dns(monkeypatch, "192.168.0.1")
    try:
        with pytest.raises(httpx.RequestError):
            await client.adapter._http.get("/models")
    finally:
        await client.close()


@pytest.mark.parametrize("unsafe", ["mode", "link", "duplicate"])
def test_unsafe_policy_file(isolate_runtime_data_dir, unsafe):
    root = isolate_runtime_data_dir
    configure(root)
    path = root / "llm-endpoints.yaml"
    if unsafe == "mode":
        path.chmod(0o644)
    elif unsafe == "link":
        path.symlink_to(path.rename(root / "other.yaml"))
    else:
        rule = {"origin": "https://127.0.0.1"}
        save_yaml(path, {"trusted_endpoints": [rule, rule]})
    with pytest.raises(YamlConfigError):
        resolve_llm_config()


@pytest.mark.asyncio
async def test_http_errors_do_not_log_provider_echo(isolate_runtime_data_dir, caplog):
    import logging

    configure(isolate_runtime_data_dir, api_key="dedicated")
    client = build_llm_client(resolve_llm_config())
    try:
        caplog.set_level(logging.DEBUG)
        request = client.adapter._http.build_request("GET", "/models")
        response = httpx.Response(400, request=request, text="provider echoed dedicated")
        with pytest.raises(httpx.HTTPStatusError):
            await client.adapter._raise_for_status(response)
        assert "provider echoed" not in caplog.text
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_redirect_is_not_followed_and_foreign_origin_rejected(isolate_runtime_data_dir, monkeypatch):
    configure(isolate_runtime_data_dir, api_key="dedicated")
    client = build_llm_client(resolve_llm_config())
    seen = []

    async def redirect(self, request):
        seen.append(str(request.url))
        return httpx.Response(307, headers={"location": "https://other.example/"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", redirect)
    try:
        assert (await client.adapter._http.get("/models")).status_code == 307
        with pytest.raises(httpx.RequestError):
            await client.adapter._http.get("https://other.example/")
        assert seen == ["http://127.0.0.1:8079/v1/models"]
    finally:
        await client.close()


def test_mixed_or_changed_dns_stops_before_construction(isolate_runtime_data_dir, monkeypatch):
    configure(isolate_runtime_data_dir, "https://models.internal", addresses=["10.1.2.3"])
    dns(monkeypatch, "10.1.2.3", "169.254.169.254")
    with pytest.raises(YamlConfigError):
        build_llm_client(resolve_llm_config())
    dns(monkeypatch, "10.1.2.4")
    with pytest.raises(YamlConfigError):
        build_llm_client(resolve_llm_config())


def test_no_override_from_runtime_profile(isolate_runtime_data_dir):
    root = isolate_runtime_data_dir
    local = "http://127.0.0.1:9010"
    save_yaml(root / "agent/config.yaml", {"llm": {
        "api_key": "fake", "model": "test", "base_url": local,
        "_endpoint": {"origin": local}, "network": {"trusted_endpoints": [{"origin": local}]},
    }})
    with pytest.raises(YamlConfigError):
        build_llm_client(resolve_llm_config())


def test_trust_rejects_hardlinked_config(isolate_runtime_data_dir):
    configure(isolate_runtime_data_dir)
    path = isolate_runtime_data_dir / "llm-endpoints.yaml"
    (isolate_runtime_data_dir / "alias").hardlink_to(path)
    with pytest.raises(YamlConfigError):
        resolve_llm_config()


def test_cli_enrollment_restricts_dns_pins_and_ca_file(isolate_runtime_data_dir, monkeypatch):
    from engine.llm.endpoints import TrustedEndpoint, endpoint_pins, tls_context

    path = isolate_runtime_data_dir / "llm-endpoints.yaml"
    dns(monkeypatch, "10.1.0.1", "10.1.0.2")
    pins = endpoint_pins("models.internal")
    assert pins == ("10.1.0.1", "10.1.0.2")
    raw = {"origin": "https://models.internal", "addresses": list(pins), "ca_file": str(path)}
    rule = TrustedEndpoint.parse(path, raw)
    assert rule.record() == raw
    with pytest.raises(YamlConfigError):
        tls_context(rule)
    for invalid in [[], "10.0.0.1", ["127.0.0.1"], ["8.8.8.8"], ["10.1.1.1", "::1"]]:
        with pytest.raises(YamlConfigError):
            TrustedEndpoint.parse(path, {**raw, "addresses": invalid})
