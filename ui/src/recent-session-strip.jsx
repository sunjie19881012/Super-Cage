import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { MoreHorizontal, Pencil, Plus } from "lucide-react";
import { api } from "./api";
import { Modal } from "./modal";
import { readLocal, tabName } from "./workspace-state.mjs";
import { relativeTime } from "./workbench-home";
import { discussionRows, sessionViewPath } from "./session-provider.mjs";
import { completedReplyIDs, recentRows, recentShortcut, RECENT_LIMIT, unreadReplies, visibleRecentRows } from "./recent-sessions.mjs";
import "./recent-session-strip.css";

function useUnreadReplies(sessions, watched, current, visible, storageKey) {
  const [initial] = useState(() => readLocal(storageKey, {}));
  const [read, setRead] = useState(initial);
  const [snapshots, setSnapshots] = useState({});
  const requested = useRef(new Map());
  const ids = JSON.stringify([...new Set([...watched, current].filter(Boolean))].sort());

  useEffect(() => {
    if (!visible) return;
    const watchedIDs = new Set(JSON.parse(ids));
    const targets = sessions.filter(session => watchedIDs.has(session.id) && session.has_history !== false &&
      requested.current.get(session.id) !== String(session.updated_at) + ":" + Boolean(session.active));
    if (!targets.length) return;
    const controller = new AbortController();
    async function fetchNext() {
      while (!controller.signal.aborted && targets.length) {
        const session = targets.shift();
        const revision = String(session.updated_at) + ":" + Boolean(session.active);
        try {
          const view = await api(sessionViewPath(session.id).replace(/^\/api/, ""), undefined, undefined, {}, { signal: controller.signal });
          if (controller.signal.aborted || !Array.isArray(view?.turns)) continue;
          requested.current.set(session.id, revision);
          const ids = completedReplyIDs(view.turns);
          setSnapshots(previous => ({ ...previous, [session.id]: ids }));
        } catch { /* The next list update can retry a failed read. */ }
      }
    }
    for (let i = 0, workers = Math.min(2, targets.length); i < workers; i++) void fetchNext();
    return () => controller.abort();
  }, [ids, sessions, visible]);

  useEffect(() => {
    if (!visible) return;
    setRead(previous => {
      let next = previous;
      for (const [id, replies] of Object.entries(snapshots)) {
        const last = replies.at(-1) || null;
        if ((id === current || previous[id] === undefined) && previous[id] !== last) {
          if (next === previous) next = { ...previous };
          next[id] = last;
        }
      }
      return next;
    });
  }, [current, snapshots, visible]);

  useEffect(() => {
    if (read === initial) return;
    try { localStorage.setItem(storageKey, JSON.stringify(read)); }
    catch { /* Unread markers remain usable in this window. */ }
  }, [read, initial, storageKey]);

  return id => id === current ? 0 : unreadReplies(snapshots[id] || [], read[id]);
}

export function RecentSessionStrip({
  group, name, isDefault, tabs, sessions, saved, active, currentSession, shown, visible, busy, ready,
  canCreate, storageKey, toolbar, onOpen, onRename, onCreate, createMenu,
}) {
  const [held, hold] = useState(null);
  const [all, setAll] = useState(false);
  const rows = recentRows(group, tabs, sessions, saved);
  const discussions = discussionRows(group.folders, tabs, sessions, saved);
  const listing = all === "discussions" ? discussions : rows;
  const recent = visibleRecentRows(rows, held);
  const unread = useUnreadReplies(sessions, rows.slice(0, RECENT_LIMIT).map(row => row.replySource?.id),
    currentSession, visible, storageKey);
  const latest = useRef(null);
  const disabled = row => busy || !ready || row.sessionRunningElsewhere;
  latest.current = { recent, onOpen, disabled };

  useEffect(() => {
    if (!shown) {
      hold(null);
      setAll(false);
      return;
    }
    const key = event => {
      const index = recentShortcut(event);
      if (index < 0 || event.isComposing || document.querySelector('[role="dialog"], [role="menu"]')) return;
      const row = latest.current.recent[index];
      // Reserve all ten positions while the strip is visible, including empty slots.
      event.preventDefault();
      event.stopImmediatePropagation();
      if (row && !event.repeat && !latest.current.disabled(row)) latest.current.onOpen(row);
    };
    window.addEventListener("keydown", key, true);
    return () => window.removeEventListener("keydown", key, true);
  }, [shown]);

  if (!shown) return null;
  const activeRow = row => row.id === active || row.cli_session_id && row.cli_session_id === currentSession;
  const description = row => [
    row.sessionActive ? "进行中" : "空闲",
    row.activity ? relativeTime(new Date(row.activity).toISOString()) : "",
  ].filter(Boolean).join(" · ");
  const renderRow = (row, index, list = false) => {
    const title = list && all === "discussions" ? row.title : tabName(row, saved);
    const count = unread(row.cli_session_id);
    const rename = event => {
      if (disabled(row)) return;
      event.preventDefault();
      event.stopPropagation();
      onRename(row);
    };
    return <div key={row.id} className="recent-session-item"
      style={list ? undefined : {"--expanded-title": Math.min(title.length, 38) + "ch"}}
      onContextMenu={rename}>
      <button type="button" className="recent-session"
        aria-label={title + (count ? `，${count} 条未读回复` : "")}
        aria-current={activeRow(row) || undefined} disabled={disabled(row)}
        aria-keyshortcuts={list ? undefined : "Control+" + ((index + 1) % RECENT_LIMIT)}
        onKeyDown={event => { if (event.key === "F2" && !event.repeat) rename(event); }}
        onClick={() => { if (list) setAll(false); onOpen(row); }}>
        <i className={row.sessionActive ? "recent-session-dot running" : "recent-session-dot"} aria-hidden="true" />
        <span className="recent-session-title">{title}</span>
        <span className="recent-session-detail">{description(row)}</span>
        {!!count && <span className="recent-session-unread" aria-hidden="true">{count}</span>}
      </button>
      <button type="button" className="icon-button recent-session-rename" disabled={disabled(row)}
        aria-label={"重命名 " + title} title="重命名会话 (F2)" aria-keyshortcuts="F2" onClick={rename}>
        <Pencil size={13} />
      </button>
    </div>;
  };

  const strip = <div className={"recent-session-strip" + (toolbar ? "" : " recent-session-standalone")}
    aria-label="最近会话" role="region" onMouseEnter={() => hold(recent.map(row => row?.id))} onMouseLeave={() => hold(null)}>
    <div className="recent-session-workspace">
      <strong title={name}><span aria-hidden="true">{isDefault ? "★ " : "☆ "}</span>{name}</strong>
      {discussions.length ? <button className="recent-discussions" type="button" aria-haspopup="dialog"
        onClick={() => setAll("discussions")}>讨论室 {discussions.length}</button>
        : <small>{isDefault ? "默认工作空间" : "最近使用的工作空间"}</small>}
    </div>
    <div className="recent-session-grid">
      {[0, 5].map(start => <div className="recent-session-row" key={start}>
        {Array.from({ length: 5 }, (_, position) => {
          const index = start + position;
          return recent[index] ? renderRow(recent[index], index) :
            <span key={index} className="recent-session-empty" aria-hidden="true" />;
        })}
      </div>)}
      {!rows.length && <span className="recent-session-no-results">暂无会话</span>}
    </div>
    <div className="recent-session-actions">
      <button className="icon-button" type="button" aria-label="新建会话" title="新建会话" aria-haspopup="menu"
        data-terminal-location="recent-sessions" disabled={!canCreate} onClick={event => onCreate(group.workspace, event.currentTarget)}><Plus size={16} /></button>
      <button className="icon-button" type="button" aria-label="全部会话" title="全部会话" aria-haspopup="dialog"
        onClick={() => setAll("sessions")}><MoreHorizontal size={16} /></button>
      {createMenu}
    </div>
  </div>;
  return <>
    {toolbar ? createPortal(strip, toolbar) : strip}
    {all && <Modal title={name + (all === "discussions" ? " · 讨论室" : " · 全部会话")} onClose={() => setAll(false)}>
      <div className="recent-session-all">
        {listing.length ? listing.map((row, index) => renderRow(row, index, true)) :
          <p>{all === "discussions" ? "讨论已收起，可在指挥中心查看记录" : "暂无会话"}</p>}
      </div>
    </Modal>}
  </>;
}
