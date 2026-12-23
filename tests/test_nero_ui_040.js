/**
 * MuseLatch 0.4.0 — Simulated-DOM test for the "执行巡查" tab.
 */
"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const rootDir = path.resolve(__dirname, "..");
const adapterSrc = fs.readFileSync(path.join(rootDir, "muse_adapter", "nero_adapter.js"), "utf8");
const appHtml = fs.readFileSync(path.join(rootDir, "muse_adapter", "nero_app.html"), "utf8");
const m = appHtml.match(/<script id="nero-app-script">([\s\S]*?)<\/script>/);
if (!m) throw new Error("Cannot locate nero-app-script");
const appScript = m[1];

function makeEl(id) {
  const listeners = {};
  const classes = new Set();
  return {
    id,
    value: "",
    checked: false,
    textContent: "",
    innerHTML: "",
    className: "",
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      toggle: (c, f) => (f === undefined ? (classes.has(c) ? classes.delete(c) : classes.add(c)) : (f ? classes.add(c) : classes.delete(c))),
      contains: (c) => classes.has(c),
    },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    querySelectorAll: () => [],
  };
}

function makeFakeDoc() {
  const ids = [
    "meta-rev", "meta-seq", "meta-snapshot-at", "btn-refresh", "status-notice",
    "feedback-banner", "stale-banner", "boundary-banner", "side-wrap", "side-nav",
    "scope-title", "scope-subtitle", "tab-bar", "inbox-badge", "proposal-editor",
    "editor-heading", "editor-scope-pill", "draft-key", "draft-expires", "draft-text",
    "draft-ui-toggle", "btn-clear-draft", "btn-submit-proposal", "search-input",
    "content-area", "detail-drawer", "manage-panel", "approver-status-pill",
    "approver-bind-box", "bind-key-id", "bind-pubkey", "btn-bind-pubkey",
    "challenge-preview", "receipt-input", "btn-execute-receipt", "btn-copy-challenge",
    "btn-mg-create-project", "btn-mg-bind-chat", "btn-backup-create", "btn-drawer",
  ];
  const map = {};
  for (const id of ids) map[id] = makeEl(id);
  return { readyState: "complete", getElementById: (id) => map[id] || null, querySelectorAll: () => [], _map: map };
}

async function run() {
  const sandbox = { console, Date, Math, JSON, URL, MUSELATCH_AUTO_BOOT: false };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(adapterSrc, sandbox);
  vm.runInContext(appScript, sandbox);

  const doc = makeFakeDoc();
  const mockAdapter = {
    mode: "editable_local_bridge",
    async readBundle() {
      return {
        editable: true,
        db_purpose: "standard",
        approver: { configured: true, key_id: "yan-01" },
        patrol_config: { enabled: true, read_only: true, cadence_minutes: { executing: 5, normal: 10, low: 15, idle: null } },
        pending_inbox: [],
        state: {
          rev: 42,
          export_seq: 42,
          snapshot_at: "2026-12-21T16:00:00+08:00",
          projects: [],
          chats: [],
          rules: [],
          history: [],
        },
        effective: null,
      };
    },
    async runPatrol() {
      return {
        enabled: true,
        read_only: true,
        status: "checked",
        silent: false,
        ledger_rev: 42,
        cadence: { activity_level: "executing", activity_label: "执行中（5 分钟）", interval_minutes: 5, silent: false },
        counts: { normal: 2, violation: 1, pending_verification: 1, uncovered: 1 },
        items: [
          { event_id: "p1", rule_key: "书单格式", category: "violation", category_label: "违规", summary: "推荐超过 3 本", reason: "与 v1 不符", matched_rule_version: 1 },
        ],
      };
    },
  };

  const ctrl = sandbox.MuseLatchEditableUI.createEditableController({ document: doc, adapter: mockAdapter });
  await ctrl.refresh();

  ctrl.selectTab("patrol");
  const initialHtml = doc._map["content-area"].innerHTML;
  assert.ok(initialHtml.includes("通用巡查默认已开启"), "should show default ON badge");
  assert.ok(initialHtml.includes("执行中：5 分钟") && initialHtml.includes("普通活跃：10 分钟") && initialHtml.includes("低活跃：15 分钟") && initialHtml.includes("无新增：静默"), "should show all 4 cadence labels");
  assert.ok(initialHtml.includes("正常") && initialHtml.includes("违规") && initialHtml.includes("待核实") && initialHtml.includes("未覆盖"), "should show all 4 result categories");

  const r = await ctrl.runPatrolDirect({ activity_level: "executing", has_active_tasks: true, events: [{ event_id: "p1" }] });
  assert.strictEqual(r.ok, true);
  const afterHtml = doc._map["content-area"].innerHTML;
  assert.ok(afterHtml.includes("执行中（5 分钟）"), "should show active cadence");
  assert.ok(afterHtml.includes('id="patrol-cnt-violation">1</div>'), "should render violation counter");
  assert.ok(afterHtml.includes("推荐超过 3 本"), "should render patrol item");

  console.log("PASS: test_nero_ui_040.js (6/6 assertions passed)");
}

run().catch((err) => {
  console.error("FAIL:", err);
  process.exit(1);
});
