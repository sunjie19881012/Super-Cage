import assert from "node:assert/strict";
import { createWorkbench } from "./workbench-fixture.mjs";

// An API key account's models on the accounts page, against an isolated
// workbench: no real key, no Cage service, no model vendor. The model list
// is synthetic; requests are recorded to show that a list is fetched only
// when a picker opens and that the picks are what the forms send.
//
//   node scripts/agent-models-smoke.mjs [screenshot-prefix]
const shots = process.argv[2] || "";
const spec = {
  id: "pi", name: "Pi Agent", short_name: "Pi", vendor: "Pi", category: "multi-provider", accent_color: "#a855f7", glyph: "PI",
  built_in: true, binary: "pi", default_launch_command: "pi",
  channels: [{ id: "npm-official", kind: "npm", label: "npm 官方源", recommended: true }],
  isolation: { mode: "env_dir", env_var: "PI_CODING_AGENT_DIR", default_config_paths: ["~/.pi/agent"] },
  auth: { methods: ["oauth", "api_key"], api_key_env_vars: ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"] },
  terminal: { image_paste_shortcut: true, shift_enter_mode: "bracketed_newline" },
};
const claude = { spec: { id: "claude", name: "Claude Code", short_name: "Claude", binary: "claude", built_in: true, category: "first-party", accent_color: "#cd745b", glyph: "CL", auth: { methods: ["oauth"] } }, runtime: { installed: true }, accounts: { total: 0, ready: 0 } };
const accounts = [
  { id: "a1b2c3d4e5f60718293a4b5c", label: "OpenRouter 主力", source: "api_key", auth_mode: "api_key", enabled: true, status: "ready",
    provider: "OpenRouter", base_url: "https://openrouter.ai/api/v1", model: "anthropic/claude-sonnet-4.5", key_hint: "sk-o...a1b2",
    key_fingerprint: "f1", env_var: "OPENROUTER_API_KEY", weight: 10, max_concurrency: 0, health_ewma: 1, total_allocations: 42, checked_at: 1764300000, model_count: 2 },
  { id: "0f1e2d3c4b5a69788796a5b4", label: "公司网关", source: "api_key", auth_mode: "api_key", enabled: true, status: "ready",
    provider: "", base_url: "https://llm.example.com/v1", model: "qwen3-coder-plus", key_hint: "sk-c...9z8y",
    key_fingerprint: "f2", env_var: "OPENAI_API_KEY", weight: 20, max_concurrency: 4, handoff_group: "team", health_ewma: 0.86, total_allocations: 7, checked_at: 1764300000 },
];
const roster = () => ({
  agent: spec, config: { launch_command: "pi" }, launch_command: "pi", accounts,
  scheduling: { mode: "smart", project_affinity_minutes: 120, auto_cooldown: true, project_pins: {} },
  scheduling_api: 1, schedule_preview: { account_id: accounts[0].id, label: accounts[0].label, reason: "权重最高且负载最低" },
  active_counts: { [accounts[0].id]: 1 }, detected: null, detection_status: "signed_out", detection_error: "", login_notice: "",
});
const up = (context_window, max_tokens) => ({ context_window, max_tokens, source: { context_window: context_window ? "upstream" : "", max_tokens: max_tokens ? "upstream" : "" } });
const listed = [
  { id: "anthropic/claude-sonnet-4.5", name: "Claude Sonnet 4.5", ...up(1000000, 64000), reasoning: true, images: true, source: { context_window: "upstream", max_tokens: "upstream", reasoning: "upstream", images: "upstream" } },
  { id: "openai/gpt-5.1", name: "GPT-5.1", ...up(400000, 128000), reasoning: true, images: true },
  { id: "deepseek/deepseek-v3.2", name: "DeepSeek V3.2", context_window: 163840, max_tokens: 65536, reasoning: true, images: false, source: { context_window: "upstream", max_tokens: "catalog", reasoning: "catalog" } },
  { id: "qwen/qwen3-coder-plus", name: "Qwen3 Coder Plus", context_window: 1000000, max_tokens: 65536, reasoning: false, images: false, source: { context_window: "catalog", max_tokens: "catalog" } },
  { id: "my-local-coder-128k", name: "my-local-coder-128k", context_window: 128000, max_tokens: 0, reasoning: false, images: false, source: { context_window: "name" } },
  { id: "moonshotai/kimi-k2", name: "Kimi K2", ...up(262144, 262144), reasoning: false, images: false },
  { id: "google/gemini-2.5-pro", name: "Gemini 2.5 Pro", ...up(1048576, 65536), reasoning: true, images: true },
  { id: "x-ai/grok-4", name: "Grok 4", ...up(256000, 0), reasoning: true, images: true },
  { id: "z-ai/glm-4.6", name: "GLM 4.6", ...up(202752, 131072), reasoning: true, images: false },
];
const modelRequests = [];
const mutations = [];
const { browser, page, errors } = await createWorkbench({
  viewport: { width: 1280, height: 900 }, deviceScaleFactor: 2,
  beforeNavigate: async (page, state) => {
    state.status.vm_running = true; state.status.ready = true;
    const list = (route) => route.fulfill({ json: { agents: [claude, { spec, runtime: { installed: true, version: "1.7.0" }, config: { launch_command: "pi" }, accounts: { total: 2, ready: 2 } }], prerequisites: {}, probed_at: 0 } });
    await page.route("**/api/agent-clis", list);
    await page.route("**/api/agent-clis?*", list);
    await page.route(/\/api\/agent-clis\/pi\/accounts/, async (route) => {
      const body = route.request().postDataJSON?.();
      if (body) {
        mutations.push(body);
        if (body.action === "set_models") {
          const a = accounts.find((x) => x.id === body.id);
          a.model_count = body.models.length;
          a.model = body.model;
        }
      }
      await route.fulfill({ json: roster() });
    });
    await page.route(/\/api\/agent-clis\/pi\/models/, async (route) => {
      const body = route.request().postDataJSON();
      modelRequests.push(body);
      const saved = body.account_id === accounts[0].id;
      // a refresh where the vendor dropped a model the user just picked
      // and another format whose list holds Claude alone
      const rows = saved && body.protocol === "anthropic" ? listed.filter((m) => m.id.startsWith("anthropic/"))
        : saved && body.refresh ? listed.filter((m) => m.id !== "google/gemini-2.5-pro") : listed;
      await new Promise((resolve) => setTimeout(resolve, 120));
      await route.fulfill({ json: {
        models: saved ? [...rows, { id: "retired-model", name: "retired-model", context_window: 32768, max_tokens: 8192, reasoning: false, images: false, unlisted: true }] : rows,
        // a base typed without its version answered under /v1
        ...(body.base_url === "https://gw.example" ? { base_url: "https://gw.example/v1", list_url: "https://gw.example/v1/models" } : {}),
        selected: saved ? ["anthropic/claude-sonnet-4.5", "retired-model"] : [],
        default_model: saved ? "anthropic/claude-sonnet-4.5" : "",
        protocol: "openai", list_url: "https://openrouter.ai/api/v1/models", fetched_at: 1764300000,
        cached: saved && !body.refresh, fetch_ms: 412, bytes: 186402,
      } });
    });
  },
});
page.setDefaultTimeout(10000);
const shot = async (name) => { if (shots) await page.screenshot({ path: `${shots}-${name}.png`, fullPage: true }); };
try {
  await page.getByRole("button", { name: /账号管理/ }).first().click();
  await page.getByRole("tab", { name: /Pi/ }).click();
  const panel = page.locator(".agent-accounts-page");
  await panel.waitFor();
  await page.waitForTimeout(300);
  assert.equal(modelRequests.length, 0, "the page asks for no model list on its own");
  await shot("overview");

  // A new key: its models are fetched on 获取模型 and sent with the key.
  await page.getByRole("button", { name: "添加 API Key" }).click();
  const form = page.getByRole("form", { name: "添加 API Key" });
  await form.getByLabel("名称").fill("新网关");
  await form.getByLabel("API Key").fill("sk-synthetic-not-a-key");
  await form.getByLabel("Base URL").fill("https://openrouter.ai/api/v1");
  assert.equal(modelRequests.length, 0);
  await form.getByRole("button", { name: "获取模型" }).click();
  await form.getByText("已选 0 / 9").waitFor();
  assert.deepEqual(modelRequests[0], { api_key: "sk-synthetic-not-a-key", base_url: "https://openrouter.ai/api/v1", env_var: "ANTHROPIC_API_KEY", protocol: "", refresh: false });
  await form.getByRole("checkbox", { name: /GPT-5\.1/ }).check();
  await form.getByRole("checkbox", { name: /DeepSeek V3\.2/ }).check();
  await form.getByRole("button", { name: "设为默认" }).click();
  await shot("add-form");
  await form.getByRole("button", { name: "保存" }).click();
  await page.waitForTimeout(200);
  const added = mutations.find((m) => m.action === "add_api_key");
  assert.equal(added.model, "deepseek/deepseek-v3.2");
  assert.deepEqual(added.models.map((m) => [m.id, m.context_window, m.max_tokens]), [["openai/gpt-5.1", 400000, 128000], ["deepseek/deepseek-v3.2", 163840, 65536]]);
  assert.equal(added.protocol, "");
  assert.equal(added.base_url, "https://openrouter.ai/api/v1");

  // A base without a version: saved as the list answered it, said in one line.
  await page.getByRole("button", { name: "添加 API Key" }).click();
  const bare = page.getByRole("form", { name: "添加 API Key" });
  await bare.getByLabel("API Key").fill("sk-synthetic-not-a-key");
  await bare.getByLabel("Base URL").fill("https://gw.example");
  await bare.getByRole("button", { name: "获取模型" }).click();
  await bare.getByText("Base URL 将保存为 https://gw.example/v1").waitFor();
  await bare.getByRole("checkbox", { name: /GLM 4\.6/ }).check();
  await shot("bare-base");
  await bare.getByRole("button", { name: "保存" }).click();
  await page.waitForTimeout(200);
  const bareAdded = mutations.filter((m) => m.action === "add_api_key").at(-1);
  assert.equal(bareAdded.base_url, "https://gw.example/v1");
  assert.deepEqual(bareAdded.models.map((m) => m.id), ["z-ai/glm-4.6"]);

  // Another address after the list: the list closes, the typed one is saved.
  await page.getByRole("button", { name: "添加 API Key" }).click();
  const moved = page.getByRole("form", { name: "添加 API Key" });
  await moved.getByLabel("API Key").fill("sk-synthetic-not-a-key");
  await moved.getByLabel("Base URL").fill("https://gw.example");
  await moved.getByRole("button", { name: "获取模型" }).click();
  await moved.getByText("Base URL 将保存为 https://gw.example/v1").waitFor();
  await moved.getByLabel("Base URL").fill("https://other.example/v1");
  await moved.getByRole("button", { name: "获取模型" }).waitFor();
  assert.equal(await moved.getByText(/Base URL 将保存为/).count(), 0);
  await moved.getByRole("button", { name: "保存" }).click();
  await page.waitForTimeout(200);
  const movedAdded = mutations.filter((m) => m.action === "add_api_key").at(-1);
  assert.equal(movedAdded.base_url, "https://other.example/v1");
  assert.equal(movedAdded.models, undefined);

  // A saved account: its list comes from the cache, an unlisted pick stays.
  const card = page.getByRole("article", { name: "OpenRouter 主力" });
  await card.getByRole("button", { name: "2 个模型" }).click();
  await card.getByText("已选 2 / 10").waitFor();
  assert.deepEqual(modelRequests.at(-1), { account_id: accounts[0].id, protocol: "", refresh: false });
  await card.getByRole("checkbox", { name: /Gemini 2\.5 Pro/ }).check();
  // 刷新 drops it from the list: it stays in view, checked and counted
  await card.getByRole("button", { name: "重新获取模型列表" }).click();
  await card.getByText("已选 3 / 10").waitFor();
  const gone = card.locator("li").filter({ hasText: "Gemini 2.5 Pro" });
  await gone.getByText("不在列表").waitFor();
  assert.equal(await gone.getByRole("checkbox").isChecked(), true);
  assert.equal(await card.locator("li[data-picked=true]").count(), 3, "the count matches the checked rows");
  // another format whose list holds Claude alone: the other picks stay too
  const format = async (name) => {
    await card.getByRole("combobox", { name: "接口类型" }).click();
    await page.getByRole("listbox", { name: "接口类型选项" }).getByRole("option", { name, exact: true }).click();
  };
  await format("Anthropic");
  await card.getByText("已选 3 / 3").waitFor();
  assert.equal(await card.locator("li[data-picked=true]").count(), 3);
  assert.equal(await card.locator("li").filter({ hasText: "不在列表" }).count(), 2);
  await shot("models-anthropic");
  await format("自动（OpenAI 兼容）");
  await card.getByText("已选 3 / 10").waitFor();
  assert.equal(await card.locator("li[data-picked=true]").count(), 3);
  await shot("models");
  await card.getByRole("button", { name: "保存" }).click();
  await page.waitForTimeout(200);
  const set = mutations.find((m) => m.action === "set_models");
  assert.deepEqual(set.models.map((m) => m.id), ["anthropic/claude-sonnet-4.5", "retired-model", "google/gemini-2.5-pro"]);
  assert.equal(set.models[2].context_window, 1048576, "a pick the refresh dropped keeps its facts");
  assert.equal(set.base_url, undefined);
  assert.equal(set.model, "anthropic/claude-sonnet-4.5");

  // Settings keep the default model as it is.
  const second = page.getByRole("article", { name: "公司网关" });
  await second.getByRole("button", { name: "账号设置" }).click();
  await shot("edit");
  await second.getByRole("button", { name: "保存" }).click();
  await page.waitForTimeout(200);
  const update = mutations.filter((m) => m.action === "update").at(-1);
  assert.equal(update.model, "qwen3-coder-plus");
  assert.equal(update.base_url, "https://llm.example.com/v1");

  await page.emulateMedia({ colorScheme: "dark" });
  await card.getByRole("button", { name: "3 个模型" }).click();
  await card.getByText(/已选 \d+ \/ 10/).waitFor();
  await shot("dark");
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({ ok: true, model_requests: modelRequests.length, mutations: mutations.map((m) => m.action) }));
} finally {
  await browser.close();
}
