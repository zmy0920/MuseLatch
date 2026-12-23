"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const crypto = require("crypto");

function makeMockEl(id) {
  const classes = new Set();
  const listeners = {};
  return {
    id,
    value: "",
    innerHTML: "",
    textContent: "",
    disabled: false,
    open: false,
    className: "",
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      contains(c) { return classes.has(c); },
      toggle(c, force) {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c); else classes.add(c);
        } else if (force) classes.add(c); else classes.delete(c);
      },
    },
    addEventListener(ev, fn) {
      listeners[ev] = listeners[ev] || [];
      listeners[ev].push(fn);
    },
    dispatch(ev, arg) {
      (listeners[ev] || []).forEach((fn) => fn(arg || {}));
    },
    focus() {},
    querySelectorAll() { return []; },
  };
}

function testCssFixes() {
  const neroHtml = fs.readFileSync(path.join(__dirname, "..", "muse_adapter", "nero_app.html"), "utf8");
  const mobileIdx = neroHtml.indexOf("@media (max-width:860px)");
  assert.ok(mobileIdx > 0, "mobile media query must exist");
  const mobileBlock = neroHtml.slice(mobileIdx, mobileIdx + 1200);
  assert.ok(mobileBlock.includes("grid-template-columns:minmax(0,1fr)"), "mobile main grid must use minmax(0,1fr) to prevent 390px horizontal overflow");
  assert.ok(!mobileBlock.includes("grid-template-columns:1fr;"), "mobile main grid must not use unconstrained 1fr");
  assert.ok(mobileBlock.includes("#main-panel,.panel") && mobileBlock.includes("min-width:0;max-width:100%"), "#main-panel must clamp min-width:0 and max-width:100%");

  assert.ok(neroHtml.includes("button:hover:not(:disabled):not(.active)"), "button:hover must exclude .active");
  assert.ok(neroHtml.includes(".tab-btn.active:hover:not(:disabled)"), "active tab must preserve gradient background and white text on hover");
  assert.ok(neroHtml.includes(".nav-item.active:hover:not(:disabled)"), "active nav item must preserve gradient background and white text on hover");
}

async function testMainAppTabFadeOut() {
  const neroHtml = fs.readFileSync(path.join(__dirname, "..", "muse_adapter", "nero_app.html"), "utf8");
  const m = neroHtml.match(/<script id="nero-app-script">([\s\S]*?)<\/script>/);
  assert.ok(m && m[1], "nero-app-script must exist");

  const map = {};
  const ids = [
    "mode-badge", "meta-rev", "meta-seq", "meta-snapshot-at", "status-notice",
    "feedback-banner", "stale-banner", "boundary-banner", "side-nav", "side-wrap",
    "scope-title", "scope-subtitle", "tab-bar", "inbox-badge", "proposal-editor",
    "manage-panel", "content-area", "detail-drawer", "approver-status-pill",
    "approver-bind-box", "search-input", "draft-key", "draft-text", "draft-expires",
    "draft-is-toggle", "editor-scope-pill", "challenge-preview", "receipt-input",
  ];
  for (const id of ids) map[id] = makeMockEl(id);
  map["manage-panel"].classList.add("hidden");

  const timers = [];
  const doc = {
    readyState: "complete",
    getElementById(id) { return map[id] || null; },
    querySelectorAll() { return []; },
    addEventListener() {},
  };
  const sb = {
    window: null,
    globalThis: null,
    document: doc,
    requestAnimationFrame(fn) { fn(); },
    setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; },
    clearTimeout() {},
    JSON, Object, Array, String, Number, Boolean, Math, Date, Set, Error, console,
  };
  sb.window = sb;
  sb.globalThis = sb;
  vm.createContext(sb);
  vm.runInContext(m[1], sb);

  const mockAdapter = {
    async readBundle() {
      return {
        editable: true,
        db_purpose: "standard",
        formal_write_enabled: false,
        approver: { configured: true, key_id: "yan-01" },
        patrol_config: { enabled: true, read_only: true },
        pending_inbox: [],
        effective: null,
        state: {
          rev: 1, export_seq: 1, snapshot_at: "2026-12-22T12:00:00+08:00",
          projects: [], chats: [], rules: [], conflicts: [], history: [],
        },
      };
    },
  };
  const ctrl = sb.MuseLatchEditableUI.createEditableController({ document: doc, adapter: mockAdapter });
  await ctrl.refresh();

  ctrl.selectTab("patrol");
  assert.strictEqual(map["content-area"].classList.contains("fade-out"), true, "selectTab must add .fade-out to trigger fadeOutSoft");
  assert.ok(timers.length > 0, "selectTab fade-out must schedule completion timer");
  timers.shift().fn();
  assert.strictEqual(map["content-area"].classList.contains("fade-out"), false, "selectTab must remove .fade-out after animation");
  assert.ok(map["content-area"].innerHTML.includes("执行巡查"), "selectTab must render patrol tab after fade-out");
}

function testApproverClearFadeOut() {
  const html = fs.readFileSync(path.join(__dirname, "..", "offline_approver", "MuseLatch-Offline-Approver.html"), "utf8");
  const m = html.match(/<script id="offline-approver-script">([\s\S]*?)<\/script>/);
  assert.ok(m && m[1], "offline-approver-script must exist");

  const map = {};
  const ids = [
    "msg-box", "key-status-pill", "drawer-key-label", "key-drawer",
    "btn-paste-ch", "btn-clear-ch", "btn-parse-ch", "btn-sign-ch",
    "challenge-in", "visual-summary", "receipt-out", "btn-copy-rcpt", "btn-download-rcpt",
    "key-id", "ttl-sec", "app-storage-bar", "app-backup-panel", "backup-mode-badge",
    "backup-folder-path", "btn-ensure-default-folder", "btn-open-folder",
    "btn-copy-folder-path", "btn-pick-folder", "backup-files-list",
    "btn-keygen", "btn-export-key", "btn-import-trigger", "import-key-file",
    "pub-key", "btn-copy-pub", "priv-seed",
  ];
  for (const id of ids) map[id] = makeMockEl(id);
  map["visual-summary"].classList.add("hidden");
  map["key-id"].value = "yan-01";

  const timers = [];
  const doc = {
    readyState: "complete",
    getElementById(id) { return map[id] || null; },
    addEventListener() {},
  };
  const sb = {
    window: null,
    globalThis: null,
    document: doc,
    crypto: { getRandomValues(arr) { arr.set(crypto.randomBytes(arr.length)); return arr; } },
    setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; },
    TextEncoder, TextDecoder, Uint8Array, BigInt, Date, JSON, Object, Array, String, Number, Boolean, Math, Error, Set,
    btoa: (s) => Buffer.from(s, "binary").toString("base64"),
    atob: (s) => Buffer.from(s, "base64").toString("binary"),
    console,
  };
  sb.window = sb;
  sb.globalThis = sb;
  vm.createContext(sb);
  vm.runInContext(m[1], sb);

  const api = sb.MuseLatchOfflineApprover;
  const payload = { proposal_id: "p1", preview_hash: "h1" };
  const ch = {
    format: "muselatch-approval-receipt/v1",
    operation: "apply_proposal",
    target_payload: payload,
    target_hash: api.computeOperationHash("apply_proposal", payload),
    base_rev: 1,
    key_id: "yan-01",
  };
  map["challenge-in"].value = JSON.stringify(ch);
  map["btn-parse-ch"].dispatch("click");
  assert.strictEqual(map["visual-summary"].classList.contains("hidden"), false, "summary must be visible after parse");

  map["btn-clear-ch"].dispatch("click");
  assert.strictEqual(map["visual-summary"].classList.contains("fade-out"), true, "clear must add .fade-out to trigger fadeOutSoft");
  assert.ok(timers.length > 0, "clear fade-out must schedule hide timer");
  timers.shift().fn();
  assert.strictEqual(map["visual-summary"].classList.contains("fade-out"), false, "clear must remove .fade-out after timer");
  assert.strictEqual(map["visual-summary"].classList.contains("hidden"), true, "clear must hide summary after fade-out");
}

(async () => {
  testCssFixes();
  await testMainAppTabFadeOut();
  testApproverClearFadeOut();
  console.log("PASS: test_nero_ui_043_fixes.js (3/3 assertions passed)");
})();
