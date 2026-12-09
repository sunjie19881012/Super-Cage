import assert from "node:assert/strict";
import { test } from "node:test";
import { archiveSessionDestination, projectSessionRows, sessionKey } from "./session-order.mjs";
import { sidebarProjectSessions } from "./session-provider.mjs";

const sessions = [
  { id: "one", title: "第一段", pinned: true },
  { id: "two", title: "第二段", active: true },
  { id: "three", title: "第三段" },
];
const keys = rows => rows.map(sessionKey);
test("external running state blocks only history without an owned live terminal", () => {
  const running = [{id:"external",running:true}, {id:"owned",running:true,claude_desktop:true}, {id:"stopped",running:false,claude_desktop:true}, {id:"desktop",running:true,claude_desktop:true}];
  const tabs = [{id:"terminal:owned",cli_session_id:"owned"}, {id:"terminal:old",cli_session_id:"external",closed:true}];
  const rows = projectSessionRows(tabs, running, {}, undefined, new Map());
  assert.equal(rows.find(row=>row.cli_session_id==="external").sessionRunningElsewhere,true);
  assert.equal(rows.find(row=>row.cli_session_id==="owned").sessionRunningElsewhere,false);
  assert.equal(rows.find(row=>row.cli_session_id==="stopped").sessionRunningElsewhere,false);
  assert.equal(rows.find(row=>row.cli_session_id==="desktop").sessionClaudeDesktop,true);
  assert.equal(rows.filter(row=>row.sessionClaudeDesktop).length,1,"only confirmed live Desktop history gets a desktop indicator");
  const exited = projectSessionRows(tabs, running.map(session=>({...session,running:false})), {}, undefined, new Map());
  assert.equal(exited.some(row=>row.sessionRunningElsewhere),false);
  assert.equal(exited.some(row=>row.sessionClaudeDesktop),false);
});
test("default activity, stable clicks and terminal attachment", () => {
  const baseline = new Map();
  const initial = projectSessionRows([], sessions, {}, undefined, baseline);
  assert.deepEqual(keys(initial), ["session:two", "session:one", "session:three"]);
  const open = [{ id: "terminal:new", cli_session_id: "three", kind: "terminal" }];
  assert.deepEqual(keys(projectSessionRows(open, [...sessions].reverse(), {}, undefined, baseline)), keys(initial));
  const ended = [{ ...open[0], closed: true }];
  assert.equal(projectSessionRows(ended, sessions, {}, undefined, baseline).length, 3);
});
test("manual order overrides activity and pinning, survives terminal ID changes", () => {
  const manual = ["session:three", "session:one", "session:two"];
  for (const id of ["terminal:first", "terminal:second"]) {
    const rows = projectSessionRows([{ id, cli_session_id: "three" }], sessions, {}, manual, new Map());
    assert.deepEqual(keys(rows), manual);
  }
  const rows = projectSessionRows([], [...sessions, { id: "new", active: true }], {}, manual, new Map());
  assert.deepEqual(keys(rows), [...manual, "session:new"]);
});

const archiveRows = (ids, order = ids) => sidebarProjectSessions("/project", ["/project", "/related"], [
  { id: "browser", kind: "browser", workspace: "/project" },
  { id: "terminal:shell", kind: "terminal", workspace: "/project" },
], [
  ...ids.map(id => ({ id, workspace: id === "previous" ? "/related" : "/project" })),
  { id: "other-project", workspace: "/somewhere-else", active: true },
], { sessionOrder: { "/project": order.map(id => `session:${id}`) } }, new Map());

test("archiving the current conversation opens the next sidebar conversation in the project", () => {
  const rows = archiveRows(["next", "current", "previous"], ["previous", "current", "next"]);
  assert.equal(archiveSessionDestination(rows, "current", "current").historySession.id, "next");
});

test("archiving the last conversation opens the previous one, including a related project folder", () => {
  const rows = archiveRows(["first", "previous", "current"]);
  assert.equal(archiveSessionDestination(rows, "current", "current").historySession.id, "previous");
});

test("archiving the only conversation goes home even if a browser, shell or other project is open", () => {
  assert.equal(archiveSessionDestination(archiveRows(["current"]), "current", "current"), null);
});

test("archiving a background conversation keeps the selected conversation or page", () => {
  const rows = archiveRows(["current", "background"]);
  assert.equal(archiveSessionDestination(rows, "background", "current"), undefined);
  assert.equal(archiveSessionDestination(rows, "background", undefined), undefined);
});

test("an occupied Claude history row is skipped like a disabled sidebar row", () => {
  const rows = archiveRows(["current", "occupied", "next"]);
  rows.find(row => row.cli_session_id === "occupied").sessionRunningElsewhere = true;
  assert.equal(archiveSessionDestination(rows, "current", "current").historySession.id, "next");
});
