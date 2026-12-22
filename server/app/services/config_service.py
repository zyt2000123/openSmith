from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn

import httpx
from fastapi import HTTPException

from common import config as common_config
from common.yaml_utils import YamlConfigError, load_yaml, save_yaml
from engine.llm.config_fields import (
    PUBLIC_ROUTE_FIELDS,
    ROUTE_BOOL_FIELDS,
    ROUTE_FIELDS,
    ROUTE_STRING_FIELDS,
)
from engine.llm.endpoints import TRUST_FILE, EndpointTransport, endpoint_for, parse_url, trusted_endpoints
from engine.safety.approval_mode import APPROVAL_MODES
from engine.llm.factory import normalize_provider_name
from engine.llm.model_config import (
    LLMUsage, interactive_settings, normalize_legacy_llm_config, preview_llm_settings, validate_llm_base_url,
)
from engine.llm.contracts import UnsupportedProviderError


# Derived from the engine's own usage enum, never restated so the public
# configuration contract stays aligned with the engine's supported routes.
_USAGES = frozenset(usage.value for usage in LLMUsage)
# A misconfigured or hostile relay must not be able to exhaust server memory
# through GET /models: cap the accepted body well above any real model list.
_MAX_RELAY_BODY_BYTES = 5 * 1024 * 1024
# Every projection below is derived from engine.llm.config_fields so a new
# field cannot reach one layer and silently miss another.
_BASE_STRING_FIELDS = ROUTE_STRING_FIELDS
_VENDOR_FIELD = "vendor"
_ROUTE_STRING_FIELDS = ROUTE_STRING_FIELDS
_ROUTE_FIELDS = frozenset(ROUTE_FIELDS)
_TIMEOUT_FIELDS = frozenset(("connect", "read", "stream_read", "write", "pool"))
_PUBLIC_ROUTE_FIELDS = PUBLIC_ROUTE_FIELDS


class ConfigService:
    """Persist and expose the user-editable portion of LLM configuration.

    The service is intentionally the only place that understands the public
    API's patch semantics.  It keeps routers thin and makes the write-only
    handling of provider API keys consistent for the base route and every
    optional model route.
    """

    # Tests may set this explicitly; normal operation resolves paths lazily.
    _config_path: Path | None = None

    @classmethod
    def _resolved_config_path(cls) -> Path:
        return cls._config_path or common_config.PATHS.data_dir / "config.yaml"

    @staticmethod
    def _invalid(detail: str) -> NoReturn:
        raise HTTPException(status_code=422, detail=detail)

    def _mapping(self, value: object, label: str) -> dict[str, Any]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            self._invalid(f"{label} must be a mapping")
        return value

    def _validate_usage(self, usage: object, label: str) -> str:
        if not isinstance(usage, str) or usage not in _USAGES:
            allowed = ", ".join(sorted(_USAGES))
            self._invalid(f"{label} must be one of: {allowed}")
        return usage

    def _validate_string_fields(
        self,
        values: Mapping[str, Any],
        fields: tuple[str, ...],
        label: str,
        *,
        allow_none: bool = False,
    ) -> None:
        for field in fields:
            if field not in values:
                continue
            value = values[field]
            if value is None and allow_none:
                continue
            if not isinstance(value, str) or not value.strip():
                self._invalid(f"{label}.{field} must be a non-empty string")
            if field == "provider":
                self._validate_provider(value, f"{label}.{field}")
            if field == "base_url":
                # Read safely even after revocation. Do not require DNS or a
                # live grant to display and replace a previously saved URL.
                try:
                    parse_url(value)
                except YamlConfigError as exc:
                    self._invalid(f"{label}.{field}: {exc}")

    def _validate_provider(self, value: object, label: str) -> None:
        try:
            normalize_provider_name(value)
        except UnsupportedProviderError as exc:
            self._invalid(f"{label}: {exc}")

    def _validate_base_url(self, value: object, label: str) -> None:
        """Never accept trust grants from a settings patch."""
        try:
            rule = endpoint_for(value, self._resolved_config_path().parent / TRUST_FILE)
            validate_llm_base_url(value, rule)
        except YamlConfigError as exc:
            self._invalid(f"{label}: {exc}")

    def _validate_bool_fields(self, section: Mapping[str, Any], label: str) -> None:
        for field in ROUTE_BOOL_FIELDS:
            if field in section and not isinstance(section[field], bool):
                self._invalid(f"{label}.{field} must be a boolean")

    def _apply_bool_patches(
        self,
        target: dict[str, Any],
        patch: Mapping[str, Any],
        label: str,
    ) -> None:
        """Apply every boolean field present in *patch*; ``None`` clears it."""
        for field in ROUTE_BOOL_FIELDS:
            if field not in patch:
                continue
            value = patch[field]
            if value is None:
                target.pop(field, None)
            elif isinstance(value, bool):
                target[field] = value
            else:
                self._invalid(f"{label}.{field} must be a boolean")

    def _validate_max_output_tokens(self, value: object, label: str) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            self._invalid(f"{label} must be a positive integer")

    def _validate_context_window(self, value: object, label: str) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            self._invalid(f"{label} must be a positive integer")

    def _validate_route(self, route: Mapping[str, Any], label: str) -> None:
        unknown = set(route) - _ROUTE_FIELDS
        if unknown:
            self._invalid(f"{label} has unknown fields: {', '.join(sorted(unknown))}")
        self._validate_string_fields(route, _ROUTE_STRING_FIELDS, label)
        self._validate_bool_fields(route, label)
        if "max_output_tokens" in route:
            self._validate_max_output_tokens(route["max_output_tokens"], f"{label}.max_output_tokens")
        if "context_window" in route:
            self._validate_context_window(route["context_window"], f"{label}.context_window")
        if "timeout_profile" in route:
            self._validate_usage(route["timeout_profile"], f"{label}.timeout_profile")

    def _validate_timeout_profile(self, profile: Mapping[str, Any], label: str) -> None:
        unknown = set(profile) - _TIMEOUT_FIELDS
        if unknown:
            self._invalid(f"{label} has unknown fields: {', '.join(sorted(unknown))}")
        for field, value in profile.items():
            if (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not math.isfinite(value)
                or value <= 0
            ):
                self._invalid(f"{label}.{field} must be a positive number")

    def _validate_stored_llm(self, llm: Mapping[str, Any]) -> None:
        self._validate_string_fields(llm, (*_BASE_STRING_FIELDS, _VENDOR_FIELD), "llm", allow_none=True)
        self._validate_bool_fields(llm, "llm")
        if "max_output_tokens" in llm:
            self._validate_max_output_tokens(llm["max_output_tokens"], "llm.max_output_tokens")
        if "context_window" in llm:
            self._validate_context_window(llm["context_window"], "llm.context_window")

        models = self._mapping(llm.get("models"), "llm.models")
        for name, profile in models.items():
            if not isinstance(name, str) or not name.strip():
                self._invalid("llm.models keys must be non-empty strings")
            if not isinstance(profile, dict):
                self._invalid(f"llm.models.{name} must be a mapping")
            self._validate_route(profile, f"llm.models.{name}")

        routes = self._mapping(llm.get("routes"), "llm.routes")
        for usage, route in routes.items():
            self._validate_usage(usage, "llm.routes key")
            if not isinstance(route, dict):
                self._invalid(f"llm.routes.{usage} must be a mapping")
            self._validate_route(route, f"llm.routes.{usage}")

        timeout_profiles = self._mapping(llm.get("timeout_profiles"), "llm.timeout_profiles")
        for usage, profile in timeout_profiles.items():
            self._validate_usage(usage, "llm.timeout_profiles key")
            if not isinstance(profile, dict):
                self._invalid(f"llm.timeout_profiles.{usage} must be a mapping")
            self._validate_timeout_profile(profile, f"llm.timeout_profiles.{usage}")

    def _load_config(self) -> dict[str, Any]:
        try:
            config = load_yaml(self._resolved_config_path())
        except YamlConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        llm = config.get("llm")
        if llm is not None:
            if not isinstance(llm, dict):
                self._invalid("llm configuration must be a mapping")
            llm = normalize_legacy_llm_config(llm)
            config["llm"] = llm
            self._validate_stored_llm(llm)
        return config

    @staticmethod
    def _string_or_empty(value: object) -> str:
        return value if isinstance(value, str) else ""

    def _public_routes(self, routes: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        public: dict[str, dict[str, Any]] = {}
        for usage, route in routes.items():
            if not isinstance(route, dict):
                continue  # Stored values have already been validated.
            public_route = {field: route[field] for field in _PUBLIC_ROUTE_FIELDS if field in route}
            public_route["has_api_key"] = bool(route.get("api_key"))
            public[usage] = public_route
        return public

    def _public_models(self, models: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        public: dict[str, dict[str, Any]] = {}
        for name, profile in models.items():
            if not isinstance(profile, dict):
                continue
            public_profile = {field: profile[field] for field in _PUBLIC_ROUTE_FIELDS if field in profile}
            public_profile["has_api_key"] = bool(profile.get("api_key"))
            public[name] = public_profile
        return public

    def _interactive_settings(self) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            return interactive_settings(self._resolved_config_path())
        except YamlConfigError as exc:
            raise HTTPException(422, "Invalid interactive model configuration") from exc

    def get_llm_config(self) -> dict[str, Any]:
        cfg = self._load_config()
        llm = self._mapping(cfg.get("llm"), "llm configuration")
        routes = self._mapping(llm.get("routes"), "llm.routes")
        models = self._mapping(llm.get("models"), "llm.models")
        timeout_profiles = self._mapping(llm.get("timeout_profiles"), "llm.timeout_profiles")
        interactive = self._mapping(routes.get("interactive"), "llm.routes.interactive")

        def effective(field: str) -> object:
            return interactive[field] if field in interactive else llm.get(field)

        _, status = self._interactive_settings()
        return {
            # The top-level editable values continue to belong to the platform
            # YAML. A read-only projection describes the actual runtime.
            "configured": status["configured"],
            "approval_modes": list(APPROVAL_MODES),
            "trusted_origins": sorted(trusted_endpoints(self._resolved_config_path().parent / TRUST_FILE)),
            "effective": status,
            "has_api_key": bool(llm.get("api_key")),
            "vendor": self._string_or_empty(llm.get("vendor")),
            # Report what the interactive route actually resolves to, not the base
            # value it may be shadowing. The setup UI edits these three fields, so
            # showing the base model made a live route override invisible.
            "provider": self._string_or_empty(effective("provider")) or "openai",
            "model": self._string_or_empty(effective("model")),
            "base_url": self._string_or_empty(effective("base_url")),
            "max_output_tokens": effective("max_output_tokens"),
            "context_window": effective("context_window"),
            "routes": self._public_routes(routes),
            "models": self._public_models(models),
            "timeout_profiles": {usage: dict(profile) for usage, profile in timeout_profiles.items()},
        }

    async def list_relay_models(self) -> dict[str, list[str]]:
        """Discover OpenAI-compatible model IDs without exposing relay credentials."""
        await asyncio.to_thread(self._load_config)  # same validation as the settings UI
        selected, status = self._interactive_settings()
        if status["provider"] != "openai":
            self._invalid("Model discovery is available only for OpenAI-compatible protocols")
        api_key = self._string_or_empty(selected.get("api_key")).strip()
        base_url = self._string_or_empty(selected.get("base_url")).strip().rstrip("/")
        rule = selected.get("_endpoint")
        if (not api_key and rule is None) or not base_url:
            self._invalid("interactive LLM route needs an API key and base URL to list relay models")
        # validate_llm_base_url performs a blocking DNS lookup; run it on a worker
        # thread so a slow/unresolvable host never stalls the event loop.
        try:
            await asyncio.to_thread(validate_llm_base_url, base_url, rule)
            transport = EndpointTransport(base_url, rule)
        except YamlConfigError as exc:
            self._invalid(f"llm.routes.interactive.base_url: {exc}")

        try:
            async with httpx.AsyncClient(
                timeout=5.0, follow_redirects=False, trust_env=False, transport=transport,
            ) as client:
                async with client.stream(
                    "GET", f"{base_url}/models",
                    headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
                ) as response:
                    response.raise_for_status()
                    content_length = response.headers.get("content-length")
                    if content_length and content_length.isdigit() and int(content_length) > _MAX_RELAY_BODY_BYTES:
                        raise HTTPException(502, "Configured relay returned an oversized model list")
                    body = b""
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > _MAX_RELAY_BODY_BYTES:
                            raise HTTPException(502, "Configured relay returned an oversized model list")
                        body += chunk
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="Unable to list models from the configured relay") from exc

        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=502, detail="Configured relay returned an invalid model list") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise HTTPException(status_code=502, detail="Configured relay returned an invalid model list")

        models = sorted(
            {
                model_id.strip()
                for item in payload["data"]
                if isinstance(item, dict)
                for model_id in [item.get("id")]
                if isinstance(model_id, str) and model_id.strip()
            },
            key=str.casefold,
        )
        return {"models": models}

    def _apply_string_patch(
        self,
        target: dict[str, Any],
        field: str,
        value: object,
        label: str,
    ) -> None:
        if value is None:
            target.pop(field, None)
            return
        if not isinstance(value, str):
            self._invalid(f"{label}.{field} must be a string")
        stripped = value.strip()
        if not stripped:
            if field == "api_key":
                return  # A blank secret is a safe no-op; null explicitly removes it.
            self._invalid(f"{label}.{field} must be a non-empty string")
        if field == "provider":
            self._validate_provider(stripped, f"{label}.{field}")
        if field == "base_url":
            self._validate_base_url(stripped, f"{label}.{field}")
        target[field] = stripped

    def _apply_route_patch(self, route: dict[str, Any], patch: Mapping[str, Any], label: str) -> None:
        unknown = set(patch) - _ROUTE_FIELDS
        if unknown:
            self._invalid(f"{label} has unknown fields: {', '.join(sorted(unknown))}")
        for field in _ROUTE_STRING_FIELDS:
            if field in patch:
                self._apply_string_patch(route, field, patch[field], label)
        self._apply_bool_patches(route, patch, label)
        if "max_output_tokens" in patch:
            max_output_tokens = patch["max_output_tokens"]
            if max_output_tokens is None:
                route.pop("max_output_tokens", None)
            else:
                self._validate_max_output_tokens(max_output_tokens, f"{label}.max_output_tokens")
                route["max_output_tokens"] = max_output_tokens
        if "context_window" in patch:
            context_window = patch["context_window"]
            if context_window is None:
                route.pop("context_window", None)
            else:
                self._validate_context_window(context_window, f"{label}.context_window")
                route["context_window"] = context_window
        if "timeout_profile" in patch:
            profile = patch["timeout_profile"]
            if profile is None:
                route.pop("timeout_profile", None)
            else:
                route["timeout_profile"] = self._validate_usage(profile, f"{label}.timeout_profile")

    def _apply_routes_patch(self, llm: dict[str, Any], value: object) -> None:
        if value is None:
            llm.pop("routes", None)
            return
        if not isinstance(value, dict):
            self._invalid("routes must be a mapping")
        if not value:
            llm.pop("routes", None)
            return

        existing = self._mapping(llm.get("routes"), "llm.routes")
        routes = {usage: dict(route) for usage, route in existing.items()}
        for usage, route_patch in value.items():
            self._validate_usage(usage, "routes key")
            if route_patch is None:
                routes.pop(usage, None)
                continue
            if not isinstance(route_patch, dict):
                self._invalid(f"routes.{usage} must be a mapping or null")
            route = routes.get(usage, {})
            self._apply_route_patch(route, route_patch, f"routes.{usage}")
            if route:
                routes[usage] = route
            else:
                routes.pop(usage, None)

        if routes:
            llm["routes"] = routes
        else:
            llm.pop("routes", None)

    def _apply_models_patch(self, llm: dict[str, Any], value: object) -> None:
        if value is None:
            llm.pop("models", None)
            return
        if not isinstance(value, dict):
            self._invalid("models must be a mapping")
        if not value:
            llm.pop("models", None)
            return

        existing = self._mapping(llm.get("models"), "llm.models")
        models = {name: dict(profile) for name, profile in existing.items()}
        for name, profile_patch in value.items():
            if not isinstance(name, str) or not name.strip():
                self._invalid("models keys must be non-empty strings")
            if profile_patch is None:
                models.pop(name, None)
                continue
            if not isinstance(profile_patch, dict):
                self._invalid(f"models.{name} must be a mapping or null")
            profile = models.get(name, {})
            self._apply_route_patch(profile, profile_patch, f"models.{name}")
            if profile:
                models[name] = profile
            else:
                models.pop(name, None)

        if models:
            llm["models"] = models
        else:
            llm.pop("models", None)

    def _apply_timeout_profiles_patch(self, llm: dict[str, Any], value: object) -> None:
        if value is None:
            llm.pop("timeout_profiles", None)
            return
        if not isinstance(value, dict):
            self._invalid("timeout_profiles must be a mapping")
        if not value:
            llm.pop("timeout_profiles", None)
            return

        existing = self._mapping(llm.get("timeout_profiles"), "llm.timeout_profiles")
        profiles = {usage: dict(profile) for usage, profile in existing.items()}
        for usage, profile_patch in value.items():
            self._validate_usage(usage, "timeout_profiles key")
            if profile_patch is None:
                profiles.pop(usage, None)
                continue
            if not isinstance(profile_patch, dict):
                self._invalid(f"timeout_profiles.{usage} must be a mapping or null")
            unknown = set(profile_patch) - _TIMEOUT_FIELDS
            if unknown:
                self._invalid(
                    f"timeout_profiles.{usage} has unknown fields: {', '.join(sorted(unknown))}"
                )
            profile = profiles.get(usage, {})
            for field, timeout in profile_patch.items():
                if timeout is None:
                    profile.pop(field, None)
                elif (
                    isinstance(timeout, bool)
                    or not isinstance(timeout, int | float)
                    or not math.isfinite(timeout)
                    or timeout <= 0
                ):
                    self._invalid(f"timeout_profiles.{usage}.{field} must be a positive number")
                else:
                    profile[field] = float(timeout)
            if profile:
                profiles[usage] = profile
            else:
                profiles.pop(usage, None)

        if profiles:
            llm["timeout_profiles"] = profiles
        else:
            llm.pop("timeout_profiles", None)

    def _align_interactive_model(self, llm: dict[str, Any], updates: Mapping[str, Any]) -> None:
        """Drop a ``routes.interactive.model`` left shadowing a base model patch.

        ``get_llm_config`` reports the interactive route's effective model, and the
        setup UI has no separate field for it -- so a top-level ``model`` patch is
        the user editing the model they were shown. A stale route override would
        silently win over it. A patch that names the route model itself is explicit
        intent and is left alone.
        """
        routes_patch = updates.get("routes")
        if isinstance(routes_patch, Mapping):
            interactive_patch = routes_patch.get("interactive")
            if isinstance(interactive_patch, Mapping) and "model" in interactive_patch:
                return
        routes = llm.get("routes")
        if not isinstance(routes, dict):
            return
        interactive = routes.get("interactive")
        if not isinstance(interactive, dict) or "model" not in interactive:
            return
        interactive.pop("model")
        if not interactive:
            routes.pop("interactive")
        if not routes:
            llm.pop("routes")

    def _check_private_keys(self, llm: dict[str, Any], updates: Mapping[str, Any]) -> None:
        # Private secrets belong only in the local trust file. Reject mistakes
        # before saving a private token where a future cloud relay could inherit it.
        path = self._resolved_config_path()
        rules = trusted_endpoints(path.parent / TRUST_FILE)
        if not rules:
            return
        merged = preview_llm_settings(path, llm)

        def check(url: object, patch: Mapping[str, Any]) -> None:
            if url and str(patch.get("api_key") or "").strip() and parse_url(url)[1] in rules:
                self._invalid("Set private keys with smith endpoint add --key, not the cloud API key field")

        base = merged.get("base_url")
        check(base, updates)
        for section in ("routes", "models"):
            fallback = base
            if section == "models":
                routes = self._mapping(merged.get("routes"), "llm.routes")
                fallback = self._mapping(routes.get("interactive"), "llm.routes.interactive").get("base_url", base)
            for name, patch in (updates.get(section) or {}).items():
                if patch:
                    entries = self._mapping(merged.get(section), f"llm.{section}")
                    target = self._mapping(entries.get(name), f"llm.{section}.{name}")
                    check(target.get("base_url", fallback), patch)

    def set_llm_config(self, *, updates: Mapping[str, Any]) -> dict[str, Any]:
        cfg = self._load_config()
        llm = cfg.setdefault("llm", {})
        if not isinstance(llm, dict):
            self._invalid("llm configuration must be a mapping")

        for field in _BASE_STRING_FIELDS:
            if field in updates:
                self._apply_string_patch(llm, field, updates[field], "llm")
        if _VENDOR_FIELD in updates:
            self._apply_string_patch(llm, _VENDOR_FIELD, updates[_VENDOR_FIELD], "llm")
        self._apply_bool_patches(llm, updates, "llm")
        if "max_output_tokens" in updates:
            max_output_tokens = updates["max_output_tokens"]
            if max_output_tokens is None:
                llm.pop("max_output_tokens", None)
            else:
                self._validate_max_output_tokens(max_output_tokens, "llm.max_output_tokens")
                llm["max_output_tokens"] = max_output_tokens
        if "context_window" in updates:
            context_window = updates["context_window"]
            if context_window is None:
                llm.pop("context_window", None)
            else:
                self._validate_context_window(context_window, "llm.context_window")
                llm["context_window"] = context_window
        if "routes" in updates:
            self._apply_routes_patch(llm, updates["routes"])
        if "models" in updates:
            self._apply_models_patch(llm, updates["models"])
        if "timeout_profiles" in updates:
            self._apply_timeout_profiles_patch(llm, updates["timeout_profiles"])
        if "model" in updates:
            # Runs for `model: null` too: clearing the base model must also drop
            # a stale routes.interactive.model that would otherwise keep winning.
            self._align_interactive_model(llm, updates)

        try:
            self._check_private_keys(llm, updates)
            save_yaml(self._resolved_config_path(), cfg)
        except YamlConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        result = self.get_llm_config()
        result["status"] = "ok"
        return result

    def get_sandbox_config(self) -> dict[str, Any]:
        """Return the validated user-level sandbox configuration."""
        from engine.sandbox import SandboxProfileConfig

        cfg = self._load_config()
        raw = cfg.get("sandbox")
        try:
            parsed = SandboxProfileConfig.from_mapping(raw)
        except ValueError as exc:
            self._invalid(str(exc))
        return parsed.to_dict()

    def set_sandbox_config(self, *, updates: Mapping[str, Any]) -> dict[str, Any]:
        """Validate and persist patch updates to the user-level ``sandbox:`` block."""
        from engine.sandbox import SandboxProfileConfig
        from engine.sandbox.policy import validate_configured_root

        cfg = self._load_config()
        existing = self._mapping(cfg.get("sandbox"), "sandbox configuration")
        merged = dict(existing)
        for key, value in updates.items():
            if value is None:
                merged.pop(key, None)
            elif key == "cache_roots" and isinstance(value, Mapping):
                current_caches = dict(
                    self._mapping(merged.get("cache_roots"), "sandbox.cache_roots")
                )
                for ck, cv in value.items():
                    if cv is None:
                        current_caches.pop(ck, None)
                    else:
                        current_caches[ck] = cv
                merged["cache_roots"] = current_caches
            else:
                merged[key] = value
        try:
            validated = SandboxProfileConfig.from_mapping(merged)
        except ValueError as exc:
            self._invalid(str(exc))

        # L7: Pre-validate configured roots before saving so broad/credential
        # paths (e.g. '/', '~', '~/.ssh', '~/.agent-smith') return 422 instead
        # of persisting and being silently skipped at runtime.
        data_dir = self._resolved_config_path().parent
        path_checks: list[tuple[str, str]] = [
            *((p, "extra_root") for p in validated.extra_roots),
            *((p, "share_read_only") for p in validated.share_read_only),
        ]
        for raw_val in validated.cache_roots.values():
            items = raw_val if isinstance(raw_val, list) else [raw_val]
            for p in items:
                path_checks.append((p, "cache_root"))
        for raw_path, role in path_checks:
            try:
                _, err = validate_configured_root(
                    raw_path,
                    role=role,
                    data_dir=data_dir,
                )
            except ValueError as exc:
                self._invalid(str(exc))
            if err and "[SANDBOX_CONFIG_PATH_REJECTED]" in err:
                self._invalid(err)

        cfg["sandbox"] = validated.to_dict()
        try:
            save_yaml(self._resolved_config_path(), cfg)
        except YamlConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        result = validated.to_dict()
        result["status"] = "ok"
        return result
