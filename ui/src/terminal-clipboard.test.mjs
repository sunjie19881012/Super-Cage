import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { terminalClipboardText } from "./terminal-clipboard.mjs";

test("OSC 52 accepts UTF-8 clipboard writes within the shared clipboard limit", () => {
  const text = "Claude 回复\n含有换行和 emoji 🖼️";
  assert.equal(terminalClipboardText(`c;${Buffer.from(text).toString("base64")}`), text);
  assert.equal(terminalClipboardText(";"), "");
  const maximum = "x".repeat(2 * 1024 * 1024);
  assert.equal(terminalClipboardText(`c;${Buffer.from(maximum).toString("base64")}`), maximum);
  assert.equal(terminalClipboardText(`c;${Buffer.from(maximum + "x").toString("base64")}`), undefined);
});

test("OSC 52 ignores clipboard reads, other selections and malformed content", () => {
  for (const value of ["c;?", "p;eA==", "c", "c;%%%", "c;eA", "c;e===", "c;/w=="])
    assert.equal(terminalClipboardText(value), undefined, value);
});

test("browser Claude Ctrl+V bypasses xterm and leaves native DOM paste enabled", () => {
  const views = readFileSync(new URL("./views.jsx", import.meta.url), "utf8");
  const start = views.indexOf("terminal.attachCustomKeyEventHandler((event) => {");
  const end = views.indexOf("const observer = new ResizeObserver", start);
  assert.ok(start >= 0 && end > start);
  const wire = new Function("terminal", "session", "agentOptsRef", "nativeAvailable", "terminalModifier", "receive",
    "readClipboardContent", views.slice(start, end));
  for (const native of [false, true]) {
    let handler, prevented = 0, reads = 0, uploads = 0;
    const agentOpts = { current: { agentConfig: {} } };
    wire({ attachCustomKeyEventHandler: callback => { handler = callback; } }, { terminalKind: "claude" },
      agentOpts, () => native, event => event.ctrlKey && event.shiftKey,
      () => { uploads++; }, () => { reads++; });
    const event = { type: "keydown", key: "v", ctrlKey: true, preventDefault: () => { prevented++; } };
    assert.equal(handler(event), false);
    assert.deepEqual([prevented, reads, uploads], native ? [1, 1, 1] : [0, 0, 0]);
    assert.equal(handler({ ...event, key: "V", shiftKey: true }), !native);
    assert.deepEqual([prevented, reads, uploads], native ? [2, 2, 2] : [0, 0, 0]);
    agentOpts.current.agentConfig.image_paste = false;
    assert.equal(handler(event), true);
  }
});
