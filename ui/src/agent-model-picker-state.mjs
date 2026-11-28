// The model picker of an API key account: what it shows and what it sends.
// The list comes from POST /agent-clis/{id}/models; the picks go back in
// add_api_key or set_models as {id, name, context_window, max_tokens,
// reasoning, images}, the facts as the list resolved them.

// The model list of a draft API key or a saved API key account (POST).
export function agentModelsPath(agentId) {
  return `/agent-clis/${encodeURIComponent(agentId)}/models`;
}

export const MODEL_PROTOCOLS = [
  ["", "自动"],
  ["openai", "OpenAI 兼容"],
  ["anthropic", "Anthropic"],
  ["gemini", "Gemini"],
];

export function protocolLabel(protocol) {
  return MODEL_PROTOCOLS.find(([value]) => value === protocol)?.[1] || "自动";
}

// 262144 -> 256K, 200000 -> 200K, 1048576 -> 1M; 0 is not known.
export function formatTokens(n) {
  if (!Number.isFinite(n) || n <= 0) return "";
  for (const [unit, size] of [["M", 1000000], ["M", 1048576], ["K", 1000], ["K", 1024]]) {
    if (n >= size && n % size === 0) return `${n / size}${unit}`;
  }
  return n >= 1000 ? `${Math.round(n / 1000)}K` : String(n);
}

export function formatBytes(n) {
  if (!Number.isFinite(n) || n <= 0) return "";
  return n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`;
}

const SOURCES = { upstream: "供应商列表", catalog: "models.dev", name: "模型名称" };

export function sourceLabel(source) {
  return SOURCES[source] || "";
}

export function selectionFrom(list) {
  const ids = Array.isArray(list?.selected) ? list.selected : [];
  const model = ids.includes(list?.default_model) ? list.default_model : ids[0] || "";
  return { ids, model };
}

export function toggleModel(selection, id) {
  const has = selection.ids.includes(id);
  const ids = has ? selection.ids.filter((x) => x !== id) : [...selection.ids, id];
  const model = ids.includes(selection.model) ? selection.model : ids[0] || "";
  return { ...selection, ids, model };
}

export function setDefaultModel(selection, id) {
  if (!selection.ids.includes(id)) return toggleModel({ ...selection, model: id }, id);
  return { ...selection, model: id };
}

const utf8 = new TextEncoder();

// A model id or name as the workbench saves it (agent_models.go
// validAgentModelText): at most 128 bytes of UTF-8, no control character.
export function validModelText(text) {
  const value = String(text ?? "");
  return (typeof value.isWellFormed !== "function" || value.isWellFormed()) && utf8.encode(value).length <= 128 && !/[\u0000-\u001f\u007f-\u009f]/.test(value);
}

// A model typed by hand, for a gateway whose list leaves it out.
export function typedModel(models, id) {
  const clean = String(id || "").trim();
  if (!clean || !validModelText(clean)) return null;
  if (models.some((m) => m.id === clean)) return null;
  return { id: clean, name: clean, context_window: 0, max_tokens: 0, reasoning: false, images: false, typed: true };
}

// Every model the picker has shown, by id, so a pick keeps its facts after a
// refresh or another format leaves it out of the list.
export function rememberModels(known, models) {
  const next = new Map(known);
  for (const m of models || []) next.set(m.id, m);
  return next;
}

// What the picker lists: the list, the models typed by hand, then each pick
// neither holds, as last seen and marked 不在列表 (one never seen goes as
// typed, the workbench filling its facts in). No pick is ever out of view.
export function pickerModels(listed, typed, selection, known) {
  const models = [...(listed || []), ...typed];
  const ids = new Set(models.map((m) => m.id));
  for (const id of selection.ids) {
    if (ids.has(id)) continue;
    const seen = known.get(id);
    models.push(seen ? { ...seen, unlisted: true } : { id, name: id, context_window: 0, max_tokens: 0, reasoning: false, images: false, typed: true });
    ids.add(id);
  }
  return models;
}

// Picked models first, in the order picked, then the rest as listed; a
// query matches the id or the name.
export function visibleModels(models, selection, query = "") {
  const q = query.trim().toLowerCase();
  const match = (m) => !q || m.id.toLowerCase().includes(q) || (m.name || "").toLowerCase().includes(q);
  const byID = new Map(models.map((m) => [m.id, m]));
  const picked = selection.ids.map((id) => byID.get(id)).filter(Boolean);
  const rest = models.filter((m) => !selection.ids.includes(m.id));
  return [...picked, ...rest].filter(match);
}

// What add_api_key and set_models take. A typed model sends no facts, so
// the workbench fills them in as for a listed one.
export function selectionPayload(models, selection) {
  const byID = new Map(models.map((m) => [m.id, m]));
  const picks = selection.ids.map((id) => {
    const m = byID.get(id) || { id, name: id, typed: true };
    if (m.typed) return { id: m.id, name: m.name || m.id };
    return {
      id: m.id,
      name: m.name || m.id,
      context_window: m.context_window || 0,
      max_tokens: m.max_tokens || 0,
      reasoning: Boolean(m.reasoning),
      images: Boolean(m.images),
    };
  });
  return { models: picks, model: picks.length ? selection.model : "" };
}
