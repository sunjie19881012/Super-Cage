import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { LoaderCircle, Plus, RefreshCw } from "lucide-react";
import { api } from "./api";
import { InlineSelect } from "./inline-select";
import {
  MODEL_PROTOCOLS,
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
  visibleModels,
} from "./agent-model-picker-state.mjs";
import "./agent-model-picker.css";

// The models of an API key: fetched once when this opens (the workbench
// keeps a saved account's list until 刷新), picked, one of them the default.
// It reports {models, model, protocol, base_url, touched} to the form that
// saves it; base_url is the base the list answered at when the typed one
// lacked its /v1, and saving it counts as a change.
export function AgentModelPicker({ agentId, request, initialProtocol = "", disabled, onChange }) {
  const [protocol, setProtocol] = useState(initialProtocol);
  const [list, setList] = useState(null);
  const [known, setKnown] = useState(() => new Map());
  const [typed, setTyped] = useState([]);
  const [selection, setSelection] = useState({ ids: [], model: "" });
  const [touched, setTouched] = useState(false);
  const [query, setQuery] = useState("");
  const [draftID, setDraftID] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const ticket = useRef(0);
  const touchedRef = useRef(false);
  const requestKey = JSON.stringify(request);

  const fetchList = useCallback(async (refresh) => {
    const current = ++ticket.current;
    setLoading(true);
    setError("");
    // A /v1 base belongs to the list it was found for; a new request (another
    // interface type, a refresh) must find it again or save the address as typed.
    setList((prev) => (prev?.base_url ? { ...prev, base_url: "" } : prev));
    try {
      const result = await api(agentModelsPath(agentId), { ...JSON.parse(requestKey), protocol, refresh });
      if (current !== ticket.current) return;
      setList(result);
      setKnown((prev) => rememberModels(prev, result.models));
      setError(result.error || "");
      if (!touchedRef.current) setSelection(selectionFrom(result));
    } catch (e) {
      if (current === ticket.current) setError(e.message);
    } finally {
      if (current === ticket.current) setLoading(false);
    }
  }, [agentId, requestKey, protocol]);

  useEffect(() => {
    void fetchList(false);
    return () => { ticket.current += 1; };
  }, [fetchList]);

  const models = useMemo(() => pickerModels(list?.models, typed, selection, known), [list, typed, selection, known]);
  const baseURL = list?.base_url || "";
  useEffect(() => {
    onChange?.({ ...selectionPayload(models, selection), protocol, base_url: baseURL, touched: touched || Boolean(baseURL) });
  }, [models, selection, protocol, baseURL, touched, onChange]);

  const change = (next) => {
    touchedRef.current = true;
    setTouched(true);
    setSelection(next);
  };
  const addTyped = () => {
    const model = typedModel(models, draftID);
    if (!model) return;
    setTyped((prev) => [...prev, model]);
    change(toggleModel(selection, model.id));
    setDraftID("");
  };

  const visible = visibleModels(models, selection, query);
  const meta = list && [
    list.list_url,
    list.fetch_ms > 0 && `${list.fetch_ms} ms`,
    formatBytes(list.bytes),
    list.cached && "缓存",
  ].filter(Boolean).join(" · ");

  return (
    <div className="agent-models" aria-label="模型" aria-busy={loading}>
      <div className="agent-models-bar">
        <InlineSelect
          aria-label="接口类型"
          value={protocol}
          disabled={disabled || loading}
          onValueChange={(value) => { setTouched(true); setProtocol(value); }}
        >
          {MODEL_PROTOCOLS.map(([value, label]) => (
            <option key={value || "auto"} value={value}>{value ? label : `自动（${protocolLabel(list?.protocol || "")}）`}</option>
          ))}
        </InlineSelect>
        {models.length > 8 && (
          <input
            type="search"
            aria-label="搜索模型"
            placeholder="搜索模型"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            spellCheck="false"
          />
        )}
        <span className="agent-models-count" title={meta || undefined}>
          {list ? `已选 ${selection.ids.length} / ${models.length}` : ""}
        </span>
        <button
          type="button"
          className="icon-button"
          aria-label="重新获取模型列表"
          disabled={disabled || loading}
          onClick={() => void fetchList(true)}
        >
          <RefreshCw size={14} className={loading ? "spin" : undefined} />
        </button>
      </div>

      {error && <div className="error-message" role="alert">{error}</div>}
      {baseURL && <p className="agent-models-note" title={baseURL}>Base URL 将保存为 {baseURL}</p>}
      {loading && !list && (
        <p className="agent-models-note"><LoaderCircle size={14} className="spin" /> 正在获取模型列表…</p>
      )}

      {visible.length > 0 && (
        <ul className="agent-models-list">
          {visible.map((m) => {
            const picked = selection.ids.includes(m.id);
            const isDefault = picked && selection.model === m.id;
            const named = m.name && m.name !== m.id;
            return (
              <li key={m.id} data-picked={picked}>
                <label className="agent-model-pick">
                  <input
                    type="checkbox"
                    checked={picked}
                    disabled={disabled}
                    onChange={() => change(toggleModel(selection, m.id))}
                  />
                  <span className="agent-model-name" title={m.id}>
                    {named ? m.name : m.id}
                    {named && <small>{m.id}</small>}
                  </span>
                </label>
                <span className="agent-model-facts">
                  <span
                    data-source={m.source?.context_window || undefined}
                    title={m.context_window ? `上下文 · ${sourceLabel(m.source?.context_window) || "已保存"}` : "上下文未知"}
                  >
                    {formatTokens(m.context_window) || "—"}
                  </span>
                  <span
                    data-source={m.source?.max_tokens || undefined}
                    title={m.max_tokens ? `最大输出 · ${sourceLabel(m.source?.max_tokens) || "已保存"}` : "最大输出未知"}
                  >
                    {formatTokens(m.max_tokens) || "—"}
                  </span>
                  {m.reasoning && <span className="agent-model-tag">推理</span>}
                  {m.images && <span className="agent-model-tag">图像</span>}
                  {(m.unlisted || m.typed) && <span className="agent-model-tag" data-tone="muted">{m.typed ? "手动" : "不在列表"}</span>}
                </span>
                {picked && (
                  <button
                    type="button"
                    className="agent-model-default"
                    aria-pressed={isDefault}
                    disabled={disabled || isDefault}
                    onClick={() => change(setDefaultModel(selection, m.id))}
                  >
                    {isDefault ? "默认" : "设为默认"}
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {list && models.length === 0 && !error && <p className="agent-models-note">列表里没有可用的模型</p>}

      <div className="agent-models-typed">
        <input
          aria-label="手动添加模型 ID"
          placeholder="手动添加模型 ID"
          value={draftID}
          maxLength={128}
          spellCheck="false"
          disabled={disabled}
          onChange={(e) => setDraftID(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); addTyped(); } }}
        />
        <button type="button" disabled={disabled || !typedModel(models, draftID)} onClick={addTyped}>
          <Plus size={14} />
          添加
        </button>
      </div>
    </div>
  );
}
