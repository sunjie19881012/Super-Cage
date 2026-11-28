// The guest browser agent's /login-open, for the Pi Google sign-in end to end
// test: the real LoginBrowser (../../browser-login.mjs) drives a real Chromium
// over CDP. accounts.google.com resolves to the local mock (mock-google.py) and
// every other host to nothing, so no request leaves the machine.
//
//   node login-browser.mjs CHROME MOCK_HTTPS_PORT TOKEN
//
// Prints {"port": N}. POST /login-open takes guest-open.sh's request (Bearer
// TOKEN, {url, login, allowed_hosts}); GET /visited lists the origin and path
// of each request the login pages made (no query: it carries code and state).
import { spawn } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import http from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { LoginBrowser } from "../../browser-login.mjs";

const [chrome, mockPort, token] = process.argv.slice(2);
const profile = mkdtempSync(join(tmpdir(), "cage-login-browser-"));
const chromium = spawn(chrome, [
  "--headless", "--remote-debugging-port=0", "--user-data-dir=" + profile, "--no-first-run", "--no-default-browser-check",
  "--host-resolver-rules=MAP accounts.google.com 127.0.0.1:" + mockPort + ", MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
  "--ignore-certificate-errors",
  // The mock answers on loopback; Chromium treats it as the public address
  // accounts.google.com has, so the redirect to pi's loopback callback goes
  // from a public page to a local one, as in the guest.
  "--ip-address-space-overrides=127.0.0.1:" + mockPort + "=public",
  "about:blank",
], { stdio: "ignore" });
const stop = () => { chromium.kill(); try { rmSync(profile, { recursive: true, force: true }); } catch {} process.exit(0); };
process.on("SIGTERM", stop);
process.on("SIGINT", stop);

let endpoint = "";
for (let i = 0; i < 300 && !endpoint; i++) {
  const file = join(profile, "DevToolsActivePort");
  if (existsSync(file)) {
    const [port, path] = readFileSync(file, "utf8").trim().split("\n");
    if (port && path) endpoint = "ws://127.0.0.1:" + port + path;
  }
  if (!endpoint) await sleep(50);
}
if (!endpoint) { console.error("Chromium did not start"); stop(); }
const ws = new WebSocket(endpoint);
await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
let next = 0;
const pending = new Map(), visited = [];
ws.onmessage = event => {
  const msg = JSON.parse(event.data);
  if (msg.id && pending.has(msg.id)) {
    const { resolve, reject } = pending.get(msg.id);
    pending.delete(msg.id);
    msg.error ? reject(new Error(msg.error.message)) : resolve(msg.result);
    return;
  }
  if (msg.method === "Network.requestWillBeSent") {
    const url = new URL(msg.params.request.url);
    visited.push({ url: url.origin + url.pathname, redirectedFrom: msg.params.redirectResponse?.status ?? 0 });
  }
  if (msg.method === "Network.responseReceived") {
    const url = new URL(msg.params.response.url);
    visited.push({ url: url.origin + url.pathname, status: msg.params.response.status });
  }
};
const cdp = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
  const id = ++next;
  pending.set(id, { resolve, reject });
  ws.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
});
const browser = new LoginBrowser(cdp);
// As browser-agent.mjs: attach to the prepared page, then LoginBrowser navigates.
const activate = async tab => {
  const { sessionId } = await cdp("Target.attachToTarget", { targetId: tab.targetId, flatten: true });
  await cdp("Network.enable", {}, sessionId);
  await cdp("Page.enable", {}, sessionId);
  return sessionId;
};

const server = http.createServer(async (req, res) => {
  const reply = (status, body) => { res.writeHead(status, { "Content-Type": "application/json" }); res.end(JSON.stringify(body)); };
  if (req.method === "GET" && req.url === "/visited") return reply(200, visited);
  if (req.headers.authorization !== "Bearer " + token) return reply(401, { error: "token" });
  let body = "";
  for await (const chunk of req) body += chunk;
  try {
    const input = JSON.parse(body);
    if (req.url === "/login-open") return reply(200, await browser.open(input.login, input.url, activate, input.allowed_hosts, ""));
    if (req.url === "/login-finish") { await browser.finish(input.login); return reply(200, { ok: true }); }
    reply(404, { error: "path" });
  } catch (error) {
    reply(400, { error: error.message });
  }
});
server.listen(0, "127.0.0.1", () => console.log(JSON.stringify({ port: server.address().port })));
