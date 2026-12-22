"""Terminal-only private LLM enrollment. No HTTP route can grant trust."""
from __future__ import annotations

import argparse
import asyncio
import sys
import warnings
from getpass import GetPassWarning, getpass
from pathlib import Path
from urllib.parse import urlsplit

from common import config
from common.yaml_utils import YamlConfigError, save_yaml
from engine.llm.endpoints import (
    TRUST_FILE, TrustedEndpoint, endpoint_pins, parse_url, tls_context, trusted_endpoints,
)
from engine.llm.model_config import build_llm_client, interactive_settings


def _enroll(path: Path, origin: str, args: argparse.Namespace) -> TrustedEndpoint:
    host = parse_url(origin)[2]
    pins = endpoint_pins(host)
    http = origin.startswith("http://")
    raw = {"origin": origin, "addresses": list(pins), "allow_http": http}
    if args.ca_file:
        ca_path = Path(args.ca_file).expanduser()
        if not ca_path.is_absolute():
            raise YamlConfigError("Use an absolute CA bundle path")
        raw["ca_file"] = str(ca_path.resolve(strict=True))
    rule = TrustedEndpoint.parse(path, raw)
    tls_context(rule)
    print(f"Trust {origin} for model requests, including prompts, files and tool results.")
    if pins:
        print("Approved DNS addresses:", ", ".join(pins))
    if rule.ca_file:
        print("TLS CA file:", repr(rule.ca_file))
    print("This replaces any previous credentials for this origin.")
    if http:
        print("WARNING: HTTP is unencrypted. Prompts, responses and any dedicated key can be read or modified in transit.")
    consent = "TRUST HTTP" if http else "TRUST"
    if input(f"Type {consent} to continue: ") != consent:
        raise YamlConfigError("Cancelled. Trust was not changed.")
    if args.key:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            key = getpass("Dedicated endpoint API key (hidden): ")
        if not key:
            raise YamlConfigError("A dedicated key is required with --key")
        raw["api_key"] = key
    return TrustedEndpoint.parse(path, raw)


async def _test() -> None:
    selected, status = interactive_settings()
    if not status["configured"] or "_endpoint" not in selected:
        raise YamlConfigError("Select a trusted private model in /config before testing")
    client = await asyncio.to_thread(build_llm_client, selected)
    try:
        async with asyncio.timeout(30):
            reply = await client.chat([{"role": "user", "content": "Reply with OK."}])
        if not reply.text.strip():
            raise YamlConfigError("Model returned no text")
        print("Private model returned a valid text response.")
    except Exception:
        # Never print a provider error body or include the reply itself.
        raise YamlConfigError("Model test failed. Check the API path, model ID, TLS and authentication.") from None
    finally:
        await client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="smith endpoint", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="list approved origins without keys")
    commands.add_parser("test", help="send one short inference request to the configured private model")
    add = commands.add_parser("add", help="approve or replace a private origin")
    add.add_argument("origin", help="scheme://host:port, without API path")
    add.add_argument("--key", action="store_true", help="prompt for a dedicated API key; otherwise no authentication")
    add.add_argument("--ca-file", help="absolute path to a trusted CA PEM bundle for this HTTPS origin")
    commands.add_parser("remove", help="revoke a private origin").add_argument("origin")
    args = parser.parse_args(argv)
    path = config.PATHS.data_dir / TRUST_FILE
    try:
        rules = trusted_endpoints(path)
        if args.command == "list":
            for item in rules.values():
                print(item.origin, "dedicated key" if item.api_key else "no key", *item.addresses)
            return 0
        if args.command == "test":
            asyncio.run(_test())
            return 0
        if not sys.stdin.isatty():
            raise YamlConfigError("Endpoint changes require an interactive terminal")
        base, origin, _ = parse_url(args.origin)
        if urlsplit(base).path not in ("", "/"):
            raise YamlConfigError("Enter the origin only; put the API path in /config")
        if args.command == "add":
            rule = _enroll(path, origin, args)
            rules = trusted_endpoints(path)
            rules[origin] = rule
        elif not rules.pop(origin, None):
            raise YamlConfigError("Origin not found")
        save_yaml(path, {"trusted_endpoints": [r.record() for r in rules.values()]})
        print("Trust updated. Restart Smith or /reconnect, then use /config. Leave the regular API key blank.")
        return 0
    except (KeyboardInterrupt, EOFError, GetPassWarning, OSError):
        print("Cannot complete endpoint command. Check the terminal and local file permissions.", file=sys.stderr)
    except YamlConfigError as exc:
        print(str(exc), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
