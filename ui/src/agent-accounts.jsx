import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown,
  ArrowUp,
  ChevronDown,
  KeyRound,
  Layers,
  LoaderCircle,
  LogIn,
  Plus,
  RefreshCw,
  Settings,
  ShieldAlert,
  Smartphone,
  TerminalSquare,
  Timer,
  Trash2,
} from "lucide-react";
import { api } from "./api";
import { AgentIcon } from "./agent-icon";
import { InlineSelect } from "./inline-select";
import { LaunchAccountPolicy, launchModeLabel } from "./launch-account-policy";
import { agentAccountsPath, agentReloginMode, createAgentAccountsSequencer } from "./agent-accounts-state.mjs";
import { projectName } from "./workspace-state.mjs";
import { useWindowVisibility } from "./window-visibility";
import "./agent-accounts.css";

const STRATEGY_LABELS = {
  smart: "智能综合",
  balanced: "加权负载均衡",
  sequential: "顺序优先",
  sticky_project: "同项目亲和",
  quota_first: "额度重置优先",
  drain: "即将重置优先",
};

// The model picker is its own chunk, fetched the first time a form asks
// for models: nothing of it loads, and no list is fetched, until then.
const loadModelPicker = () => import("./agent-model-picker");

function formatCooldown(secondsLeft) {
  if (secondsLeft <= 0) return "即将恢复";
  if (secondsLeft < 60) return `${secondsLeft}秒`;
  const m = Math.ceil(secondsLeft / 60);
  if (m < 60) return `${m}分钟`;
  const h = Math.floor(m / 60);
  return `${h}小时${m % 60 ? ` ${m % 60}分` : ""}`;
}

function formatResetCountdown(seconds) {
  if (seconds <= 0) return "已重置";
  if (seconds < 60) return `${seconds}秒后重置`;
  const minutes = Math.ceil(seconds / 60);
  if (minutes < 60) return `${minutes}分后重置`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}时${minutes % 60 ? ` ${minutes % 60}分` : ""}后重置`;
  const days = Math.floor(hours / 24);
  return `${days}天${hours % 24 ? ` ${hours % 24}时` : ""}后重置`;
}

function AgentQuotaMeters({ quota, accentColor, now }) {
  if (!quota || (!quota.five_hour && !quota.seven_day)) return null;
  const rows = [
    ["5h", quota.five_hour],
    ["7d", quota.seven_day],
  ].filter(([, snap]) => Boolean(snap));
  if (!rows.length) return null;

  return (
    <div className="agent-quota-grid" aria-label="实时订阅配额">
      {rows.map(([period, snap]) => {
        const hasPct = Number.isFinite(snap.used_percentage);
        const pct = hasPct ? Math.max(0, Math.min(100, Math.round(snap.used_percentage))) : 0;
        const resetsAt = Number(snap.resets_at) || 0;
        const remaining = resetsAt > 0 ? resetsAt - now : null;
        const expired = remaining !== null && remaining <= 0;
        const tier = expired ? "ok" : pct >= 90 ? "high" : pct >= 75 ? "warn" : "ok";
        return (
          <div key={period} className="agent-quota-row" data-tier={tier} role="group" aria-label={`${period} 配额`}>
            <span className="agent-quota-period">{period}</span>
            <div className="agent-quota-bar" aria-hidden="true">
              <div
                className="agent-quota-fill"
                style={{
                  width: `${hasPct && !expired ? pct : 0}%`,
                  background: tier === "ok" ? (accentColor || "var(--accent)") : undefined,
                }}
              />
            </div>
            <div className="agent-quota-reading">
              {hasPct && <strong>{expired ? "0%" : `${pct}%`}</strong>}
              {remaining !== null && (
                <span className="agent-quota-reset">
                  <Timer size={11} aria-hidden="true" />
                  {formatResetCountdown(remaining)}
                </span>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function hostOf(url) {
  try {
    return new URL(url).host;
  } catch {
    return url || "";
  }
}

function ModelsField({ agentId, request, initialProtocol, disabled, onChange }) {
  const [Picker, setPicker] = useState(null);
  const [failed, setFailed] = useState("");
  useEffect(() => {
    let live = true;
    loadModelPicker().then(
      (mod) => { if (live) setPicker(() => mod.AgentModelPicker); },
      (e) => { if (live) setFailed(e.message); },
    );
    return () => { live = false; };
  }, []);
  if (failed) return <div className="error-message" role="alert">{failed}</div>;
  if (!Picker) return <p className="claude-profile-note"><LoaderCircle size={14} className="spin" /> 正在加载…</p>;
  return <Picker agentId={agentId} request={request} initialProtocol={initialProtocol} disabled={disabled} onChange={onChange} />;
}

function EnvVarField({ envVars, value, onChange }) {
  if (envVars.length === 1) return null;
  return (
    <label>
      环境变量
      {envVars.length > 1 ? (
        <InlineSelect aria-label="环境变量" value={value} onValueChange={onChange}>
          {envVars.map((v) => <option key={v} value={v}>{v}</option>)}
        </InlineSelect>
      ) : (
        <input required value={value} onChange={(e) => onChange(e.target.value)} placeholder="OPENAI_API_KEY" spellCheck="false" />
      )}
    </label>
  );
}

function AddAPIKeyForm({ spec, busy, submitting, onSubmit, onCancel }) {
  const envVars = spec.auth?.api_key_env_vars || [];
  const [label, setLabel] = useState("");
  const [key, setKey] = useState("");
  const [envVar, setEnvVar] = useState(envVars[0] || "");
  const [baseURL, setBaseURL] = useState("");
  const [modelsOpen, setModelsOpen] = useState(false);
  const [picked, setPicked] = useState(null);
  const request = useMemo(
    () => ({ api_key: key.trim(), base_url: baseURL.trim(), env_var: envVar.trim() }),
    [key, baseURL, envVar],
  );
  // A list belongs to the key and address it was fetched with.
  const edit = (set) => (value) => { set(value); setModelsOpen(false); setPicked(null); };

  const submit = async (e) => {
    e.preventDefault();
    if (!request.api_key) return;
    const body = { action: "add_api_key", label: label.trim(), ...request };
    if (modelsOpen && picked) {
      Object.assign(body, { models: picked.models, model: picked.model, protocol: picked.protocol });
      // the list answered under the typed base's /v1: the CLI is given that
      // (only that: editing the address closes the list, see edit above)
      if (picked.base_url && picked.base_url === request.base_url.replace(/\/+$/, "") + "/v1") body.base_url = picked.base_url;
    }
    try {
      await onSubmit(body);
    } catch {
      // The panel shows the error; the form keeps what was typed.
    }
  };

  return (
    <form className="agent-apikey-form" onSubmit={submit} aria-label="添加 API Key">
      <div className="agent-apikey-grid">
        <label>
          名称
          <input value={label} onChange={(e) => setLabel(e.target.value)} placeholder="可选" maxLength={64} />
        </label>
        <label>
          API Key
          <input
            required
            type="password"
            autoComplete="new-password"
            value={key}
            onChange={(e) => edit(setKey)(e.target.value)}
            placeholder="sk-…"
          />
        </label>
        <EnvVarField envVars={envVars} value={envVar} onChange={edit(setEnvVar)} />
        <label>
          Base URL
          <input
            value={baseURL}
            onChange={(e) => edit(setBaseURL)(e.target.value)}
            placeholder="可选，例如 https://api.example.com/v1"
            spellCheck="false"
          />
        </label>
      </div>
      {modelsOpen ? (
        <ModelsField agentId={spec.id} request={request} disabled={busy} onChange={setPicked} />
      ) : (
        <button type="button" className="agent-models-open" disabled={busy || !request.api_key} onClick={() => setModelsOpen(true)}>
          <Layers size={14} />
          获取模型
        </button>
      )}
      <div className="agent-form-actions">
        <button type="button" onClick={onCancel}>取消</button>
        <button type="submit" className="primary" disabled={busy || !request.api_key}>
          {submitting ? <LoaderCircle size={14} className="spin" /> : <Plus size={14} />}
          保存
        </button>
      </div>
    </form>
  );
}

function AccountEditForm({ account, spec, isAPIKey, cooling, busy, onMutate, onConfirm, onClose, displayName }) {
  const envVars = spec.auth?.api_key_env_vars || [];
  const [label, setLabel] = useState(account.label || "");
  const [weight, setWeight] = useState(String(account.weight || 10));
  const [maxConc, setMaxConc] = useState(String(account.max_concurrency || 0));
  const [group, setGroup] = useState(account.handoff_group || "");
  const [newKey, setNewKey] = useState("");
  const [baseURL, setBaseURL] = useState(account.base_url || "");
  const [envVar, setEnvVar] = useState(account.env_var || envVars[0] || "");

  const save = async (e) => {
    e.preventDefault();
    const payload = {
      action: "update",
      id: account.id,
      label: label.trim(),
      weight: Math.max(1, Math.min(100, Number(weight) || 10)),
      max_concurrency: Math.max(0, Math.min(64, Number(maxConc) || 0)),
      handoff_group: group.trim(),
    };
    if (isAPIKey) {
      // The default model and provider are kept as they are; models are picked under 模型.
      Object.assign(payload, {
        env_var: envVar.trim() || account.env_var || envVars[0] || "",
        base_url: baseURL.trim(),
        model: account.model || "",
        provider: account.provider || "",
      });
      if (newKey.trim()) payload.api_key = newKey.trim();
    }
    try {
      await onMutate(payload);
      onClose();
    } catch {
      // Shown by the panel.
    }
  };

  const remove = async () => {
    if (!await onConfirm({
      title: `移除 ${displayName}？`,
      body: isAPIKey ? "将从调度池移除该账号并清理其隔离 API Key 凭证文件。" : "将从调度池移除该账号。客机中的独立登录目录会保留。",
      confirm: "移除账号",
    })) return;
    await onMutate({ action: "remove", id: account.id }).catch(() => {});
  };

  return (
    <form className="agent-account-edit" onSubmit={save} aria-label={`${displayName} 的设置`}>
      <div className="agent-apikey-grid">
        <label>
          名称
          <input aria-label="账号备注" maxLength={64} value={label} onChange={(e) => setLabel(e.target.value)} />
        </label>
        <label>
          权重
          <input type="number" min={1} max={100} value={weight} onChange={(e) => setWeight(e.target.value)} />
        </label>
        <label>
          并发上限
          <input type="number" min={0} max={64} value={maxConc} onChange={(e) => setMaxConc(e.target.value)} placeholder="0 为不限" />
        </label>
        <label>
          分组
          <input maxLength={64} value={group} onChange={(e) => setGroup(e.target.value)} placeholder="可选" />
        </label>
        {isAPIKey && (
          <>
            <label>
              新 API Key
              <input type="password" autoComplete="new-password" value={newKey} onChange={(e) => setNewKey(e.target.value)} placeholder="留空不变" />
            </label>
            <label>
              Base URL
              <input value={baseURL} onChange={(e) => setBaseURL(e.target.value)} placeholder="可选" spellCheck="false" />
            </label>
            <EnvVarField envVars={envVars} value={envVar} onChange={setEnvVar} />
          </>
        )}
      </div>
      <div className="agent-form-actions">
        <button
          type="button"
          className="text-button"
          disabled={busy}
          onClick={() => onMutate(cooling
            ? { action: "cooldown", id: account.id, cooldown_seconds: -1 }
            : { action: "cooldown", id: account.id, error_kind: "rate_limit", cooldown_seconds: 300 }).catch(() => {})}
        >
          <Timer size={14} />
          {cooling ? "结束冷却" : "冷却 5 分钟"}
        </button>
        <button type="button" className="text-button agent-remove" disabled={busy} onClick={remove}>
          <Trash2 size={14} />
          移除
        </button>
        <span className="agent-form-spacer" />
        <button type="button" onClick={onClose}>取消</button>
        <button type="submit" className="primary" disabled={busy}>保存</button>
      </div>
    </form>
  );
}

function AccountModels({ spec, account, busy, onMutate, onClose }) {
  const [picked, setPicked] = useState(null);
  const request = useMemo(() => ({ account_id: account.id }), [account.id]);
  const save = async () => {
    try {
      await onMutate({ action: "set_models", id: account.id, models: picked.models, model: picked.model, protocol: picked.protocol,
        ...(picked.base_url ? { base_url: picked.base_url } : {}) });
      onClose();
    } catch {
      // Shown by the panel.
    }
  };
  return (
    <div className="agent-account-models">
      <ModelsField agentId={spec.id} request={request} initialProtocol={account.protocol || ""} disabled={busy} onChange={setPicked} />
      <div className="agent-form-actions">
        <span className="agent-form-spacer" />
        <button type="button" onClick={onClose}>取消</button>
        <button type="button" className="primary" disabled={busy || !picked?.touched} onClick={save}>保存</button>
      </div>
    </div>
  );
}

function AgentAccountCard({
  account,
  index,
  spec,
  activeCount,
  now,
  busy,
  onMutate,
  onLaunchWithAccount,
  onStartLogin,
  onConfirm,
}) {
  const [panel, setPanel] = useState("");
  const displayName = account.label || account.email || account.username || account.provider || account.key_hint || `账号 ${index + 1}`;
  const cooldownLeft = (account.cooldown_until || 0) - now;
  const cooling = cooldownLeft > 0;
  const isAPIKey = account.auth_mode === "api_key" || account.source === "api_key";
  const hasHealth = typeof account.health_ewma === "number" && Number.isFinite(account.health_ewma);
  const healthPct = hasHealth ? Math.round(Math.max(0, Math.min(1, account.health_ewma)) * 100) : 100;
  const healthTier = healthPct >= 80 ? "good" : healthPct >= 50 ? "warn" : "bad";
  const toggle = (name) => setPanel((open) => (open === name ? "" : name));
  const details = [
    account.email && account.email !== displayName && account.email,
    account.username && account.username !== displayName && `@${account.username}`,
    !isAPIKey && account.provider,
    account.key_hint,
    account.base_url && hostOf(account.base_url),
    account.model && `默认 ${account.model}`,
    activeCount > 0 && `${activeCount}${account.max_concurrency > 0 ? ` / ${account.max_concurrency}` : ""} 个终端`,
    (account.weight || 10) !== 10 && `权重 ${account.weight}`,
    account.handoff_group && `分组 ${account.handoff_group}`,
  ].filter(Boolean).join(" · ");

  return (
    <article className="agent-account-card" data-cooling={cooling} data-enabled={account.enabled} aria-label={displayName}>
      <div className="claude-profile-heading">
        <span className="claude-profile-avatar" style={{ background: `color-mix(in srgb, ${spec.accent_color || "var(--accent)"} 13%, var(--paper))` }}>
          <AgentIcon agentId={spec.id} accountNumber={index + 1} accentColor={spec.accent_color} size={28} />
        </span>
        <div className="claude-profile-identity">
          <div className="claude-profile-name">
            <h4 title={displayName}>{displayName}</h4>
            <span className="claude-profile-plan">{isAPIKey ? "API Key" : account.plan || "OAuth"}</span>
          </div>
          <div className="claude-profile-meta">
            <span className="claude-profile-status" data-ready={!cooling && account.status === "ready"}>
              {cooling
                ? `冷却 ${formatCooldown(cooldownLeft)}`
                : account.status === "ready"
                  ? "就绪"
                  : account.status === "signed_out"
                    ? "需要登录"
                    : "待检查"}
            </span>
            {cooling && account.last_error_kind && (
              <span className="agent-cooldown-badge"><ShieldAlert size={12} />{account.last_error_kind}</span>
            )}
            {healthPct < 100 && (
              <span className="agent-health-badge" data-tier={healthTier} title="健康度">健康 {healthPct}%</span>
            )}
            {details && <span className="claude-profile-email" title={details}>{details}</span>}
          </div>
        </div>
        <div className="claude-profile-actions">
          <label className="check-line claude-participation">
            <input
              type="checkbox"
              aria-label="参与自动调度"
              checked={account.enabled}
              disabled={busy}
              onChange={(e) => onMutate({ action: "update", id: account.id, enabled: e.target.checked }).catch(() => {})}
            />
            <span className="claude-switch-track" aria-hidden="true" />
            <span>{account.enabled ? "调度" : "停用"}</span>
          </label>
          {isAPIKey && (
            <button type="button" className="quiet-button" aria-expanded={panel === "models"} disabled={busy} onClick={() => toggle("models")}>
              <Layers size={14} />
              {account.model_count > 0 ? `${account.model_count} 个模型` : "模型"}
            </button>
          )}
          {!isAPIKey && account.source !== "default" && account.status === "signed_out" && (
            <button type="button" className="quiet-button" disabled={busy} onClick={() => onStartLogin?.(spec.id, account.id, agentReloginMode(account))}>
              <LogIn size={14} />
              重新登录
            </button>
          )}
          <button
            type="button"
            className="quiet-button claude-icon-action"
            aria-label="用此账号打开终端"
            title="用此账号打开终端"
            disabled={busy}
            onClick={() => onLaunchWithAccount?.(spec.id, account.id)}
          >
            <TerminalSquare size={15} />
          </button>
          <button
            type="button"
            className="quiet-button claude-icon-action"
            aria-label="检查状态"
            title="检查状态"
            disabled={busy}
            onClick={() => onMutate({ action: "refresh", id: account.id }).catch(() => {})}
          >
            <RefreshCw size={15} />
          </button>
          <button
            type="button"
            className="quiet-button claude-icon-action claude-profile-toggle"
            aria-expanded={panel === "edit"}
            aria-label={panel === "edit" ? "收起设置" : "账号设置"}
            title="账号设置"
            onClick={() => toggle("edit")}
          >
            <ChevronDown size={15} />
          </button>
        </div>
      </div>

      <AgentQuotaMeters quota={account.quota} accentColor={spec.accent_color} now={now} />

      {panel === "edit" && (
        <AccountEditForm
          account={account}
          spec={spec}
          isAPIKey={isAPIKey}
          cooling={cooling}
          busy={busy}
          onMutate={onMutate}
          onConfirm={onConfirm}
          onClose={() => setPanel("")}
          displayName={displayName}
        />
      )}
      {panel === "models" && (
        <AccountModels spec={spec} account={account} busy={busy} onMutate={onMutate} onClose={() => setPanel("")} />
      )}
    </article>
  );
}

export function AgentAccountsPanel({
  agentId,
  workspace,
  projects = [],
  projectGroups = [],
  running,
  environmentBusy,
  onConfirm,
  onStartLogin,
  onLaunchAgent,
  onOpenSettings,
  onChanged,
}) {
  const windowVisible = useWindowVisibility();
  const [state, setState] = useState(null);
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [showAPIKeyForm, setShowAPIKeyForm] = useState(false);
  const [now, setNow] = useState(() => Math.floor(Date.now() / 1000));

  const [sequencer] = useState(() => createAgentAccountsSequencer());
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const load = useCallback(async (forceRefresh = false) => {
    const req = sequencer.begin();
    setLoading(true);
    try {
      const result = await api(agentAccountsPath(agentId, { workspace, forceRefresh }));
      if (sequencer.isCurrent(req)) {
        setState(result);
        setError("");
      }
    } catch (e) {
      if (sequencer.isCurrent(req)) setError(e.message);
    } finally {
      if (sequencer.isCurrent(req)) setLoading(false);
    }
  }, [agentId, workspace, sequencer]);

  useEffect(() => {
    void load(false);
    return () => { sequencer.invalidate(); };
  }, [load, sequencer]);

  // Lightweight clock ONLY while at least one account is cooling down or has a live quota reset countdown.
  const hasCooldown = Boolean(state?.accounts?.some((a) => (a.cooldown_until || 0) > now));
  const hasQuotaCountdown = Boolean(state?.accounts?.some((a) =>
    (a.quota?.five_hour?.resets_at || 0) > now || (a.quota?.seven_day?.resets_at || 0) > now,
  ));
  useEffect(() => {
    if (!windowVisible || (!hasCooldown && !hasQuotaCountdown)) return;
    setNow(Math.floor(Date.now() / 1000));
    const intervalMs = hasCooldown ? 1000 : 30000;
    const timer = setInterval(() => setNow(Math.floor(Date.now() / 1000)), intervalMs);
    return () => clearInterval(timer);
  }, [hasCooldown, hasQuotaCountdown, windowVisible]);

  const mutate = async (body) => {
    const req = sequencer.beginMutation();
    setLoading(false);
    setSubmitting(true);
    setError("");
    try {
      const result = await api(agentAccountsPath(agentId, { workspace }), body);
      if (sequencer.isCurrent(req)) {
        setState(result);
      }
      onChanged?.();
      return result;
    } catch (e) {
      if (sequencer.isCurrent(req)) setError(e.message);
      throw e;
    } finally {
      const stillSubmitting = sequencer.endMutation();
      if (mounted.current) setSubmitting(stillSubmitting);
    }
  };

  const addAPIKey = async (body) => {
    await mutate(body);
    setShowAPIKeyForm(false);
  };

  const spec = state?.agent;
  const accounts = state?.accounts || [];
  const scheduling = state?.scheduling || { mode: "smart", project_affinity_minutes: 120, auto_cooldown: true, project_pins: {} };
  const schedulingBase = state?.scheduling_api >= 1 ? {} : scheduling;
  const preview = state?.schedule_preview;
  const busy = environmentBusy || submitting;

  const groups = useMemo(() => {
    return [...new Set(accounts.map((a) => a.handoff_group).filter(Boolean))];
  }, [accounts]);

  const pinWorkspaces = useMemo(() => {
    return [...new Set([workspace, ...projects, ...Object.keys(scheduling.project_pins || {})].filter(Boolean))];
  }, [workspace, projects, scheduling.project_pins]);

  const moveOrder = async (index, delta) => {
    const next = accounts.map((a) => a.id);
    const target = index + delta;
    if (target < 0 || target >= next.length) return;
    [next[index], next[target]] = [next[target], next[index]];
    await mutate({ action: "scheduling", scheduling: schedulingBase, order: next }).catch(() => {});
  };

  if (loading && !state) {
    return (
      <div className="agent-accounts-page">
        <p className="claude-profile-note"><LoaderCircle size={15} className="spin" /> 正在加载…</p>
      </div>
    );
  }

  if (!spec) {
    return (
      <div className="agent-accounts-page">
        <div className="error-message" role="alert">{error || "未找到该 Agent 的配置信息。"}</div>
      </div>
    );
  }

  const methods = spec.auth?.methods || [];
  const next = preview?.account_id ? `下次使用 ${preview.label}` : accounts.length ? preview?.reason || "暂无可用账号" : "";

  return (
    <div className="agent-accounts-page">
      <section className="agent-accounts-hero" aria-label={`${spec.name} 概览`}>
        <div className="agent-accounts-hero-id">
          <AgentIcon agentId={spec.id} glyph={spec.glyph} accentColor={spec.accent_color} size={34} />
          <div>
            <h3>{spec.name}</h3>
            <p title={preview?.reason || undefined}>{[`${accounts.length} 个账号`, next].filter(Boolean).join(" · ")}</p>
          </div>
        </div>
        <div className="agent-accounts-hero-actions">
          <button type="button" className="primary" disabled={!running || busy} onClick={() => onLaunchAgent?.(spec.id, "")}>
            <TerminalSquare size={15} />
            新建终端
          </button>
          <button type="button" className="icon-button" aria-label="终端与安装设置" title="终端与安装设置" onClick={() => onOpenSettings?.()}>
            <Settings size={16} />
          </button>
          <button type="button" className="icon-button" aria-label="刷新账号状态" title="刷新账号状态" disabled={loading || busy} onClick={() => load(true)}>
            <RefreshCw size={16} className={loading ? "spin" : undefined} />
          </button>
        </div>
      </section>

      {state.login_notice && <p className="claude-profile-note" role="status">{state.login_notice}</p>}
      {error && <div className="error-message" role="alert">{error}</div>}

      <div className="agent-auth-bar">
        {methods.includes("oauth") && (
          <button type="button" disabled={!running || busy} onClick={() => onStartLogin?.(spec.id, "", "")}>
            <LogIn size={15} />
            登录新账号
          </button>
        )}
        {methods.includes("device_code") && (
          <button type="button" disabled={!running || busy} onClick={() => onStartLogin?.(spec.id, "", "device")}>
            <Smartphone size={15} />
            设备码登录
          </button>
        )}
        {/* Provider sign-ins the installed CLI reported (pi's Google AI Ultra plan). */}
        {(state.logins || []).map((login) => (
          <button key={login.id} type="button" disabled={!running || busy} onClick={() => onStartLogin?.(spec.id, "", login.id)}>
            <LogIn size={15} />
            {login.label}
          </button>
        ))}
        {methods.includes("api_key") && (
          <button type="button" aria-expanded={showAPIKeyForm} disabled={!running || busy} onClick={() => setShowAPIKeyForm((v) => !v)}>
            <KeyRound size={15} />
            添加 API Key
          </button>
        )}
      </div>

      {showAPIKeyForm && (
        <AddAPIKeyForm spec={spec} busy={busy} submitting={submitting} onSubmit={addAPIKey} onCancel={() => setShowAPIKeyForm(false)} />
      )}

      {state.detected && (
        <article className="claude-profile claude-detected" aria-label="已发现的默认登录">
          <div className="claude-profile-heading">
            <span className="claude-profile-avatar">
              <AgentIcon agentId={spec.id} glyph={spec.glyph} accentColor={spec.accent_color} size={28} />
            </span>
            <div className="claude-profile-identity">
              <div className="claude-profile-name">
                <h4>{state.detected.email || state.detected.username || state.detected.provider || `${spec.short_name} 默认登录`}</h4>
                {state.detected.plan && <span className="claude-profile-plan">{state.detected.plan}</span>}
              </div>
              <div className="claude-profile-meta">
                <span className="claude-profile-status" data-ready="true">普通终端 · 已登录，未加入</span>
              </div>
            </div>
            <div className="claude-profile-actions">
              <button type="button" className="quiet-button" disabled={busy} onClick={() => mutate({ action: "join" }).catch(() => {})}>
                <Plus size={14} />
                加入调度
              </button>
              <button
                type="button"
                className="quiet-button claude-icon-action"
                aria-label="重新检测"
                title="重新检测"
                disabled={busy}
                onClick={() => mutate({ action: "refresh_default" }).catch(() => {})}
              >
                <RefreshCw size={15} />
              </button>
            </div>
          </div>
        </article>
      )}

      {accounts.length === 0 ? (
        <div className="claude-profile-empty">
          <p>还没有 {spec.short_name} 账号</p>
        </div>
      ) : (
        <div className="agent-account-list">
          {accounts.map((acc, idx) => (
            <AgentAccountCard
              key={acc.id}
              account={acc}
              index={idx}
              spec={spec}
              activeCount={state.active_counts?.[acc.id] || 0}
              now={now}
              busy={busy}
              onMutate={mutate}
              onLaunchWithAccount={onLaunchAgent}
              onStartLogin={onStartLogin}
              onConfirm={onConfirm}
            />
          ))}
        </div>
      )}

      {accounts.length > 0 && (
        <details className="claude-scheduling">
          <summary>调度 · {launchModeLabel(scheduling.mode, STRATEGY_LABELS)}</summary>
          <div className="agent-scheduling-grid">
            <LaunchAccountPolicy scheduling={scheduling} accounts={accounts} enabled={state.scheduling_api >= 1}
              busy={busy} label="调度策略" legacyModes={STRATEGY_LABELS} change={body => mutate(body).catch(() => {})} />
            <label>
              项目亲和
              <InlineSelect
                aria-label="项目亲和"
                value={String(scheduling.project_affinity_minutes ?? 120)}
                disabled={busy}
                onValueChange={(val) => mutate({
                  action: "scheduling",
                  scheduling: { ...schedulingBase, project_affinity_minutes: Number(val) },
                }).catch(() => {})}
              >
                <option value="0">关闭</option>
                <option value="15">15 分钟</option>
                <option value="30">30 分钟</option>
                <option value="120">2 小时</option>
                <option value="360">6 小时</option>
                <option value="1440">24 小时</option>
              </InlineSelect>
            </label>
          </div>

          <label className="check-line agent-scheduling-check">
            <input
              type="checkbox"
              aria-label="限流时自动冷却"
              checked={scheduling.auto_cooldown !== false}
              disabled={busy}
              onChange={(e) => mutate({
                action: "scheduling",
                scheduling: { ...schedulingBase, auto_cooldown: e.target.checked },
              }).catch(() => {})}
            />
            限流时自动冷却
          </label>

          {accounts.length > 1 && (
            <div className="agent-scheduling-block">
              <strong>账号顺序</strong>
              <div className="claude-account-order">
                {accounts.map((a, idx) => (
                  <div key={a.id}>
                    <span>{idx + 1}. {a.label || a.email || a.username || a.key_hint || a.id}</span>
                    <button type="button" className="icon-button" disabled={busy || idx === 0} aria-label="上移" onClick={() => moveOrder(idx, -1)}>
                      <ArrowUp size={14} />
                    </button>
                    <button type="button" className="icon-button" disabled={busy || idx === accounts.length - 1} aria-label="下移" onClick={() => moveOrder(idx, 1)}>
                      <ArrowDown size={14} />
                    </button>
                  </div>
                ))}
              </div>
            </div>
          )}

          {pinWorkspaces.length > 0 && (
            <div className="agent-pins-list agent-scheduling-block">
              <strong>项目绑定</strong>
              {pinWorkspaces.map((ws) => {
                const currentPin = scheduling.project_pins?.[ws] || "";
                return (
                  <div key={ws} className="agent-pin-row">
                    <span title={ws}>{projectName(ws, projectGroups)}</span>
                    <InlineSelect
                      aria-label={`${projectName(ws, projectGroups)} 绑定账号`}
                      value={currentPin}
                      disabled={busy}
                      onValueChange={(pinTarget) => mutate({ action: "pin_project", workspace: ws, pin_target: pinTarget }).catch(() => {})}
                    >
                      <option value="">跟随调度</option>
                      {accounts.map((a) => (
                        <option key={a.id} value={`account:${a.id}`}>
                          {a.label || a.email || a.username || a.key_hint}
                        </option>
                      ))}
                      {groups.map((g) => (
                        <option key={g} value={`group:${g}`}>
                          分组 {g}
                        </option>
                      ))}
                    </InlineSelect>
                  </div>
                );
              })}
            </div>
          )}
        </details>
      )}
    </div>
  );
}
