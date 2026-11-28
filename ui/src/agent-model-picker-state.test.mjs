import test from "node:test";
import assert from "node:assert/strict";
import {
  agentModelsPath,
  formatBytes,
  formatTokens,
  pickerModels,
  protocolLabel,
  rememberModels,
  selectionFrom,
  selectionPayload,
  setDefaultModel,
  sourceLabel,
  toggleModel,
  typedModel,
  validModelText,
  visibleModels,
} from "./agent-model-picker-state.mjs";

const models = [
  { id: "vendor-pro", name: "Vendor Pro", context_window: 262144, max_tokens: 32768, reasoning: true, images: true, source: { context_window: "upstream" } },
  { id: "anthropic/claude-sonnet-4-5", name: "anthropic/claude-sonnet-4-5", context_window: 200000, max_tokens: 64000, reasoning: true, images: true },
  { id: "my-coder-128k", name: "my-coder-128k", context_window: 128000, max_tokens: 0, reasoning: false, images: false },
  { id: "gone-model", name: "Gone", context_window: 8192, max_tokens: 4096, reasoning: false, images: false, unlisted: true },
];

test("token and byte sizes read the way vendors write them", () => {
  assert.equal(formatTokens(262144), "256K");
  assert.equal(formatTokens(200000), "200K");
  assert.equal(formatTokens(1048576), "1M");
  assert.equal(formatTokens(1000000), "1M");
  assert.equal(formatTokens(16384), "16K");
  assert.equal(formatTokens(131072), "128K");
  assert.equal(formatTokens(128000), "128K");
  assert.equal(formatTokens(163840), "160K");
  assert.equal(formatTokens(12345), "12K");
  assert.equal(formatTokens(0), "");
  assert.equal(formatBytes(315), "315 B");
  assert.equal(formatBytes(46080), "45.0 KB");
  assert.equal(protocolLabel("anthropic"), "Anthropic");
  assert.equal(protocolLabel(""), "自动");
  assert.equal(sourceLabel("catalog"), "models.dev");
  assert.equal(agentModelsPath("my agent"), "/agent-clis/my%20agent/models");
});

test("the default follows the picks", () => {
  let s = selectionFrom({ selected: ["vendor-pro", "gone-model"], default_model: "gone-model" });
  assert.deepEqual(s, { ids: ["vendor-pro", "gone-model"], model: "gone-model" });
  s = toggleModel(s, "gone-model");
  assert.deepEqual(s, { ids: ["vendor-pro"], model: "vendor-pro" });
  s = setDefaultModel(s, "my-coder-128k");
  assert.deepEqual(s, { ids: ["vendor-pro", "my-coder-128k"], model: "my-coder-128k" });
  s = toggleModel(toggleModel(s, "vendor-pro"), "my-coder-128k");
  assert.deepEqual(s, { ids: [], model: "" });
  assert.deepEqual(selectionFrom({ selected: ["a"], default_model: "b" }), { ids: ["a"], model: "a" });
  assert.deepEqual(selectionFrom(null), { ids: [], model: "" });
});

test("picked models come first and a query filters ids and names", () => {
  const s = { ids: ["my-coder-128k"], model: "my-coder-128k" };
  assert.deepEqual(visibleModels(models, s).map((m) => m.id), ["my-coder-128k", "vendor-pro", "anthropic/claude-sonnet-4-5", "gone-model"]);
  assert.deepEqual(visibleModels(models, s, "PRO").map((m) => m.id), ["vendor-pro"]);
  assert.deepEqual(visibleModels(models, s, "claude").map((m) => m.id), ["anthropic/claude-sonnet-4-5"]);
});

test("the payload carries the resolved facts and nothing of the list's own", () => {
  const typed = typedModel(models, " my-own-model ");
  assert.equal(typed.id, "my-own-model");
  assert.equal(typedModel(models, "vendor-pro"), null);
  assert.equal(typedModel(models, "bad\nid"), null);
  const all = [...models, typed];
  const payload = selectionPayload(all, { ids: ["vendor-pro", "my-own-model"], model: "my-own-model" });
  assert.deepEqual(payload, {
    models: [
      { id: "vendor-pro", name: "Vendor Pro", context_window: 262144, max_tokens: 32768, reasoning: true, images: true },
      { id: "my-own-model", name: "my-own-model" },
    ],
    model: "my-own-model",
  });
  assert.deepEqual(selectionPayload(all, { ids: [], model: "x" }), { models: [], model: "" });
});

test("ids and names follow the workbench's rule: 128 bytes, no control character", () => {
  assert.equal(validModelText("qwen3:32b"), true);
  assert.equal(validModelText("名".repeat(42)), true);
  assert.equal(validModelText("名".repeat(43)), false, "129 bytes");
  assert.equal(validModelText("x".repeat(129)), false);
  for (const bad of ["a\u007fb", "a\u0085b", "a\tb", "a\u0000b", "a\ud800b"]) assert.equal(validModelText(bad), false, JSON.stringify(bad));
  assert.equal(typedModel(models, "a\u007fb"), null);
  assert.equal(typedModel(models, "名".repeat(43)), null);
});

test("a pick the list no longer holds stays in view, its facts kept", () => {
  const first = [
    { id: "a1", name: "A1", context_window: 200000, max_tokens: 8192, reasoning: true, images: false },
    { id: "b1", name: "B1", context_window: 0, max_tokens: 0, reasoning: false, images: false },
  ];
  let known = rememberModels(new Map(), first);
  const selection = toggleModel({ ids: [], model: "" }, "a1");
  // a refresh, or another format: a1 is gone from the list
  const second = [{ id: "b1", name: "B1", context_window: 0, max_tokens: 0, reasoning: false, images: false }];
  known = rememberModels(known, second);
  const shown = pickerModels(second, [], selection, known);
  assert.deepEqual(shown.map((m) => [m.id, Boolean(m.unlisted)]), [["b1", false], ["a1", true]]);
  const visible = visibleModels(shown, selection);
  assert.equal(visible[0].id, "a1");
  assert.equal(selection.ids.filter((id) => visible.some((m) => m.id === id)).length, selection.ids.length, "every pick is on screen");
  assert.deepEqual(selectionPayload(shown, selection).models, [{ id: "a1", name: "A1", context_window: 200000, max_tokens: 8192, reasoning: true, images: false }]);
  // a pick never seen (a saved one the guest left out) goes without facts
  const unknown = pickerModels(second, [], { ids: ["zz"], model: "zz" }, new Map());
  assert.equal(unknown.at(-1).typed, true);
  assert.deepEqual(selectionPayload(unknown, { ids: ["zz"], model: "zz" }).models, [{ id: "zz", name: "zz" }]);
  // a typed model is not listed twice
  const typed = typedModel(second, "house");
  assert.equal(pickerModels(second, [typed], toggleModel({ ids: [], model: "" }, "house"), known).length, 2);
});
