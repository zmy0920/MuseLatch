/**
 * MuseLatch 0.4.1 — Simulated-DOM test for anti-stall alert UI inside "执行巡查".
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
        patrol_config: {
          enabled: true,
          read_only: true,
          stall_timeout_minutes: 30,
          repeat_reminder_minutes: 30,
        },
        pending_inbox: [],
        state: { rev: 42, export_seq: 42, snapshot_at: "2026-12-22T09:00:00+08:00", projects: [], chats: [], rules: [], history: [] },
        effective: null,
      };
    },
    async runPatrol() {
      return {
        enabled: true,
        read_only: true,
        status: "alert_stalled",
        silent: false,
        ledger_rev: 42,
        stall_timeout_minutes: 30,
        repeat_reminder_minutes: 30,
        cadence: { activity_level: "executing", activity_label: "执行中（5 分钟 · 停滞告警紧盯）", interval_minutes: 5, silent: false },
        counts: { normal: 0, violation: 0, pending_verification: 1, uncovered: 0 },
        items: [],
        stalled_alerts: [
          {
            task_id: "t-overnight",
            title: "0.4.0 下载后推进",
            stalled_minutes: 480,
            reminder_count: 2,
            stuck_at: "停了一夜未汇报进度",
            tried: ["已下载包", "已做希核验"],
            decision_needed: "确认是否继续推 GitHub",
          },
        ],
      };
    },
  };

  const ctrl = sandbox.MuseLatchEditableUI.createEditableController({ document: doc, adapter: mockAdapter });
  await ctrl.refresh();
  const r = await ctrl.runPatrolDirect({ events: [], tasks: [{ task_id: "t-overnight" }] });
  assert.strictEqual(r.ok, true);

  const html = doc._map["content-area"].innerHTML;
  assert.ok(html.includes('id="stalled-alerts-box"'), "should render stalled-alerts-box");
  assert.ok(html.includes("已停滞 480 分钟"), "should show stalled duration");
  assert.ok(html.includes("第 2 次提醒"), "should show repeat reminder count");
  assert.ok(html.includes("卡在哪：") && html.includes("停了一夜未汇报进度"), "should show stuck_at");
  assert.ok(html.includes("试过什么：") && html.includes("已下载包；已做希核验"), "should show tried");
  assert.ok(html.includes("要拍板什么：") && html.includes("确认是否继续推 GitHub"), "should show decision_needed");

  console.log("PASS: test_nero_ui_041.js (6/6 assertions passed)");
}

run().catch((err) => {
  console.error("FAIL:", err);
  process.exit(1);
});
