import assert from "node:assert/strict";
import { createWorkbench } from "./workbench-fixture.mjs";

// 安装来源 and Pi's Google sign-in button against an isolated workbench: no
// guest, no npm, no Google. A synthetic .tgz goes through the window's file
// input; the routes record what the page sends and flip the synthetic guest
// to pinned, then back to the official channel.
//
//   node scripts/agent-local-package-smoke.mjs [screenshot-prefix]
const shots = process.argv[2] || "";
const sha = "3f2a1b9c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708";
const spec = {
  id: "pi", name: "Pi Agent", short_name: "Pi", vendor: "Pi", category: "multi-provider", accent_color: "#a855f7", glyph: "PI",
  description: "轻量级多供应商终端编码 Agent，支持多模型 OAuth 与 API Key 独立目录隔离调度。",
  built_in: true, binary: "pi", default_launch_command: "pi",
  channels: [{ id: "npm-official", kind: "npm", label: "npm 官方源（@earendil-works/pi-coding-agent）", package: "@earendil-works/pi-coding-agent", recommended: true },
    { id: "official-script", kind: "script", label: "官方安装脚本（pi.dev）" }],
  isolation: { mode: "env_dir", env_var: "PI_CODING_AGENT_DIR", default_config_paths: ["~/.pi/agent"] },
  auth: { methods: ["oauth", "api_key"], api_key_env_vars: ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"],
    provider_logins: [{ id: "google-ai-plan", label: "Google 官方登录", account_label: "Google 账号", plan: "Google AI Ultra", args: ["auth", "login", "google-ai-plan"], probe: [] }] },
  terminal: { image_paste_shortcut: true, shift_enter_mode: "bracketed_newline" },
};
const claude = { spec: { id: "claude", name: "Claude Code", short_name: "Claude", binary: "claude", built_in: true, category: "first-party", accent_color: "#cd745b", glyph: "CL", auth: { methods: ["oauth"] } }, runtime: { installed: true }, accounts: { total: 0, ready: 0 } };
const guest = { pinned: false, gone: false };
const sent = { packages: [], installs: [] };
const runtime = () => ({ ...(guest.gone ? { installed: false } : { installed: true, version: "1.7.0", binary_path: "/home/cage/.local/bin/pi" }),
  ...(guest.pinned ? { pinned_sha256: sha, pinned_version: "1.7.0", ...(guest.gone ? {} : { logins: "google-ai-plan" }) } : {}) });
const google = { id: "c0ffee00c0ffee00c0ffee00", label: "Google 账号", source: "managed", auth_mode: "oauth", enabled: true, status: "signed_out",
  provider: "google-ai-plan", provider_login: "google-ai-plan", plan: "Google AI Ultra", weight: 10, health_ewma: 1, checked_at: 1764300000 };
const apiKey = { id: "a1b2c3d4e5f60718293a4b5c", label: "OpenRouter 主力", source: "api_key", auth_mode: "api_key", enabled: true, status: "ready",
  provider: "OpenRouter", base_url: "https://openrouter.ai/api/v1", model: "anthropic/claude-sonnet-4.5", key_hint: "sk-o...a1b2",
  key_fingerprint: "f1", env_var: "OPENROUTER_API_KEY", weight: 10, max_concurrency: 0, health_ewma: 1, total_allocations: 42, checked_at: 1764300000, model_count: 2 };
const roster = () => {
  const accounts = guest.pinned ? [apiKey, google] : [apiKey];
  return {
    agent: spec, logins: guest.pinned ? [{ id: "google-ai-plan", label: "Google 官方登录" }] : [],
    config: { launch_command: "pi" }, launch_command: "pi", accounts,
    scheduling: { mode: "smart", project_affinity_minutes: 120, auto_cooldown: true, project_pins: {} },
    scheduling_api: 1, schedule_preview: { account_id: apiKey.id, label: apiKey.label, reason: "权重最高且负载最低" },
    active_counts: {}, detected: null, detection_status: "signed_out", detection_error: "", login_notice: "",
  };
};
const job = (message) => ({ id: "job-" + (sent.packages.length + sent.installs.length), kind: "agent-install", running: false, message });
const { browser, page, state, errors } = await createWorkbench({
  viewport: { width: 1280, height: 900 }, deviceScaleFactor: 2,
  beforeNavigate: async (page, state) => {
    state.status.vm_running = true;
    state.status.ready = true;
    const list = (route) => route.fulfill({ json: { vm_running: true, ready: true, agents: [claude, { spec, runtime: runtime(), config: { launch_command: "pi", preferred_channel: "npm-official" }, accounts: { total: 1, ready: 1 } }], prerequisites: { node: { available: true, version: "22.19.0" }, npm: { available: true, version: "10.9.3" } }, probed_at: 0 } });
    await page.route("**/api/agent-clis", list);
    await page.route("**/api/agent-clis?*", list);
    await page.route(/\/api\/agent-clis\/pi\/package\?/, (route) => {
      const request = route.request();
      sent.packages.push({ name: new URL(request.url()).searchParams.get("name"), type: request.headers()["content-type"], bytes: request.postDataBuffer()?.length || 0 });
      guest.pinned = true;
      return route.fulfill({ json: job("正在从本地包安装 Pi Agent 1.7.0（3f2a1b9c）…") });
    });
    await page.route("**/api/agent-clis/install", (route) => {
      const body = route.request().postDataJSON();
      sent.installs.push(body);
      if (body.restore) guest.pinned = false;
      return route.fulfill({ json: job("正在恢复 Pi Agent 的官方源…") });
    });
    await page.route(/\/api\/agent-clis\/pi\/accounts/, (route) => route.fulfill({ json: roster() }));
  },
});
page.setDefaultTimeout(10000);
// The fixture's mock audio stream raises a format toast; keep it out of the shots.
await page.addStyleTag({ content: ".toast { display: none !important; }" });
const settingsPage = async () => {
  await page.getByRole("button", { name: "设置", exact: true }).click();
  await page.getByRole("navigation", { name: "设置分组" }).getByRole("button", { name: "Agent CLI", exact: true }).click();
};
const piCard = () => page.locator(".agent-installed-list article").filter({ hasText: "Pi Agent" });
try {
  await settingsPage();
  await piCard().getByRole("button", { name: "终端优化与启动设置" }).click();
  const source = piCard().locator(".agent-source");
  await source.getByText("官方源", { exact: true }).waitFor();
  assert.equal(await source.getByRole("button", { name: "恢复官方源" }).count(), 0);
  assert.equal(await piCard().getByRole("button", { name: "更新到新版" }).count(), 1);
  if (shots) await piCard().screenshot({ path: shots + "-settings-card.png" });

  // A wrong file is refused before anything is sent.
  const input = source.locator('input[type="file"]');
  await input.setInputFiles({ name: "pi.zip", mimeType: "application/zip", buffer: Buffer.from("zip") });
  await source.getByRole("alert").getByText(/\.tgz/).waitFor();
  assert.equal(sent.packages.length, 0);
  const pack = Buffer.alloc(8 << 10, 7);
  await input.setInputFiles({ name: "pi-gray-pr12614.tgz", mimeType: "application/gzip", buffer: pack });
  await page.waitForFunction(() => !document.querySelector(".agent-source-progress"));
  assert.deepEqual(sent.packages, [{ name: "pi-gray-pr12614.tgz", type: "application/octet-stream", bytes: pack.length }]);

  // The install job ended: the probe now reports the pin.
  await page.getByRole("button", { name: "重新检测" }).click();
  await piCard().getByText("本地包 · 3f2a1b9c").first().waitFor();
  assert.equal(await piCard().getByRole("button", { name: "更新到新版" }).count(), 0, "no npm update over a pin");
  assert.equal(await piCard().getByRole("combobox", { name: "默认安装渠道" }).count(), 0);
  const catalog = page.locator(".agent-catalog-grid article").filter({ hasText: "Pi Agent" });
  await catalog.getByRole("button", { name: "重装本地包" }).waitFor();
  assert.equal(await catalog.getByRole("combobox").count(), 0);
  if (shots) await piCard().screenshot({ path: shots + "-settings-pinned-card.png" });
  await catalog.getByRole("button", { name: "重装本地包" }).click();
  await page.waitForFunction(() => true);
  assert.deepEqual(sent.installs.at(-1), { agent_id: "pi", channel: "local-package" });

  // Pi's accounts: the Google sign-in the installed build reported.
  await page.getByRole("button", { name: "返回工作台" }).click();
  await page.getByRole("button", { name: /账号管理/ }).first().click();
  await page.getByRole("tab", { name: /Pi/ }).click();
  const accounts = page.locator(".agent-accounts-page");
  await accounts.getByRole("button", { name: "Google 官方登录" }).waitFor();
  if (shots) await page.screenshot({ path: shots + "-accounts.png", fullPage: true });
  const logins = () => state.requests.filter((r) => r.path === "/terminals" && r.method === "POST").map((r) => r.body);
  const loginSent = async (count) => {
    await page.waitForFunction(() => true);
    for (let i = 0; i < 50 && logins().length < count; i++) await page.waitForTimeout(50);
    return logins().at(-1);
  };
  // 重新登录 of the Google account starts the same sign-in again.
  await accounts.getByRole("article", { name: "Google 账号" }).getByRole("button", { name: "重新登录" }).click();
  const relogin = await loginSent(1);
  assert.equal(relogin?.kind, "agent-login");
  assert.equal(relogin?.agent_id, "pi");
  assert.equal(relogin?.account_id, google.id);
  assert.equal(relogin?.login_mode, "google-ai-plan");
  await page.getByRole("button", { name: /账号管理/ }).first().click();
  await page.getByRole("tab", { name: /Pi/ }).click();
  await accounts.getByRole("button", { name: "Google 官方登录" }).click();
  const login = await loginSent(2);
  assert.equal(login?.kind, "agent-login");
  assert.equal(login?.agent_id, "pi");
  assert.equal(login?.account_id, undefined);
  assert.equal(login?.login_mode, "google-ai-plan");
  console.log("login requests:", JSON.stringify(logins().map(({ kind, agent_id, account_id, login_mode }) => ({ kind, agent_id, account_id, login_mode }))));

  // 恢复官方源: asks first, then installs from npm with restore.
  await settingsPage();
  await piCard().getByRole("button", { name: "终端优化与启动设置" }).click();
  await piCard().getByRole("button", { name: "恢复官方源" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "恢复官方源" }).click();
  await page.waitForTimeout(200);
  assert.deepEqual(sent.installs.at(-1), { agent_id: "pi", channel: "npm-official", restore: true });
  await page.getByRole("button", { name: "重新检测" }).click();
  await piCard().locator(".agent-source").getByText("官方源", { exact: true }).waitFor();
  assert.equal(await piCard().getByRole("button", { name: "更新到新版" }).count(), 1);

  // Pinned, the program gone (npm rm -g by hand): the card offers what the
  // guest takes, the pinned file again or 恢复官方源, not a fresh install.
  guest.pinned = true;
  guest.gone = true;
  await page.getByRole("button", { name: "重新检测" }).click();
  const orphan = page.locator(".agent-catalog-grid article").filter({ hasText: "Pi Agent" });
  await orphan.getByRole("button", { name: "收起终端设置" }).click();
  await orphan.getByRole("button", { name: "重装本地包" }).waitFor();
  await orphan.getByRole("button", { name: "恢复官方源" }).waitFor();
  assert.equal(await orphan.getByRole("button", { name: "一键官方安装" }).count(), 0);
  assert.equal(await orphan.getByRole("combobox").count(), 0);
  if (shots) await orphan.screenshot({ path: shots + "-pinned-without-program.png" });
  await orphan.getByRole("button", { name: "恢复官方源" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "恢复官方源" }).click();
  await page.waitForTimeout(200);
  assert.deepEqual(sent.installs.at(-1), { agent_id: "pi", channel: "npm-official", restore: true });
  assert.deepEqual(errors, []);
  console.log("agent local package smoke passed", JSON.stringify(sent));
} finally {
  await browser.close();
}
