"""Model-only network policy. Trust is local, never a route or API patch field."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
import ssl
import stat
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from common.paths import _ensure_real_path
from common.yaml_utils import YamlConfigError, load_yaml

TRUST_FILE = "llm-endpoints.yaml"
_PRIVATE = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
_BLOCKED = "LLM base_url must not target a private or local IP address without explicit trust (smith endpoint add)"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def parse_url(value: object) -> tuple[str, str, str]:
    """Return base, canonical origin and ASCII host; reject ambiguous authorities."""
    if not isinstance(value, str) or not value.strip():
        raise YamlConfigError("LLM base_url must be a non-empty string")
    base = value.strip()
    if any(ord(c) <= 32 or ord(c) == 127 or c in "\\?#" for c in base):
        raise YamlConfigError("Invalid LLM base URL: no whitespace, query, or fragment allowed")
    try:
        parts = urlsplit(base)
        url = httpx.URL(base)
        host = url.raw_host.decode("ascii")
        port = parts.port
    except (ValueError, httpx.InvalidURL) as exc:
        raise YamlConfigError("Invalid LLM base URL") from exc
    if (parts.scheme not in ("http", "https") or not host or parts.hostname != host
            or "@" in parts.netloc or "%" in host or parts.netloc.endswith(":") or port == 0):
        raise YamlConfigError("LLM base_url requires a valid host and port without credentials")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if len(host) > 254 or not all(_LABEL.fullmatch(s) for s in host.removesuffix(".").split(".")):
            raise YamlConfigError("Invalid LLM hostname") from None
    return base, str(url.copy_with(path="")), host


def _address(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise YamlConfigError("Invalid LLM IP address") from exc
    # Never treat mapped/transition addresses as an independent trust scope.
    if ("%" in raw or ip.is_multicast or ip.is_link_local or ip.is_unspecified
            or str(ip) in {"fd00:ec2::254", "168.63.129.16"}
            or (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo
                                    or (ip.is_reserved and not ip.is_loopback)))):
        raise YamlConfigError("Forbidden LLM destination")
    return ip


def _lan(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(ip in net for net in _PRIVATE)


def _literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def resolve_addresses(host: str) -> tuple[str, ...]:
    if _literal(host):
        return (str(_address(host)),)
    try:
        answers = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise YamlConfigError("Cannot resolve LLM hostname") from exc
    if not answers:
        raise YamlConfigError("No addresses for LLM hostname")
    return tuple(dict.fromkeys(str(_address(a[4][0])) for a in answers))


def endpoint_pins(host: str) -> tuple[str, ...]:
    if _literal(host) or host.rstrip(".") == "localhost":
        return ()
    return resolve_addresses(host)


@dataclass(frozen=True)
class TrustedEndpoint:
    path: Path
    origin: str
    addresses: tuple[str, ...]
    api_key: str = field(repr=False)
    ca_file: str | None = None

    @classmethod
    def parse(cls, path: Path, entry: object) -> TrustedEndpoint:
        fields = {"origin", "addresses", "allow_http", "api_key", "ca_file"}
        if not isinstance(entry, dict) or set(entry) - fields:
            raise YamlConfigError("Invalid trusted endpoint fields")
        base, origin, host = parse_url(entry.get("origin"))
        if urlsplit(base).path not in ("", "/"):
            raise YamlConfigError("Trust an origin without an API path")
        if entry.get("allow_http", False) is not origin.startswith("http://"):
            raise YamlConfigError("Only HTTP entries require allow_http: true")
        key = entry.get("api_key", "")
        if not isinstance(key, str) or not key.isascii() or not key.isprintable() or key != key.strip():
            raise YamlConfigError("Invalid endpoint API key")
        ca = entry.get("ca_file")
        if ca is not None and (not isinstance(ca, str) or not Path(ca).is_absolute() or origin.startswith("http:")):
            raise YamlConfigError("ca_file requires HTTPS and an absolute PEM file path")
        pins = entry.get("addresses", [])
        if not isinstance(pins, list) or not all(isinstance(a, str) for a in pins):
            raise YamlConfigError("Endpoint addresses must be a list of IP strings")
        addresses = tuple(str(_address(a)) for a in pins)
        if _literal(host):
            ip = _address(host)
            if addresses or not (ip.is_loopback or _lan(ip)):
                raise YamlConfigError("Trust only loopback, RFC1918 or IPv6 ULA addresses")
        elif host.rstrip(".") == "localhost":
            if addresses:
                raise YamlConfigError("localhost requires no address pins")
        elif not addresses or not all(_lan(_address(a)) for a in addresses):
            raise YamlConfigError("Private DNS requires explicit RFC1918 or ULA address pins")
        return cls(path, origin, addresses, key, ca)

    def record(self) -> dict[str, object]:
        record: dict[str, object] = {"origin": self.origin}
        if self.origin.startswith("http://"):
            record["allow_http"] = True
        if self.api_key:
            record["api_key"] = self.api_key
        if self.addresses:
            record["addresses"] = list(self.addresses)
        if self.ca_file:
            record["ca_file"] = self.ca_file
        return record

    def permits(self, host: str, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        if _literal(host):
            return ip == _address(host)
        if host.rstrip(".") == "localhost":
            return ip.is_loopback
        return str(ip) in self.addresses


def trusted_endpoints(path: Path) -> dict[str, TrustedEndpoint]:
    try:
        _ensure_real_path(path, label="LLM trust file")
        info = path.stat()
    except FileNotFoundError:
        return {}
    except (OSError, RuntimeError) as exc:
        raise YamlConfigError("Cannot access local LLM trust file") from exc
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077
            or (hasattr(os, "getuid") and info.st_uid != os.getuid())):
        raise YamlConfigError("Use a private, user-owned llm-endpoints.yaml (chmod 600)")
    try:
        doc = load_yaml(path)
    except (OSError, UnicodeError) as exc:
        raise YamlConfigError("Cannot read local LLM trust file") from exc
    entries = doc.get("trusted_endpoints", [])
    if set(doc) - {"trusted_endpoints"} or not isinstance(entries, list):
        raise YamlConfigError("Expected a trusted_endpoints list")
    result = {}
    for entry in entries:
        rule = TrustedEndpoint.parse(path, entry)
        if rule.origin in result:
            raise YamlConfigError("Duplicate LLM endpoint origin")
        result[rule.origin] = rule
    return result


def endpoint_for(value: object, path: Path) -> TrustedEndpoint | None:
    rules = trusted_endpoints(path)
    if not rules or not value:
        return None
    return rules.get(parse_url(value)[1])


def endpoint_syntax(value: object, rule: TrustedEndpoint | None = None) -> tuple[str, str]:
    base, origin, host = parse_url(value)
    if rule is not None:
        if not isinstance(rule, TrustedEndpoint) or rule.origin != origin:
            raise YamlConfigError("LLM endpoint does not match its trust record")
    else:
        if not origin.startswith("https://"):
            raise YamlConfigError("LLM base_url must be an HTTPS URL unless trusted (smith endpoint add)")
        if host.rstrip(".") == "localhost" or host.rstrip(".").endswith(".localhost"):
            raise YamlConfigError(_BLOCKED)
        if _literal(host) and not _address(host).is_global:
            raise YamlConfigError(_BLOCKED)
    return base, host


def _checked_addresses(host: str, rule: TrustedEndpoint | None) -> tuple[str, ...]:
    answers = resolve_addresses(host)
    for raw in answers:
        ip = _address(raw)
        if rule is not None:
            if not rule.permits(host, ip):
                raise YamlConfigError("LLM destination differs from trusted addresses")
        elif not ip.is_global:
            raise YamlConfigError(_BLOCKED)
    return answers


def validate_llm_base_url(value: object, rule: TrustedEndpoint | None = None) -> str:
    """Validate the model origin for setup and construction; transport rechecks at send."""
    base, host = endpoint_syntax(value, rule)
    try:
        _checked_addresses(host, rule)
    except YamlConfigError as exc:
        # Preserve offline setup for public providers. Sending never fails open.
        if rule is not None or not isinstance(exc.__cause__, socket.gaierror):
            raise
    return base


def tls_context(rule: TrustedEndpoint | None) -> bool | ssl.SSLContext:
    if rule and rule.ca_file:
        try:
            if not Path(rule.ca_file).is_file():
                raise YamlConfigError("Expected a regular file for the endpoint CA bundle")
            return ssl.create_default_context(cafile=rule.ca_file)
        except (OSError, ValueError) as exc:
            raise YamlConfigError("Cannot load the trusted endpoint CA bundle") from exc
    return True


class EndpointTransport(httpx.AsyncHTTPTransport):
    """One origin per pool. Connect numerically, retaining the original Host and TLS identity."""

    def __init__(self, base: str, rule: TrustedEndpoint | None):
        endpoint_syntax(base, rule)
        _, self.origin, self.host = parse_url(base)
        self.rule = rule
        super().__init__(verify=tls_context(rule), trust_env=False)

    def _targets(self) -> tuple[str, ...]:
        if self.rule and trusted_endpoints(self.rule.path).get(self.origin) != self.rule:
            raise YamlConfigError("Endpoint trust changed; reload model settings")
        return _checked_addresses(self.host, self.rule)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            if parse_url(str(request.url))[1] != self.origin:
                raise YamlConfigError("Unexpected LLM request origin")
            timeout = request.extensions.get("timeout", {}).get("connect")
            targets = await asyncio.wait_for(asyncio.to_thread(self._targets), timeout)
        except TimeoutError as exc:
            raise httpx.ConnectTimeout("LLM DNS lookup timed out", request=request) from exc
        except YamlConfigError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        for i, ip in enumerate(targets):
            pinned = httpx.Request(
                request.method, request.url.copy_with(host=ip), headers=request.headers,
                stream=request.stream, extensions={**request.extensions, "sni_hostname": self.host},
            )
            try:
                return await super().handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if i + 1 == len(targets):
                    raise
        raise httpx.ConnectError("No permitted LLM addresses", request=request)
