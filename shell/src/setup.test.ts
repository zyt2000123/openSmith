import assert from "node:assert/strict";
import test from "node:test";

import type { LlmConfig } from "./api.js";
import {
  buildLlmConfigInput,
  createSetupDraft,
  INITIAL_SETUP_FIELDS,
  SETUP_FIELDS,
  setupFieldLabel,
  setupRequirement,
} from "./setup.js";
import type { SetupDraft } from "./store.js";

function draft(overrides: Partial<SetupDraft> = {}): SetupDraft {
  return {
    vendor: "OpenAI",
    provider: "openai",
    base_url: "https://api.openai.com/v1",
    model: "gpt-4.1-mini",
    review_model: "",
    max_output_tokens: "",
    api_key: "",
    routes: "",
    models: "",
    interactive_api_key: "",
    gate_api_key: "",
    background_api_key: "",
    timeout_profiles: "",
    ...overrides,
  };
}

test("initial setup separates the supplier name from the compatible protocol", () => {
  assert.deepEqual(
    [...INITIAL_SETUP_FIELDS],
    ["vendor", "provider", "base_url", "api_key", "model", "review_model", "save"],
  );
});

test("API key fields explain how to preserve or clear a stored secret", () => {
  assert.equal(setupFieldLabel("api_key"), "API key (blank=keep, -=clear)");
  assert.equal(setupFieldLabel("gate_api_key"), "gate route API key (blank=keep, -=clear)");
});

test("advanced setup keeps the review model in the routes JSON as its single source of truth", () => {
  assert.equal((SETUP_FIELDS as readonly string[]).includes("review_model"), false);
});

test("setup draft restores the essential values from saved config", () => {
  const config: LlmConfig = {
    configured: true,
    has_api_key: true,
    vendor: "OpenAI",
    provider: "openai",
    base_url: "https://api.openai.com/v1",
    model: "gpt-4.1-mini",
    max_output_tokens: 2048,
    routes: {
      gate: { model: "cheap-gate-model", max_output_tokens: 512, timeout_profile: "gate", has_api_key: true },
    },
    timeout_profiles: {
      gate: { read: 45, stream_read: 50 },
    },
    models: {},
  };

  const result = createSetupDraft(config);

  assert.deepEqual(JSON.parse(result.routes), {
    gate: { model: "cheap-gate-model", max_output_tokens: 512, timeout_profile: "gate" },
  });
  assert.equal(result.max_output_tokens, "2048");
  assert.equal(result.vendor, "OpenAI");
  assert.equal(result.routes.includes("api_key"), false);
  assert.equal(result.review_model, "cheap-gate-model");
  assert.deepEqual(JSON.parse(result.timeout_profiles), { gate: { read: 45, stream_read: 50 } });
});

test("initial setup saves only the essential fields it exposes", () => {
  const result = buildLlmConfigInput(draft({ review_model: "review-model" }), "initial");

  assert.deepEqual(result, {
    vendor: "OpenAI",
    provider: "openai",
    base_url: "https://api.openai.com/v1",
    model: "gpt-4.1-mini",
    routes: { gate: { model: "review-model" } },
  });
});

test("setup clears the review route when no review model is configured", () => {
  const config: LlmConfig = {
    configured: true,
    has_api_key: true,
    vendor: "OpenAI",
    provider: "openai",
    base_url: "https://api.openai.com/v1",
    model: "gpt-4.1-mini",
    max_output_tokens: null,
    routes: { gate: { model: "old-review-model", has_api_key: false } },
    timeout_profiles: {},
    models: {},
  };
  const setupDraft = createSetupDraft(config);
  setupDraft.review_model = "";

  const result = buildLlmConfigInput(setupDraft, "initial", config);

  assert.deepEqual(result.routes, { gate: { model: null } });
  assert.equal(result.timeout_profiles, undefined);
});

test("setup preserves a route whose only stored value is its API key", () => {
  const config: LlmConfig = {
    configured: true,
    has_api_key: true,
    vendor: "OpenAI",
    provider: "openai",
    base_url: "https://api.openai.com/v1",
    model: "gpt-4.1-mini",
    max_output_tokens: null,
    routes: { gate: { has_api_key: true } },
    timeout_profiles: {},
    models: {},
  };

  const setupDraft = createSetupDraft(config);
  const result = buildLlmConfigInput(setupDraft, "initial", config);

  assert.deepEqual(JSON.parse(setupDraft.routes), { gate: {} });
  assert.equal(result.routes, undefined);
});

test("initial setup updates an interactive override without changing the base model used by other routes", () => {
  const config: LlmConfig = {
    configured: true,
    has_api_key: true,
    vendor: "OpenAI",
    provider: "openai",
    base_url: "https://api.openai.com/v1",
    model: "route-model",
    max_output_tokens: null,
    routes: { interactive: { model: "route-model", timeout_profile: "interactive", has_api_key: false } },
    timeout_profiles: {},
    models: {},
  };

  const setupDraft = createSetupDraft(config);
  const result = buildLlmConfigInput({ ...setupDraft, model: "chosen-model" }, "initial", config);

  assert.deepEqual(JSON.parse(setupDraft.routes), {
    interactive: { model: "route-model", timeout_profile: "interactive" },
  });
  assert.equal(setupDraft.model, "route-model");
  assert.equal(result.model, undefined);
  assert.deepEqual(result.routes, { interactive: { model: "chosen-model" } });
});

test("advanced routes JSON controls the gate model without a stale review model overwriting it", () => {
  const result = buildLlmConfigInput(
    draft({
      review_model: "old-gate-model",
      routes: '{"gate":{"model":"chosen-gate-model"}}',
    }),
    "advanced",
  );

  assert.deepEqual(result.routes, { gate: { model: "chosen-gate-model" } });
});

test("advanced setup round-trips an explicit interactive model override", () => {
  const config: LlmConfig = {
    configured: true,
    has_api_key: true,
    vendor: "OpenAI",
    provider: "openai",
    base_url: "https://api.openai.com/v1",
    model: "route-model",
    max_output_tokens: null,
    routes: { interactive: { model: "route-model", timeout_profile: "interactive", has_api_key: false } },
    timeout_profiles: {},
    models: {},
  };

  const setupDraft = createSetupDraft(config);
  const result = buildLlmConfigInput(setupDraft, "advanced", config);

  assert.deepEqual(JSON.parse(setupDraft.routes), {
    interactive: { model: "route-model", timeout_profile: "interactive" },
  });
  assert.deepEqual(result.routes, {
    interactive: { model: "route-model", timeout_profile: "interactive" },
  });
});

test("setup rejects a provider that only exists on Object.prototype", () => {
  for (const provider of ["constructor", "toString", "valueOf"]) {
    assert.throws(() => buildLlmConfigInput(draft({ provider }), "initial"), /Compatible protocol/);
  }
});

test("effective environment values never enter an editable draft or a model-only patch", () => {
  const config: LlmConfig = {
    configured: true,
    provider: "openai",
    model: "",
    base_url: "",
    has_api_key: false,
    max_output_tokens: null,
    models: {},
    routes: {},
    timeout_profiles: {},
    effective: {
      provider: "anthropic",
      model: "env-only",
      has_api_key: true,
      missing: [],
      connectivity: "unchecked",
      configured: true,
      sources: { provider: "environment", model: "environment", api_key: "environment", base_url: "environment" },
    },
  };
  const restored = createSetupDraft(config);
  assert.equal(restored.model, "");
  assert.equal(restored.api_key, "");
  assert.equal(restored.base_url, "");
  assert.equal(setupRequirement(restored, config), null);
  assert.ok(config.effective);
  const missingKey: LlmConfig = {
    ...config,
    has_api_key: true,
    effective: { ...config.effective, has_api_key: false, missing: ["api_key"], configured: false },
  };
  assert.equal(setupRequirement(restored, missingKey), "API key required.");
  assert.equal(setupRequirement({ ...restored, interactive_api_key: "replacement" }, missingKey), null);
  assert.equal(setupRequirement(restored, null), "Base URL and model required.");
  for (const flow of ["initial", "advanced"] as const) {
    assert.deepEqual(buildLlmConfigInput(restored, flow, config), {});
    assert.deepEqual(buildLlmConfigInput({ ...restored, model: "chosen" }, flow, config), { model: "chosen" });
  }
});

test("only pre-authorized endpoints can skip a key and never patch the cloud secret", () => {
  const local = draft({ base_url: "http://localhost:9000/v1" });
  const config: LlmConfig = {
    configured: false,
    has_api_key: false,
    provider: "openai",
    base_url: "",
    model: "",
    routes: {},
    models: {},
    timeout_profiles: {},
    max_output_tokens: null,
    trusted_origins: ["http://localhost:9000"],
  };
  assert.equal(setupRequirement(local, config), null);
  assert.equal(setupRequirement({ ...local, base_url: "http://localhost:9001/v1" }, config), "API key required.");
  assert.match(setupRequirement({ ...local, api_key: "mistake" }, config) ?? "", /smith endpoint/);
  assert.equal(buildLlmConfigInput(local, "initial", config).api_key, undefined);
});
