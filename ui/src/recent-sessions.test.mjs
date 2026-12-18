import assert from "node:assert/strict";
import test from "node:test";
import { completedReplyIDs, recentRows, recentShortcut, recentWorkspace, unreadReplies, visibleRecentRows } from "./recent-sessions.mjs";

import { discussionRows } from "./session-provider.mjs";

const projects = [
  { workspace: "/a", folders: ["/a", "/extra"] },
  { workspace: "/b", folders: ["/b"] },
];
const history = [
  { id: "x", workspace: "/extra", updated_at: 1796900000, pinned: true },
  { id: "y", workspace: "/a", updated_at: "2026-12-11T10:00:00Z", active: true },
  { id: "z", workspace: "/b", updated_at: "2026-12-11T11:00:00Z" },
];
test("default workspace supersedes local recency and a removed project falls back", () => {
  assert.equal(recentWorkspace(projects, "/a", "/b", history), projects[0]);
  assert.equal(recentWorkspace(projects, "/removed", "/extra", history), projects[0]);
  assert.equal(recentWorkspace(projects, "", "", history), projects[1]);
});

test("discussion group uses live project membership and leaves regular shortcuts untouched", () => {
  const session = { ...history[1], discussion: true, discussion_title: "评审" };
  const tab = { id: "live", cli_session_id: "y", workspace: "/a", kind: "terminal", discussion: true };
  const group = (patch = {}, tabs = [tab]) => discussionRows(projects[0].folders, tabs, [{ ...session, ...patch }], {});
  assert.deepEqual(group().map(row => [row.id, row.title]), [["live", "评审"]]);
  assert.equal(group({}, [])[0].historySession.id, "y");
  assert.equal(group({ custom_title: "我接手的评审" })[0].title, "我接手的评审");
  assert.deepEqual(recentRows(projects[0], [tab], [session], {}), []);
  for (const patch of [{ discussion_title: "" }, { workspace: "/b" }, { pinned: true },
    { discussion_visible: true }, { deleted: true }, { archived: true }]) assert.deepEqual(group(patch), []);
});

test("discussion terminals stay out of recents until explicitly shown", () => {
  const session = { ...history[1], discussion: true };
  const tabs = [{ id: "terminal:y", cli_session_id: "y", workspace: "/a", kind: "terminal", discussion: true }];
  const rows = sessions => recentRows(projects[0], tabs, sessions, {}).map(row => row.id);
  assert.deepEqual(rows([]), []);
  assert.deepEqual(rows([session, history[0]]), ["session:x"]);
  assert.deepEqual(rows([{ ...session, discussion_visible: true }]), ["terminal:y"]);
  assert.deepEqual(rows([{ ...session, pinned: true }]), ["terminal:y"]);
});

test("recent rows order by activity, deduplicate live sessions, and exclude private terminals", () => {
  const tabs = [
    { id: "terminal:y", cli_session_id: "y", workspace: "/a", kind: "terminal" },
    { id: "private", kind: "terminal", workspace: "/a", terminalKind: "claude", incognito: true },
    { id: "shell", kind: "terminal", workspace: "/a", terminalKind: "shell" },
  ];
  assert.deepEqual(recentRows(projects[0], tabs, history, {}).map(row => [row.id, row.sessionActive]), [
    ["terminal:y", true], ["session:x", false],
  ]);
});

test("the tenth position uses Ctrl+0 and hovered slots keep their order", () => {
  const rows = Array.from({ length: 12 }, (_, index) => ({ id: String(index) }));
  const ordered = visibleRecentRows(rows, null);
  assert.equal(ordered.length, 10);
  assert.equal(ordered[recentShortcut({ key: "0", ctrlKey: true })].id, "9");
  assert.equal(recentShortcut({ key: "1", ctrlKey: true }), 0);
  assert.equal(recentShortcut({ key: "1", ctrlKey: true, altKey: true }), -1);
  assert.deepEqual(visibleRecentRows(rows.toReversed().filter(row => row.id !== "1"), ["0", "1", "2"]), [rows[0], null, rows[2]]);
});

test("unread counts complete text replies after the read marker", () => {
  const replies = completedReplyIDs([
    { id: "old", text: "seen", status: "completed" },
    { id: "wait", text: "partial", status: "running" },
    { id: "tool", text: "", status: "completed" },
    { id: "new", text: "new reply", status: "completed" },
    { id: "new", text: "same reply", status: "completed" },
  ]);
  assert.deepEqual(replies, ["old", "new"]);
  assert.equal(unreadReplies(replies, undefined), 0);
  assert.equal(unreadReplies(replies, "old"), 1);
  assert.equal(unreadReplies(replies, "new"), 0);
  assert.equal(unreadReplies(replies, null), 2);
});
