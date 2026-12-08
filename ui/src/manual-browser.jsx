import React, { useEffect, useRef, useState } from "react";
import { Clipboard, Copy, Play, Power, RefreshCw } from "lucide-react";
import RFB from "../.generated/novnc/core/rfb.js";
import { api, readClipboard, writeClipboard } from "./api";
import { runtimeSocketURL } from "./client-context.mjs";
import "./manual-browser.css";

export function ManualBrowser({ visible, ready }) {
  const canvas = useRef(null);
  const client = useRef(null);
  const copied = useRef("");
  const [running, setRunning] = useState(false);
  const [connected, setConnected] = useState(false);
  const [canCopy, setCanCopy] = useState(false);
  const [pending, setPending] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [transfer, setTransfer] = useState(null);

  useEffect(() => {
    if (!visible || !ready) return;
    const controller = new AbortController();
    api("/manual-browser", undefined, undefined, {}, { signal: controller.signal }).then(
      (result) => { if (!controller.signal.aborted) setRunning(result.running); },
      (failure) => { if (!controller.signal.aborted) setError(failure.message); },
    );
    return () => controller.abort();
  }, [visible, ready, attempt]);

  useEffect(() => {
    if (!visible || !ready || !running || !canvas.current) return;
    const controller = new AbortController();
    let viewer;
    api("/manual-browser/vnc-credentials", undefined, undefined, {}, { signal: controller.signal }).then(({ password }) => {
      if (controller.signal.aborted) return;
      viewer = new RFB(canvas.current, runtimeSocketURL("/manual-browser/vnc"), {
        wsProtocols: ["binary"], credentials: { password },
      });
      client.current = viewer;
      viewer.scaleViewport = true;
      viewer.resizeSession = true;
      viewer.background = "var(--paper)";
      viewer.addEventListener("connect", () => setConnected(true));
      viewer.addEventListener("clipboard", ({ detail }) => {
        copied.current = detail.text || "";
        setCanCopy(Boolean(copied.current));
      });
      viewer.addEventListener("disconnect", () => {
        if (controller.signal.aborted) return;
        setConnected(false);
        copied.current = "";
        setCanCopy(false);
        api("/manual-browser", undefined, undefined, {}, { signal: controller.signal }).then(
          (result) => {
            if (controller.signal.aborted) return;
            setRunning(result.running);
            if (result.running) setError("画面连接已断开，可以重新连接。");
          },
          (failure) => { if (!controller.signal.aborted) setError(failure.message); },
        );
      });
    }).catch((failure) => { if (!controller.signal.aborted) setError(failure.message); });
    return () => {
      controller.abort();
      viewer?.disconnect();
      client.current = null;
      copied.current = "";
      setConnected(false);
      setCanCopy(false);
    };
  }, [visible, ready, running, attempt]);

  async function action(name) {
    setPending(name);
    setError("");
    setNotice("");
    if (name === "stop") setTransfer(null);
    try {
      const result = await api(`/manual-browser/${name}`, {});
      setRunning(result.running);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setPending("");
    }
  }

  async function paste(text) {
    const viewer = client.current;
    if (!viewer) return;
    setNotice("");
    setError("");
    try {
      const value = text ?? await readClipboard();
      if (!value || viewer !== client.current) return;
      viewer.focus();
      await viewer.cagePasteText(value, { requestOnPaste: true });
      setNotice("已粘贴到手动浏览器。");
    } catch (failure) {
      if (viewer !== client.current) return;
      setError(failure.message || "无法读取本机剪贴板，可以使用文本传递。");
      setTransfer((value) => value ?? "");
    }
  }

  async function copy() {
    const text = copied.current;
    if (!text) return;
    setError("");
    setNotice("");
    try {
      await writeClipboard(text);
      setNotice("已复制到本机剪贴板。");
    } catch {
      setTransfer(text);
      setError("无法写入本机剪贴板，请从下方文本框复制。");
    }
  }

  return <section className="manual-browser">
    <div className="manual-browser-toolbar">
      {running ? <button className="quiet-button" disabled={Boolean(pending) || !ready} onClick={() => action("stop")}><Power size={15} />关闭浏览器</button>
        : <button className="primary" disabled={Boolean(pending) || !ready} onClick={() => action("start")}><Play size={15} />启动浏览器</button>}
      {running && <>
        <button className="quiet-button" disabled={!connected} onClick={() => paste()}><Clipboard size={15} />粘贴到浏览器</button>
        <button className="quiet-button" disabled={!connected || !canCopy} onClick={copy}><Copy size={15} />复制到本机</button>
        <button className="quiet-button" disabled={!connected} onClick={() => setTransfer((value) => value === null ? "" : null)}>文本传递</button>
        {!connected && <button className="quiet-button" onClick={() => { setError(""); setAttempt(n => n + 1); }}><RefreshCw size={15} />重新连接</button>}
      </>}
      {(pending || notice || running && !connected) && <span role="status">{pending === "start" ? "正在启动…" : pending === "stop" ? "正在关闭…" : notice || "等待浏览器画面…"}</span>}
    </div>
    {error && <p className="manual-browser-message" role="alert">{error}</p>}
    {transfer !== null && <div className="manual-browser-transfer">
      <textarea aria-label="传递的文本" value={transfer} onChange={event => setTransfer(event.target.value)} />
      <button className="quiet-button" disabled={!connected || !transfer} onClick={() => paste(transfer)}>粘贴这段文字</button>
    </div>}
    {running && <div className="manual-browser-canvas" ref={canvas}
      onKeyDownCapture={(event) => {
        if (!connected || !(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey || event.key.toLowerCase() !== "v") return;
        event.preventDefault();
        event.stopPropagation();
        if (!event.repeat) void paste();
      }}
      onPaste={(event) => {
        if (!connected || !event.clipboardData.types.includes("text/plain")) return;
        event.preventDefault();
        event.stopPropagation();
        void paste(event.clipboardData.getData("text/plain"));
      }} />}
  </section>;
}
