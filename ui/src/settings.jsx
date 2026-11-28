import { ArchivedSessions } from "./cli-sessions";
import { MonitorSmartphone } from "lucide-react";
import { PasswordVaultSettings } from "./password-vault";
import { KeyRound } from "lucide-react";
import { InlineSelect } from "./inline-select";
import { clientKeyboard, getClientContext, isCloudWorkbench, isRemoteClient, saveClientKeyboard } from "./client-context.mjs";
import { shortcut, usesControl } from "./platform.mjs";
import React, { Suspense, lazy, useEffect, useMemo, useRef, useState } from "react";
import {
  Globe2,
  Clock3,
  FolderOpen,
  Check,
  LoaderCircle,
  RotateCcw,
  ArrowLeft,
  Settings,
  Palette,
  UserRound,
  Archive,
  Info,
  SquareTerminal,
  Blocks,
  Bot,
} from "lucide-react";
import { api } from "./api";
import "./settings.css";
import { SafetyMessage } from "./safety-message";
import { AppearanceSettings } from "./appearance-settings";
import { AgentSettings } from "./agent-settings";
import { AgentIcon } from "./agent-icon";
import { OrcaSettingsCard } from "./orca-panel";
import { T3CodeSettingsCard } from "./t3code-panel";
import { ProxySettings } from "./proxy-settings";
import { ExitPolicyFields } from "./exit-policy";
import { canonicalExitPolicy } from "./safety-state.mjs";
import { EnvironmentVersions } from "./environment-versions";
import { EnvironmentStorage } from "./environment-storage";
import { EnvironmentCache } from "./environment-cache";
import { ResourceSettings } from "./resources";
import { DiagnosticSettings } from "./diagnostics.jsx";
import { MacOSLogin } from "./macos-login";
import { ScreenSharingChecks } from "./macos-screen-sharing";
import { AccountSettings } from "./account";
import { AboutSettings } from "./about-settings";
import { EmptyState } from "./drawings";
import { useOtherClientsRow } from "./other-clients-row";
import "./settings-pages.css";
// Loaded when its section opens (design 5.13: the UI costs nothing until then).
// Detecting this computer's terminal applications runs only while this
// section is open, so its code loads with it.
const LocalTerminalPage = lazy(() => import("./local-terminal-page.jsx"));
// 设备 (phones and other computers) is loaded the same way: asking the host for the device list starts with it.
const DevicesPage = lazy(() => import("./devices-page.jsx"));
// 其他客户端: its code loads when the section opens; the row itself only exists
// when something can be added (other-clients-row.js).
const OtherClientsSection = lazy(() => import("./other-clients-section.jsx"));
const ExternalSessionRestore = lazy(() => import("./external_session_restore.jsx"));
const sections = [
  ["account", "账户", UserRound],
  ["vault", "密码保险箱", KeyRound],
  ["archived-sessions", "已归档会话", Archive],
  ["keyboard", "通用", Settings],
  ["agents", "Agent CLI", Bot],
  ["orca", "Orca Server"],
  ["external-session-restore", "原应用会话恢复", RotateCcw],
  ["t3code", "T3 Code"],
  ["appearance", "外观", Palette],
  ["devices", "设备", MonitorSmartphone],
  ["local-terminal", "本机终端", SquareTerminal],
  ["network", "网络与代理", Globe2],
  ["region", "时区与语言", Clock3],
  ["project", "环境与恢复", RotateCcw],
  ["other-clients", "其他客户端", Blocks],
  ["about", "关于", Info],
];
export function SettingsPanel({
  current,
  status,
  agents,
  t3code,
  magpie,
  herdr,
  orca,
  onClose,
  onSaved,
  onConfirm,
  onOpenAgentAccounts,
  onLaunchAgent,
  onOpenT3Code,
  onOpenMagpie,
  onOpenMagpieTUI,
  onOpenHerdr,
  onOpenOrca,
  onShowOrcaPair,
  initialSection = "keyboard",
}) {
  const [localKeyboard, setLocalKeyboard] = useState(() => clientKeyboard(current.keyboard));
  // Each VM runs its own workbench, so these settings belong to the VM shown here.
  const vmContext = getClientContext();
  const vmName = vmContext.virtual_machines && !isRemoteClient() ? vmContext.name || "" : "";
  // 本机终端 writes this computer's ~/.ssh, so only the window on the
  // environment's own computer manages it; the cloud path comes later.
  const localEntryAvailable = !isRemoteClient() && !isCloudWorkbench();
  const [accountDirty, setAccountDirty] = useState(false);
  const [proxyDirty, setProxyDirty] = useState(false);
  const [resourceDirty, setResourceDirty] = useState(false);
  const [localTerminalDirty, setLocalTerminalDirty] = useState(false);
  const [clientConfigDirty, setClientConfigDirty] = useState(false);
  // 本机终端: choosing the application belongs to the desktop app, the ssh
  // entry to a window on the environment's own computer.
  const showOtherClients = useOtherClientsRow();
  const shownSections = sections.filter(([id]) =>
    (id !== "local-terminal" || vmContext.desktop_gateway || localEntryAvailable) &&
    (id !== "other-clients" || showOtherClients) &&
    (id !== "orca" || orca) && (id !== "t3code" || t3code),
  );
  const [draft, setDraft] = useState({ ...current }),
    [section, setSection] = useState(initialSection),
    [probe, setProbe] = useState(null),
    [probing, setProbing] = useState(false),
    [probeFailed, setProbeFailed] = useState(false),
    [error, setError] = useState(""),
    [jobId, setJobId] = useState(""),
    [submitting, setSubmitting] = useState(false);
  const prevClaudeCommand = useRef(current.claude_terminal_command);
  useEffect(() => {
    if (prevClaudeCommand.current !== current.claude_terminal_command) {
      prevClaudeCommand.current = current.claude_terminal_command;
      setDraft((previous) => ({ ...previous, claude_terminal_command: current.claude_terminal_command }));
    }
  }, [current.claude_terminal_command]);
  const changed =
    JSON.stringify({
      ...draft,
      browser_home_url: undefined,
      exit_policy: canonicalExitPolicy(draft.exit_policy),
    }) !==
    JSON.stringify({
      ...current,
      browser_home_url: undefined,
      exit_policy: canonicalExitPolicy(current.exit_policy),
    });
  const environmentChanged = [
    "dns_url",
    "timezone",
    "locale",
    "browser_language",
    "auto_timezone",
    "auto_language",
    "exit_policy",
  ].some((k) =>
    k === "exit_policy"
      ? JSON.stringify(canonicalExitPolicy(draft[k])) !==
        JSON.stringify(canonicalExitPolicy(current[k]))
      : draft[k] !== current[k],
  );
  const busy =
    Boolean(status.job?.running) || Boolean(status.storage_recovery?.required) || probing || submitting || Boolean(jobId);
  // Project folders of the other guest systems are always read directly.
  const linuxGuest = !/^(windows|macos)/.test(status.guest_system || "");
  const update = (key, value) => {
    setDraft((p) => ({ ...p, [key]: value }));
    if (["dns_url"].includes(key)) setProbe(null);
    setError("");
  };
  const confirmDiscard = () =>
    (!changed && !accountDirty && !proxyDirty && !resourceDirty && !localTerminalDirty && !clientConfigDirty) ||
    onConfirm({
      title: "放弃尚未保存的修改？",
      body: "离开设置会丢弃这次表单修改。",
      confirm: "放弃修改",
    });
  const close = async () => {
    if (submitting || (!(status.job?.running && jobId) && !(await confirmDiscard()))) return false;
    onClose();
    return true;
  };
  const changeSection = async (id) => {
    if (id === section) return;
    if (accountDirty && !(await onConfirm({ title: "放弃尚未保存的修改？", body: "已保存的资料和密码保持不变。", confirm: "放弃修改" }))) return;
    if (proxyDirty && !(await onConfirm({ title: "放弃尚未应用的代理修改？", body: "当前代理仍按已应用的链路运行。离开会丢弃这次节点选择。", confirm: "放弃修改" }))) return;
    if (localTerminalDirty && !(await onConfirm({ title: "放弃尚未保存的本机终端设置？", body: "已保存的选择保持不变。", confirm: "放弃修改" }))) return;
    if (clientConfigDirty && !(await onConfirm({ title: "放弃尚未保存的客户端设置？", body: "离开会丢弃这次表单修改。", confirm: "放弃修改" }))) return;
    setSection(id);
  };
  useEffect(() => {
    if (section === "orca") void orca?.refresh();
    if (section === "t3code") void t3code?.refresh();
    if (section === "agents") {
      void agents?.refresh();
      void magpie?.refresh();
      void herdr?.refresh();
    }
  }, [section, orca?.refresh, t3code?.refresh, agents?.refresh, magpie?.refresh, herdr?.refresh]);
  useEffect(() => {
    if (jobId && status.job?.id === jobId && !status.job.running) {
      setJobId("");
      if (status.job.error || status.job.canceled) {
        if (status.job.settings_saved) onSaved();
        setError(status.job.error || status.job.message);
      } else {
        onSaved();
        if (!proxyDirty) onClose();
      }
    }
  }, [status.job, jobId]);
  const check = async () => {
    setProbing(true);
    setProbeFailed(false);
    setError("");
    try {
      const result = await api("/settings/probe", draft);
      setProbe(result);
      if (draft.auto_timezone)
        setDraft((previous) => ({ ...previous, timezone: result.timezone }));
      if (draft.auto_language && result.suggested_locale)
        setDraft((previous) => ({
          ...previous,
          locale: result.suggested_locale,
          browser_language: result.suggested_browser_language,
        }));
    } catch (e) {
      setError(e.message);
      setProbeFailed(true);
    } finally {
      setProbing(false);
    }
  };
  const save = async () => {
    if (busy) return;
    if (
      environmentChanged &&
      status.vm_running &&
      !(await onConfirm({
        title: "应用设置并重启环境？",
        body: "请先保存编辑器中的文件。当前终端会话会结束，浏览器的页面和登录状态将保留。",
        confirm: "保存并重启",
      }))
    )
      return;
    setError("");
    setSubmitting(true);
    try {
      const payload = { ...draft };
      delete payload.browser_home_url;
      const result = await api("/settings", payload);
      setJobId(result.id);
    } catch (e) {
      setError(e.message);
    } finally {
      setSubmitting(false);
    }
  };
  const zones = useMemo(
    () => [
      ...new Set([
        "Etc/UTC",
        current.timezone,
        ...(Intl.supportedValuesOf?.("timeZone") || []),
      ]),
    ],
    [],
  );
  const contentRef = useRef();
  useEffect(() => {
    contentRef.current?.scrollTo(0, 0);
  }, [section]);
  const currentLoc = probe || status.location;
  const closeRef = useRef(close);
  closeRef.current = close;
  useEffect(() => {
    const previous = document.activeElement;
    document.getElementById("settings-back")?.focus();
    const dismiss = (event) => {
      if (document.querySelector('[role="dialog"]')) return;
      if (event.type === "cage-close-modal" || event.key === "Escape") {
        event.preventDefault();
        closeRef.current();
      }
    };
    document.addEventListener("keydown", dismiss);
    document.addEventListener("cage-close-modal", dismiss);
    return () => {
      document.removeEventListener("keydown", dismiss);
      document.removeEventListener("cage-close-modal", dismiss);
      previous?.focus?.();
    };
  }, []);
  return (
    <section className="settings-page" aria-label="设置">
      <aside className="settings-sidebar">
        <button
          id="settings-back"
          className="back-to-workspace"
          onClick={close}
        >
          <ArrowLeft size={17} />
          返回工作台
        </button>
        <h2>设置</h2>
        {vmName && <p className="settings-scope" title={vmName}>虚拟机 · {vmName}</p>}
        <nav aria-label="设置分组">
          {shownSections.map(([id, label, Icon]) => (
            <button
              key={id}
              className={section === id ? "selected" : ""}
              aria-current={section === id ? "page" : undefined}
              onClick={() => void changeSection(id)}
            >
              {Icon ? <Icon size={17} /> : <AgentIcon agentId={id} size={17} decorative />}
              {label}
            </button>
          ))}
        </nav>
      </aside>
      <div className="settings-main">
        <div className={(section === "archived-sessions" ? "settings-content settings-content--archives" : section === "devices" ? "settings-content settings-content--remote" : "settings-content") + (["keyboard", "appearance"].includes(section) ? "" : " settings-subpage")} data-section={section} ref={contentRef}>
          {section === "appearance" && <AppearanceSettings />}
          {section === "agents" && agents && (
            <AgentSettings
              store={agents}
              magpie={magpie}
              herdr={herdr}
              status={status}
              onConfirm={onConfirm}
              onDirty={setClientConfigDirty}
              onOpenT3CodeSettings={t3code ? () => changeSection("t3code") : undefined}
              onOpenOrcaSettings={orca ? () => changeSection("orca") : undefined}
              onOpenAccounts={async (id) => {
                if (await close()) onOpenAgentAccounts?.(id);
              }}
              onLaunchAgent={async (id) => {
                if (await close()) onLaunchAgent?.(id);
              }}
              onOpenMagpie={async (forceMode, page) => {
                if (!(await confirmDiscard())) return;
                const opened = await onOpenMagpie?.(forceMode, page);
                if (opened?.mode === "workbench") onClose();
                return opened;
              }}
              onOpenMagpieTUI={async () => {
                if (await close()) return await onOpenMagpieTUI?.();
              }}
              onOpenHerdr={async () => {
                if (await close()) return await onOpenHerdr?.();
              }}
              onSavedClaudeCommand={onSaved}
            />
          )}
          {section === "orca" && orca && <OrcaSettingsCard
            store={orca} agentsStore={agents} status={status}
            onConfirm={onConfirm} onOpenOrca={onOpenOrca} onShowPairModal={onShowOrcaPair} onDirty={setClientConfigDirty}
            onOpenAgentSettings={() => changeSection("agents")}
          />}
          {section === "external-session-restore" && <Suspense fallback={<p className="field-help">正在加载原应用会话…</p>}>
            <ExternalSessionRestore workspace={current.workspace} />
          </Suspense>}
          {section === "t3code" && t3code && <T3CodeSettingsCard
            store={t3code} agentsStore={agents} status={status}
            onConfirm={onConfirm} onDirty={setClientConfigDirty}
            onOpenAgentSettings={() => changeSection("agents")}
            onOpenT3Code={async (forceMode, page) => {
              if (!(await confirmDiscard())) return;
              const opened = await onOpenT3Code?.(forceMode, page);
              if (opened?.mode === "workbench") onClose();
              return opened;
            }}
          />}
          {section === "about" && <AboutSettings />}
          {section === "local-terminal" && (vmContext.desktop_gateway || localEntryAvailable) && <Suspense fallback={<p className="field-help">正在加载…</p>}>
            <LocalTerminalPage opener={Boolean(vmContext.desktop_gateway)} entry={localEntryAvailable} onDirty={setLocalTerminalDirty} onConfirm={onConfirm} environmentReady={status.ready} />
          </Suspense>}
          {section === "other-clients" && showOtherClients && <Suspense fallback={<p className="field-help">正在加载…</p>}>
            <OtherClientsSection status={status} />
          </Suspense>}
          {section === "archived-sessions" && <>
            <div className="section-title"><h3>已归档会话</h3><p>归档的会话不在侧栏显示，可以随时取消归档；永久删除后无法恢复。</p></div>
            <ArchivedSessions ready={status.ready && !busy} empty={<EmptyState drawing="tray" title="归档里还没有会话"><span>暂无已归档会话。</span>归档后的会话会收在这里。</EmptyState>} />
          </>}
          {section === "vault" && <PasswordVaultSettings onConfirm={onConfirm} onDirty={setAccountDirty} />}
          {section === "account" && <AccountSettings busy={busy} onDirty={setAccountDirty} />}
          {section === "devices" && <Suspense fallback={<p className="field-help">正在加载…</p>}>
            <DevicesPage busy={busy} relay={draft.mobile_relay ?? ""} savedRelay={current.mobile_relay ?? ""} onRelayChange={value => update("mobile_relay", value)} onConfirm={onConfirm} />
          </Suspense>}
          <fieldset className="settings-fields" disabled={busy && !(section === "project" && status.storage_recovery?.required)}>
            {section === "network" && (
              <>
                {vmName && <p className="field-help">以下网络与代理设置只属于虚拟机「{vmName}」：订阅来源、节点、代理链路、代理端口、加密 DNS 和 IP 变化规则都由这台虚拟机单独保存，修改不会影响其他虚拟机。</p>}
                <ProxySettings
                  onDirty={setProxyDirty}
                  status={status}
                  onConfirm={onConfirm}
                  onApplied={async () => {
                    setProbe(null);
                    const applied = await api("/settings");
                    if (JSON.stringify(canonicalExitPolicy(applied.exit_policy)) !==
                        JSON.stringify(canonicalExitPolicy(current.exit_policy))) {
                      setDraft(previous => ({ ...previous, exit_policy: applied.exit_policy }));
                    }
                    await onSaved();
                  }}
                />
                <label>
                  加密 DNS
                  <input
                    value={draft.dns_url}
                    onChange={(e) => update("dns_url", e.target.value)}
                    spellCheck="false"
                  />
                </label>
                <div className="probe-line">
                  <button disabled={busy} onClick={check}>
                    {probing ? (
                      <LoaderCircle size={15} className="spin" />
                    ) : (
                      <Globe2 size={15} />
                    )}
                    验证出口
                  </button>
                  <span>通过当前节点查询 IP 和位置</span>
                </div>
                {currentLoc && (
                  <div className={`location-result ${probe ? "fresh" : ""}`}>
                    <span className="result-icon">
                      <Globe2 size={19} />
                    </span>
                    <div>
                      <strong>
                        {currentLoc.country} · {currentLoc.city}
                      </strong>
                      <code>{currentLoc.ip}</code>
                      <small>
                        {currentLoc.timezone} ·{" "}
                        {new Date(currentLoc.checked_at).toLocaleTimeString(
                          "zh-CN",
                          { hour: "2-digit", minute: "2-digit" },
                        )}{" "}
                        {probe ? "验证通过" : "当前环境 · 最近检测"}
                      </small>
                    </div>
                    {probe && <Check size={18} />}
                  </div>
                )}
                <p className="footnote">
                  代理不可用时，Super Cage 会停止对外联网。修改表单后需要重新验证。
                </p>
                <section className="network-exit-policy" aria-label="IP 变化规则">
                  <ExitPolicyFields
                    value={draft.exit_policy}
                    onChange={(value) => update("exit_policy", value)}
                    observation={probe}
                    onProbe={check}
                    busy={busy}
                    probing={probing}
                  />
                </section>
              </>
            )}
            {section === "region" && (
              <>
                <div className="section-title">
                  <h3>时区与语言</h3>
                  <p>这些设置作用于 Super Cage 内的系统、CLI 和浏览器。</p>
                </div>
                {!draft.auto_timezone && !draft.auto_language && (
                  <p className="field-help">
                    时区和语言将使用下方手动选择的值。所有出口仍须查询国家或地区，确认不属于中国大陆；静态 IP 和不限地区也不能跳过此检查。
                  </p>
                )}
                <label className="toggle-row">
                  <span>
                    <strong>跟随出口 IP 的时区</strong>
                    <small>
                      在启动或应用设置时重新查询，不会静默重启正在运行的任务。
                    </small>
                  </span>
                  <input
                    role="switch"
                    type="checkbox"
                    checked={draft.auto_timezone}
                    onChange={(e) => update("auto_timezone", e.target.checked)}
                  />
                </label>
                <label>
                  {draft.auto_timezone ? "将应用的时区" : "系统时区"}
                  <InlineSelect editable
                    aria-label={draft.auto_timezone ? "将应用的时区" : "系统时区"}
                    value={draft.timezone}
                    disabled={draft.auto_timezone}
                    onValueChange={(next) => update("timezone", next)}
                  >
                    {zones.map((zone) => (
                      <option key={zone} value={zone} />
                    ))}
                  </InlineSelect>
                </label>
                {draft.auto_timezone && (
                  <div className="inline-info">
                    <Clock3 size={16} />
                    <span>
                      {probe
                        ? `出口建议时区：${probe.timezone}，保存时应用。`
                        : "保存时经代理查询所在地；查询失败会保留原配置。"}
                    </span>
                    <button
                      className="text-button"
                      onClick={check}
                      disabled={busy}
                    >
                      现在检测
                    </button>
                  </div>
                )}
                <label className="toggle-row">
                  <span>
                    <strong>跟随出口地区的语言建议</strong>
                    <small>
                      启动或应用设置时更新。多语言地区使用内置默认值；没有建议时保留已选语言。
                    </small>
                  </span>
                  <input
                    role="switch"
                    type="checkbox"
                    checked={Boolean(draft.auto_language)}
                    onChange={(e) => update("auto_language", e.target.checked)}
                  />
                </label>
                {draft.auto_language && (
                  <div className="inline-info">
                    <Globe2 size={16} />
                    <span>
                      {currentLoc?.suggested_locale
                        ? `地区建议：${currentLoc.suggested_locale} / ${currentLoc.suggested_browser_language}`
                        : "检测出口后获取地区建议，也可以关闭自动并手动选择。"}
                    </span>
                    <button
                      className="text-button"
                      onClick={check}
                      disabled={busy}
                    >
                      现在检测
                    </button>
                  </div>
                )}
                <label>
                  系统语言
                  <InlineSelect
                    aria-label="系统语言"
                    value={draft.locale}
                    disabled={draft.auto_language}
                    onValueChange={(next) => update("locale", next)}
                  >
                    {[
                      ["en_US.UTF-8", "English (United States)"],
                      ["zh_CN.UTF-8", "简体中文"],
                      ["zh_TW.UTF-8", "繁體中文"],
                      ["ja_JP.UTF-8", "日本語"],
                      ["de_DE.UTF-8", "Deutsch"],
                      ["fr_FR.UTF-8", "Français"],
                    ].map(([value, label]) => (
                      <option key={value} value={value}>
                        {label}
                      </option>
                    ))}
                    {![
                      "en_US.UTF-8",
                      "zh_CN.UTF-8",
                      "zh_TW.UTF-8",
                      "ja_JP.UTF-8",
                      "de_DE.UTF-8",
                      "fr_FR.UTF-8",
                    ].includes(draft.locale) && (
                      <option value={draft.locale}>{draft.locale}</option>
                    )}
                  </InlineSelect>
                </label>
                <label>
                  网页首选语言
                  <InlineSelect
                    aria-label="网页首选语言"
                    value={draft.browser_language}
                    disabled={draft.auto_language}
                    onValueChange={(next) => update("browser_language", next)}
                  >
                    {[
                      ["en-US", "English (United States)"],
                      ["zh-CN", "简体中文"],
                      ["zh-TW", "繁體中文"],
                      ["ja-JP", "日本語"],
                      ["de-DE", "Deutsch"],
                      ["fr-FR", "Français"],
                    ].map(([value, label]) => (
                      <option key={value} value={value}>
                        {label}
                      </option>
                    ))}
                    {![
                      "en-US",
                      "zh-CN",
                      "zh-TW",
                      "ja-JP",
                      "de-DE",
                      "fr-FR",
                    ].includes(draft.browser_language) && (
                      <option value={draft.browser_language}>
                        {draft.browser_language}
                      </option>
                    )}
                  </InlineSelect>
                </label>
                <p className="footnote">
                  网页仍可按自己的规则选择语言。工作台界面使用中文。
                </p>
              </>
            )}
            {section === "keyboard" && (
              <>
                <div className="section-title">
                  <h3>通用</h3>
                  <p>管理工作台的按键习惯与日常操作。</p>
                </div>
                <label>
                  时间显示格式
                  <InlineSelect inline
                    aria-label="时间显示格式"
                    value={draft.clock_12_hour ? "12" : "24"}
                    onValueChange={(next) => update("clock_12_hour", next === "12")}
                  >
                    <option value="24">24 小时制</option>
                    <option value="12">12 小时制（AM/PM）</option>
                  </InlineSelect>
                </label>
                <p className="field-help">
                  默认使用 24 小时制。保存后更新工作台底部时钟，无需重启环境；12 小时制使用 AM/PM 区分上午和下午。
                </p>
                <label>
                  Claude 终端启动命令
                  <input
                    value={draft.claude_terminal_command ?? "claude"}
                    onChange={(e) => update("claude_terminal_command", e.target.value)}
                    placeholder="claude"
                    maxLength={4096}
                    spellCheck="false"
                    autoComplete="off"
                  />
                </label>
                <p className="field-help">
                  选择“Claude 终端”后，在所选项目中运行此命令，例如 claude --continue。
                  留空使用 claude；保存后仅影响新建的 Claude 终端，退出 Claude 后可继续使用 shell。
                </p>
                <label>
                  Codex 终端启动命令
                  <input
                    value={draft.codex_terminal_command ?? "codex"}
                    onChange={(e) => update("codex_terminal_command", e.target.value)}
                    placeholder="codex"
                    maxLength={4096}
                    spellCheck="false"
                    autoComplete="off"
                  />
                </label>
                <p className="field-help">
                  选择“Codex 终端”后，在所选项目中运行此命令，例如 codex resume --last。
                  留空使用 codex；新终端使用自动分配的 Codex 账号，退出 Codex 后可继续使用 shell。仅 Linux 环境提供 Codex 终端。
                </p>
                {agents && (
                  <div className="inline-info">
                    <Bot size={16} />
                    <span>需要安装 Antigravity CLI、OpenCode、Copilot、Qwen Code，或启用 T3 Code、Magpie、Herdr 与 Orca Server？</span>
                    <button type="button" className="text-button" onClick={() => setSection("agents")}>
                      管理 Agent CLI
                    </button>
                  </div>
                )}
                {typeof current.balanced_display === "boolean" && <label className="toggle-row">
                  <span>
                    <strong>优先流畅</strong>
                    <small>降低浏览器和 Claude Desktop 的清晰度，Linux 环境同时减少 Claude Desktop 的动效。下次启动环境时生效。</small>
                  </span>
                  <input type="checkbox" role="switch" checked={draft.balanced_display}
                    onChange={(event) => update("balanced_display", event.target.checked)} />
                </label>}
                {typeof current.project_file_cache === "boolean" && linuxGuest && <label className="toggle-row">
                  <span>
                    <strong>项目文件缓存</strong>
                    <small>减少读取项目文件时与本机的往返。本机上新建或改动的文件最多 20 秒后在环境中可见，在项目栏点“刷新项目文件”立即可见。下次启动环境时生效。</small>
                  </span>
                  <input type="checkbox" role="switch" checked={draft.project_file_cache}
                    onChange={(event) => update("project_file_cache", event.target.checked)} />
                </label>}
                <label className="toggle-row">
                  <span>
                    <strong>允许未支持格式原样传递</strong>
                    <small>支持的格式始终自动清理。开启后，无法安全清理的照片和音视频可通过上传和文件剪贴板原样传递，可能保留 GPS 定位、时区和地区元数据。保存后对新的传递生效；共享项目目录始终按原文件读写。</small>
                  </span>
                  <input type="checkbox" role="switch" checked={Boolean(draft.transfer_allow_unclean)}
                    onChange={(event) => update("transfer_allow_unclean", event.target.checked)} />
                </label>
                <h4>键盘习惯</h4>
                <div className="choice-list">
                  {[
                    [
                      "mac",
                      "Mac 快捷键",
                      "使用 ⌘ 操作网页和编辑器。Linux、Windows 客机使用对应的 Ctrl 快捷键，macOS 客机保留 Command。",
                    ],
                    [
                      "native",
                      "客机原生快捷键",
                      "按客机系统的习惯使用 Control、Command 和其他组合键。",
                    ],
                  ].map(([value, title, help]) => (
                    <label
                      className={`choice ${(isRemoteClient() ? localKeyboard : draft.keyboard) === value ? "checked" : ""}`}
                      key={value}
                    >
                      <input
                        type="radio"
                        name="keyboard"
                        value={value}
                        checked={(isRemoteClient() ? localKeyboard : draft.keyboard) === value}
                        onChange={() => {
                          if (!isRemoteClient()) { update("keyboard", value); return; }
                          try { saveClientKeyboard(value); setLocalKeyboard(value); setError(""); }
                          catch { setError("未能保存本机键盘习惯，请检查本地存储空间。"); }
                        }}
                      />
                      <span>
                        <strong>{title}</strong>
                        <small>{help}</small>
                      </span>
                    </label>
                  ))}
                </div>
                <p className="field-help">
                  终端使用 {usesControl ? "Ctrl+Shift+C / Ctrl+Shift+V" : "⌘C / ⌘V"} 复制粘贴；Ctrl+C 始终用于中断命令。
                  {isRemoteClient() && "键盘习惯立即生效，仅保存在当前客户端，不修改云端设置。"}
                </p>
                <h4>工作台快捷键</h4>
                <div className="shortcut-list">
                  {[
                    ["打开项目", "⌘O"],
                    ["新建网页", "⌘T"],
                    ["新建终端", "⌘⇧↵"],
                    ["地址栏", "⌘L"],
                    ["关闭当前标签", "⌘W"],
                    ["切换标签", "⌘1–9"],
                    ["设置", "⌘,"],
                  ].map(([label, key]) => (
                    <div key={label}>
                      <span>{label}</span>
                      <kbd>{shortcut(key)}</kbd>
                    </div>
                  ))}
                </div>
              </>
            )}
            {section === "project" && (
              <>
                <div className="section-title">
                  <h3>环境与恢复</h3>
                  <p>{isCloudWorkbench() ? "项目位于云端，Super Cage 中的改动会直接保存到云端文件。" : "本机与 Super Cage 中的改动会双向同步。"}</p>
                </div>
                {status.local_vm_storage && !isCloudWorkbench() && <EnvironmentStorage status={status} onConfirm={onConfirm} />}
                <div className="setting-summary-row">
                  <span>当前项目</span>
                  <strong title={current.workspace}>
                    {current.workspace || "尚未选择项目"}
                  </strong>
                </div>
                <p className="field-help">
                  {isCloudWorkbench() ? "点击侧栏“项目”标题旁的加号，可浏览并选择云端文件夹。" : "点击侧栏“项目”标题旁的加号，可选择其他本地文件夹。"}
                </p>
                <div className="project-explanation">
                  <FolderOpen size={22} />
                  <div>
                    <strong>所有项目共用一个 Super Cage 环境</strong>
                    <p>
                      明确打开的项目文件夹会共享到同一个环境。主机的 Claude
                      登录、SSH 密钥和个人配置不会自动导入。浏览器下载统一保存到
                      独立的下载暂存目录，可从下载面板查看或另存为。
                    </p>
                  </div>
                </div>
                <p className="footnote">
                  切换项目只改变新终端和文件编辑器的起始位置；已有终端、网页和登录态会保留。
                </p>
                {!status.storage_recovery?.required && <EnvironmentVersions status={status} onConfirm={onConfirm} />}
                {!status.storage_recovery?.required && <EnvironmentCache status={status} onConfirm={onConfirm} />}
                {status.guest_system === "macos" && <section aria-label="客机系统权限">
                  <h4>客机系统权限</h4>
                  <p className="field-help">在受限的客机系统设置窗口中完成授权，Super Cage 会自动检查并重新连接项目。</p>
                  <div className="project-recovery-actions">
                    <MacOSLogin maintenance="projects" label="文件共享权限" disabled={!status.ready || busy} />
                    <MacOSLogin maintenance="screen" label="屏幕录制权限" disabled={!status.ready || busy} />
                    <MacOSLogin maintenance="input" label="辅助功能权限" disabled={!status.ready || busy} />
                  </div>
                </section>}
                {status.guest_system === "macos" && !isRemoteClient() && <MacOSScreenSharingSettings disabled={!status.ready || busy} onError={setError} />}
                {!status.storage_recovery?.required && <ResourceSettings status={status} onConfirm={onConfirm} onDirtyChange={setResourceDirty} />}
 <DiagnosticSettings />
                {status.can_restore && (
                  <button
                    className="text-button"
                    disabled={busy}
                    onClick={async () => {
                      if (
                        await onConfirm({
                          title: "恢复上一份配置？",
                          body: "会停止当前环境并恢复上次应用前的设置。已经结束的终端进程无法恢复。",
                          confirm: "恢复并重启",
                        })
                      ) {
                        try {
                          const result = await api("/restore", {});
                          setJobId(result.id);
                        } catch (e) {
                          setError(e.message);
                        }
                      }
                    }}
                  >
                    <RotateCcw size={14} />
                    恢复上一份配置
                  </button>
                )}
              </>
            )}
          </fieldset>
          {error && (
            <div role="alert" className="error-message">
              <SafetyMessage message={error} />
              {probeFailed && (draft.auto_timezone || draft.auto_language) && (
                <button
                  className="text-button"
                  disabled={busy}
                  onClick={() => {
                    setDraft((previous) => ({
                      ...previous,
                      auto_timezone: false,
                      auto_language: false,
                    }));
                    setProbeFailed(false);
                    setError("");
                    setSection("region");
                  }}
                >
                  手动设置时区和语言
                </button>
              )}
            </div>
          )}
        </div>
        {/* The save bar appears once there is something to save; the network
            pages keep it because applying a proxy is a separate step. */}
        {(["network", "region"].includes(section) || changed) && (
          <footer className="settings-footer">
            {" "}
            <>
              <span className="save-note">
                {status.job?.running
                  ? status.job.message
                  : proxyDirty
                    ? "代理修改待应用，请点击「应用代理」"
                    : changed
                    ? environmentChanged && status.vm_running
                      ? "网络和系统设置需要重启"
                      : "有尚未保存的修改"
                    : "没有未保存的修改"}
              </span>
              <button onClick={close}>返回工作台</button>
              <button
                className="primary"
                disabled={!changed || busy}
                onClick={save}
              >
                {busy ? (
                  <LoaderCircle size={15} className="spin" />
                ) : (
                  <Check size={15} />
                )}{" "}
                {environmentChanged && status.vm_running
                  ? "保存并重启"
                  : "保存设置"}
              </button>
            </>
          </footer>
        )}
      </div>
    </section>
  );
}

function MacOSScreenSharingSettings({ disabled, onError }) {
  const [sharingBusy, setSharingBusy] = useState("");
  const [sharingStatus, setSharingStatus] = useState(null);
  async function run(action) {
    setSharingBusy(action);
    onError("");
    try {
      const result = await api("/environment/macos-screen-sharing", { action });
      if (action !== "open") setSharingStatus(result);
    } catch (error) {
      onError(error.message);
    } finally {
      setSharingBusy("");
    }
  }
  return (
    <section aria-label="客机屏幕共享">
      <h4>客机屏幕共享</h4>
      <p className="field-help">日常「打开客机屏幕共享」只在本机建立 SSH 环回转发，不给客机增加外网出口，因此不要求先断网。首次安装会在置备阶段启用服务，并在系统授权引导中检查是否真正可用；macOS 26 还需在「系统设置 → 通用 → 共享」中手动打开一次。之后若要重新启用服务或再次打开该设置页，必须先在工作台暂停外网。</p>
      <ScreenSharingChecks status={sharingStatus} />
      <div className="project-recovery-actions">
        <button
          type="button"
          className="text-button"
          disabled={disabled || Boolean(sharingBusy)}
          onClick={() => run("check")}
        >
          {sharingBusy === "check" ? <LoaderCircle size={14} /> : null}
          检查屏幕共享状态
        </button>
        <button
          type="button"
          className="text-button"
          disabled={disabled || Boolean(sharingBusy)}
          onClick={() => run("open")}
        >
          {sharingBusy === "open" ? <LoaderCircle size={14} /> : null}
          打开客机屏幕共享
        </button>
        <button
          type="button"
          className="text-button"
          disabled={disabled || Boolean(sharingBusy)}
          onClick={() => run("enable")}
        >
          {sharingBusy === "enable" ? <LoaderCircle size={14} /> : null}
          重新启用屏幕共享服务
        </button>
        <MacOSLogin maintenance="sharing" label="打开屏幕共享设置" disabled={disabled || Boolean(sharingBusy)} />
      </div>
    </section>
  );
}
