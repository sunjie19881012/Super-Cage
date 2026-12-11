import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { createWorkbench } from "./workbench-fixture.mjs";

const output = process.env.CAGE_TEST_CAPTURE || "recent-session-strip-smoke";
const work = "/home/cage/myWork";
const another = "/home/cage/GameDevelopment";
const title = "Cage 原会话回推验收";
const titles = ["部署日本 VPS 网络网关", "Claude Code", title, "优雅停机问题分析",
  "E8 讨论室实测", "格科 MES 工单状态排查", "ccstatusline 状态栏", "100 归档中心巡检",
  "周报整理", "AgyDex 参考调研", "之前的讨论记录"];
const sessions = titles.map((name, index) => ({ id: "chat-" + index, title: name,
  workspace: work, updated_at: Math.floor(Date.now()/1000) - 60 * index, active: index === 2 }));
sessions.push({ id: "game", title: "游戏关卡", workspace: another, updated_at: sessions[0].updated_at - 2 });
const replies = new Map(sessions.map(({ id }) => [id, [{ id: id + "-reply", status: "completed", text: "第一条回复" }]]));
const viewReads = new Set();
const { browser, page, state, errors } = await createWorkbench({
  viewport: { width: 1380, height: 810 },
  clientContext: { mode: "remote", desktop_gateway: true, host_id: "fixture", client_platform: "windows",
    connection_id: "recent-fixture", name: "本机 WSL Cage", connection: { state: "connected" } },
  cliRequest(route, path) {
    if (path === "/cli/sessions") return route.fulfill({ json: { sessions } });
    const id = path.split("/").at(-1);
    viewReads.add(id);
    return route.fulfill({ json: { id, turns: replies.get(id) || [] } });
  },
  beforeNavigate(_page, state) {
    state.settings.workspace = work;
    Object.assign(state.status, { projects: [work, another], ready: true, vm_running: true, keyboard: "native" });
    state.terminals = sessions.slice(0, 10).map(session => ({ id: "term-" + session.id, kind: "claude", workspace: work,
      title: session.title, cli_session_id: session.id }));
  },
});

const strip = page.getByRole("region", { name: "最近会话" });
const collapse = () => page.getByRole("button", { name: "收起侧栏" }).click();
const tab = label => strip.getByRole("button", { name: new RegExp("^" + label) });
const active = async label => {
  await tab(label).and(strip.locator('[aria-current="true"]')).waitFor();
};
try {
  await mkdir(output, { recursive: true });
  const star = name => page.getByRole("button", { name: "将 " + name + " 设为默认工作空间" });
  await star("GameDevelopment").click();
  await page.getByRole("button", { name: "GameDevelopment · 默认工作空间" }).waitFor();
  await page.getByRole("complementary", { name: "项目与终端" }).getByRole("button", { name: "myWork", exact: true }).click({ button: "right" });
  await page.getByRole("menuitem", { name: "设为默认工作空间" }).click();
  await page.getByRole("button", { name: "myWork · 默认工作空间" }).waitFor();
  assert.equal(await page.locator(".project-default-star[aria-pressed=true]").count(), 1);
  await collapse();
  await strip.waitFor();
  assert.equal(await page.locator(".client-toolbar .recent-session-strip").count(), 1);
  assert.equal(await page.locator(".client-toolbar > strong").isVisible(), false);
  assert.equal(await page.locator(".client-toolbar-hint").isVisible(), false);
  assert.ok(await page.getByRole("button", { name: "SSH 主机", exact: true }).isVisible());
  assert.deepEqual(await strip.locator(".recent-session-row").evaluateAll(rows => rows.map(row => row.querySelectorAll("button").length)), [5, 5]);
  assert.ok(await tab("部署日本 VPS 网络网关").isVisible());
  await page.reload();
  await strip.getByText("默认工作空间", { exact: true }).waitFor();
  assert.ok(await strip.getByText("★ myWork", { exact: true }).isVisible());

  await page.keyboard.press("Control+1");
  await active(titles[0]);
  await page.keyboard.press("Control+0");
  await active(titles[9]);
  await tab(title).click();
  await active(title);

  const replyID = "chat-1";
  await page.waitForFunction(() => !!Object.keys(localStorage).find(key => key.includes("cage-recent-session-read") &&
    JSON.parse(localStorage.getItem(key))["chat-1"]));
  const hovered = tab(title);
  await page.mouse.move(700, 170);
  await hovered.evaluate(node => Promise.all(node.getAnimations().map(a => a.finished.catch(() => {}))));
  const base = await hovered.boundingBox();
  await hovered.hover();
  await hovered.evaluate(node => Promise.all(node.getAnimations({ subtree: true }).map(a => a.finished.catch(() => {}))));
  const enlarged = await hovered.boundingBox();
  assert.ok(enlarged.width > base.width * 1.4 && enlarged.height > base.height * 1.09, JSON.stringify({base, enlarged}));
  assert.equal(await hovered.locator(".recent-session-title").evaluate(n => n.scrollWidth <= n.clientWidth), true);
  assert.equal(await hovered.locator(".recent-session-detail").evaluate(n => getComputedStyle(n).opacity), "0.75");
  assert.equal(await hovered.evaluate(n => getComputedStyle(n).animationName), "none");
  assert.ok(await hovered.evaluate(n => getComputedStyle(n).transitionTimingFunction
    .split(", ").every(timing => timing === "ease")));
  const order = () => strip.locator(".recent-session-title").allTextContents();
  const before = await order();
  replies.get(replyID).push({ id: "next-reply", text: "新的回复", status: "completed" });
  sessions[1].updated_at = sessions[0].updated_at + 5;
  await page.evaluate(() => window.dispatchEvent(new Event("cage-cli-sessions-changed")));
  await tab("Claude Code").getByText("1", { exact: true }).waitFor();
  assert.deepEqual(await order(), before);
  await page.locator(".client-toolbar").screenshot({ path: join(output, "recent-session-hover.png") });
  await page.mouse.move(700, 180);
  assert.equal((await order())[0], "Claude Code");
  await tab("Claude Code").click();
  await active("Claude Code");
  await tab("Claude Code").getByText("1", { exact: true }).waitFor({ state: "hidden" });

  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.mouse.move(700, 180);
  await hovered.hover();
  assert.equal(await hovered.evaluate(n => getComputedStyle(n).animationName), "none");
  assert.ok((await hovered.boundingBox()).height > base.height * 1.09);

  await strip.getByRole("button", { name: "全部会话" }).click();
  const all = page.getByRole("dialog", { name: "myWork · 全部会话" });
  await all.getByRole("button", { name: titles.at(-1) }).waitFor();
  assert.equal(await all.locator(".recent-session").count(), 11);
  await page.keyboard.press("Escape");
  await strip.getByRole("button", { name: "新建会话" }).click();
  await page.getByRole("menuitem", { name: "Claude 终端", exact: true }).click();
  assert.ok(state.requests.some(request => request.path === "/terminals" && request.body?.workspace === work));
  await page.setViewportSize({ width: 840, height: 780 });
  assert.equal(await strip.locator(".recent-session-row").count(), 2);
  assert.ok((await strip.getByRole("button", { name: "全部会话" }).boundingBox()).x < 840);
  assert.ok(viewReads.has(replyID));
  assert.deepEqual(errors, []);
  console.log("Passed: workspace, reload, toolbar, shortcuts, hover, reduced motion, unread, all sessions, and new session.");
} finally {
  await browser.close();
}
