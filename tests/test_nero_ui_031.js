/**
 * MuseLatch 0.3.1 — Simulated-DOM tests for Quick Toggle Rules UI.
 */
"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const rootDir = path.resolve(__dirname, "..");
const adapterSrc = fs.readFileSync(path.join(rootDir, "muse_adapter", "nero_adapter.js"), "utf8");
const appHtml = fs.readFileSync(path.join(rootDir, "muse_adapter", "nero_app.html"), "utf8");
const appScriptMatch = appHtml.match(/<script[^>]*id="nero-app-script"[^>]*>([\s\S]*?)<\/script>/)
  || appHtml.match(/<script>([\s\S]*?)<\/script>\s*<\/body>/);
if (!appScriptMatch) throw new Error("Cannot locate main script in nero_app.html");
const appScript = appScriptMatch[1];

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
    dispatch: (ev, payload) => { for (const fn of listeners[ev] || []) fn(payload || {}); },
    querySelectorAll: () => [],
  };
}

function makeFakeDoc() {
  const map = {};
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
  for (const id of ids) map[id] = makeEl(id);
  return {
    readyState: "complete",
    getElementById: (id) => map[id] || null,
    querySelectorAll: () => [],
    _map: map,
  };
}

function loadAppEnv() {
  const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    Date,
    Math,
    JSON,
    URL,
    MUSELATCH_AUTO_BOOT: false,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(adapterSrc, sandbox);
  vm.runInContext(appScript, sandbox);
  return sandbox;
}

async function run() {
  const env = loadAppEnv();
  const doc = makeFakeDoc();

  let ruleStatus = "active";
  let rev = 10;
  let lastProposed = null;

  const mockAdapter = {
    mode: "editable_local_bridge",
    async readBundle() {
      const rule = {
        id: "r-toggle-1",
        scope: "global",
        key: "申请不回复一直提醒",
        text: "重要申请无回复时持续提醒",
        version: 1,
        status: ruleStatus,
        enabled: ruleStatus === "active",
        ui_control: "toggle",
        source_type: "space_proposal",
      };
      return {
        editable: true,
        db_purpose: "standard",
        formal_write_enabled: false,
        approver: { configured: true, key_id: "yan-01", auth_mode: "external_ed25519" },
        pending_inbox: [],
        state: {
          rev,
          export_seq: rev,
          snapshot_at: "2026-12-21T12:00:00+08:00",
          projects: [{ id: "proj1", name: "日常项目" }],
          chats: [{ id: "chat1", name: "日常对话", project: "proj1", epoch: 1 }],
          rules: [rule],
          history: [],
        },
        effective: {
          rules: ruleStatus === "active" ? [rule] : [],
        },
      };
    },
    async propose(payload) {
      lastProposed = payload;
      return { id: "prop-toggle-new", status: "pending" };
    },
    async pauseRule(body) {
      if (!body.approval_receipt) {
        const err = new Error("正式库需要外部批准凭证");
        err.code = "AUTH_REQUIRED";
        err.approval_challenge = {
          format: "muselatch-approval-receipt/v1",
          operation: "set_rule_status",
          base_rev: rev,
          target_payload: { rule_id: body.rule_id, target_status: "paused" },
        };
        throw err;
      }
      ruleStatus = "paused";
      rev += 1;
      return { id: body.rule_id, status: "paused", rev };
    },
    async restoreRule(body) {
      if (!body.approval_receipt) {
        const err = new Error("正式库需要外部批准凭证");
        err.code = "AUTH_REQUIRED";
        err.approval_challenge = {
          format: "muselatch-approval-receipt/v1",
          operation: "set_rule_status",
          base_rev: rev,
          target_payload: { rule_id: body.rule_id, target_status: "active" },
        };
        throw err;
      }
      ruleStatus = "active";
      rev += 1;
      return { id: body.rule_id, status: "active", rev };
    },
  };

  const ctrl = env.MuseLatchEditableUI.createEditableController({ document: doc, adapter: mockAdapter });
  await ctrl.refresh();

  // 1. Toggle rule renders in quick-toggles-box on global scope
  assert.ok(doc._map["content-area"].innerHTML.includes("quick-toggles-box"), "quick-toggles-box should render");
  assert.ok(doc._map["content-area"].innerHTML.includes("申请不回复一直提醒"), "toggle rule key should appear");
  assert.ok(doc._map["content-area"].innerHTML.includes('data-target-status="paused"'), "active toggle should offer pause");

  // 2. Request toggle off without receipt -> AUTH_REQUIRED challenge + switches to manage tab
  const r1 = await ctrl.requestToggleRule("r-toggle-1", "paused");
  assert.strictEqual(r1.ok, false);
  assert.strictEqual(ctrl.getContext().tab, "manage");
  assert.ok(doc._map["challenge-preview"].value.includes("set_rule_status"), "challenge-preview should contain set_rule_status");

  // 3. Execute with signed receipt -> pauses rule & keeps it visible in quick-toggles-box as paused
  const r2 = await ctrl.executeWithReceipt({ receipt_id: "rcpt-1", signature: "sig-ok" });
  assert.strictEqual(r2.ok, true);
  ctrl.selectTab("rules");
  assert.ok(doc._map["content-area"].innerHTML.includes("已关闭（暂停）"), "paused toggle must remain visible to turn back ON");
  assert.ok(doc._map["content-area"].innerHTML.includes('data-target-status="active"'), "paused toggle should offer activate");

  // 4. Draft toggle checkbox sends params: { ui_control: "toggle" }
  doc._map["draft-key"].value = "每日晚间提醒";
  doc._map["draft-text"].value = "每晚 22:00 提醒核对日程";
  doc._map["draft-ui-toggle"].checked = true;
  await ctrl.submitProposal();
  assert.strictEqual(JSON.stringify(lastProposed.params), JSON.stringify({ ui_control: "toggle" }));

  console.log("PASS: test_nero_ui_031.js (4/4 assertions passed)");
}

run().catch((err) => {
  console.error("FAIL:", err);
  process.exit(1);
});
