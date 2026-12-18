import { hiddenDiscussion, mixedSessionRows } from "./session-provider.mjs";

export const RECENT_LIMIT = 10;

export function activityMillis(value) {
  if (typeof value === "number") return value < 1e12 ? value * 1000 : value;
  return Date.parse(value) || 0;
}

export function recentWorkspace(groups, preferred, lastUsed, sessions) {
  const find = path => path && groups.find(group => group.workspace === path || group.folders.includes(path));
  const chosen = find(preferred) || find(lastUsed);
  if (chosen) return chosen;
  const recent = [...sessions].sort((a, b) => activityMillis(b.updated_at) - activityMillis(a.updated_at))
    .find(session => !hiddenDiscussion(session) && find(session.workspace));
  return find(recent?.workspace) || groups[0];
}

export function recentRows(group, tabs, sessions, saved) {
  if (!group) return [];
  const folders = group.folders;
  const localSessions = sessions.filter(session => folders.includes(session.workspace));
  const byId = new Map(localSessions.map(session => [session.id, session]));
  const localTabs = tabs.filter(tab => tab.kind === "terminal" && folders.includes(tab.workspace) &&
    !tab.incognito && !tab.pending && (tab.cli_session_id || ["claude", "codex"].includes(tab.terminalKind)));
  return mixedSessionRows(localTabs, localSessions, saved, undefined, new Map()).map(row => {
    const session = byId.get(row.cli_session_id);
    return { ...row, activity: activityMillis(session?.updated_at || row.updated_at || row.created_at),
      replySource: session?.has_history === false ? undefined : session };
  }).sort((a, b) => b.activity - a.activity);
}

export function visibleRecentRows(rows, held) {
  if (!held) return rows.slice(0, RECENT_LIMIT);
  const byId = new Map(rows.map(row => [row.id, row]));
  return held.map(id => byId.get(id) || null);
}

export function recentShortcut(event) {
  if (!event.ctrlKey || event.metaKey || event.altKey || event.shiftKey || !/^[0-9]$/.test(event.key)) return -1;
  return (Number(event.key) || RECENT_LIMIT) - 1;
}

export function completedReplyIDs(turns) {
  return [...new Set(turns.filter(turn => turn.id && turn.text?.trim() &&
    ["completed", "failed", "stopped", "interrupted"].includes(turn.status)).map(turn => turn.id))];
}

export function unreadReplies(replies, lastRead) {
  if (lastRead === undefined) return 0;
  return replies.length - (replies.lastIndexOf(lastRead) + 1);
}
