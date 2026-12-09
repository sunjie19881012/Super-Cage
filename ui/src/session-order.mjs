export const sessionKey = tab => tab.cli_session_id ? `session:${tab.cli_session_id}` : tab.id;

export function archiveSessionDestination(rows, archivedId, currentId) {
  if (archivedId !== currentId) return undefined;
  const index = rows.findIndex(row => row.cli_session_id === archivedId);
  if (index === -1) return null;
  const canOpen = row => row.cli_session_id && !row.pending && !row.sessionRunningElsewhere;
  return rows.slice(index + 1).find(canOpen) ?? rows.slice(0, index).findLast(canOpen) ?? null;
}

export function projectSessionRows(tabs, sessions, saved, manualOrder, baseline) {
  const live = tabs.filter(tab => !tab.closed || !sessions.some(session => session.id === tab.cli_session_id));
  const rows = [
    ...sessions.map(session => live.find(tab => tab.cli_session_id === session.id) || ({
      id: `session:${session.id}`, kind: "terminal", workspace: session.workspace,
      title: session.title, cli_session_id: session.id, historySession: session,
      claudeAccountNumber: session.claudeAccountNumber,
    })),
    ...live.filter(tab => !sessions.some(session => session.id === tab.cli_session_id)),
  ].map(tab => {
    const session = sessions.find(session => session.id === tab.cli_session_id);
    return { ...tab, claudeAccountNumber: session?.account_id ? session.claudeAccountNumber : tab.claudeAccountNumber,
      sessionActive: Boolean(session?.active),
      sessionRunningElsewhere: Boolean(tab.historySession && session?.running),
      sessionClaudeDesktop: Boolean(tab.historySession && session?.running && session?.claude_desktop),
      sessionPinned: Boolean(session ? session.pinned : saved[tab.id]?.pinned),
      earlierParts: Number(session?.earlier_parts) > 0 ? Number(session.earlier_parts) : 0,
      earlierSession: session && Number(session.earlier_parts) > 0 ? session : undefined };
  });
  for (const row of rows) if (!baseline.has(sessionKey(row))) baseline.set(sessionKey(row), baseline.size);
  return rows.sort((a, b) => {
    const rank = row => manualOrder?.includes(sessionKey(row)) ? manualOrder.indexOf(sessionKey(row)) : manualOrder?.length;
    if (manualOrder) return rank(a) - rank(b) || baseline.get(sessionKey(a)) - baseline.get(sessionKey(b));
    return Number(b.sessionActive) - Number(a.sessionActive) || Number(b.sessionPinned) - Number(a.sessionPinned) ||
      baseline.get(sessionKey(a)) - baseline.get(sessionKey(b));
  });
}
