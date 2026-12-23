/**
 * MuseLatch Approver Android 0.3.1 — Simulated-DOM + AndroidApproverBridge tests
 * covering auto-created Documents/MuseLatchKeys folder, path display, open folder,
 * copy path, direct export, and direct import from in-app backup file list.
 */
"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const approverHtmlPath = path.resolve(
  __dirname,
  "../../muselatch-approver-android-0.3.1/app/src/main/assets/approver.html"
);
const html = fs.readFileSync(approverHtmlPath, "utf8");
const m = html.match(/<script id="offline-approver-script">([\s\S]*?)<\/script>/);
if (!m) throw new Error("Cannot locate offline-approver-script");
const scriptSrc = m[1];

function makeEl(id) {
  const listeners = {};
  const classes = new Set();
  return {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    className: "",
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
    },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    click: () => { for (const fn of listeners.click || []) fn({}); },
    dispatch: (ev, payload) => { for (const fn of listeners[ev] || []) fn(payload || {}); },
    focus: () => {},
    select: () => {},
  };
}

async function run() {
  const ids = [
    "msg-box", "key-id", "ttl-sec", "app-storage-bar", "app-backup-panel",
    "backup-mode-badge", "backup-folder-path", "btn-ensure-default-folder",
    "btn-open-folder", "btn-copy-folder-path", "btn-pick-folder", "backup-files-list",
    "btn-keygen", "btn-export-key", "btn-import-trigger", "import-key-file",
    "pub-key", "btn-copy-pub", "priv-seed", "challenge-in", "btn-paste-ch",
    "btn-clear-ch", "btn-parse-ch", "btn-sign-ch", "visual-summary",
    "receipt-out", "btn-copy-rcpt", "btn-download-rcpt",
  ];
  const map = {};
  for (const id of ids) map[id] = makeEl(id);
  map["key-id"].value = "yan-phone-031";
  map["ttl-sec"].value = "300";

  let privateSaved = null;
  let clipboardText = "";
  let openFolderCalls = 0;
  let ensureFolderCalls = 0;
  const backups = [];

  const mockBridge = {
    getStorageInfo() {
      return JSON.stringify({
        platform: "android_app",
        app_version: "0.3.1",
        has_private_key: Boolean(privateSaved),
        private_dir_label: "App 私有加密隔离目录",
        backup_mode: "media_store_default",
        backup_folder_label: "内部存储/Documents/MuseLatchKeys/",
        backup_folder_path: "内部存储/Documents/MuseLatchKeys/",
        backup_files: backups.map((b) => ({
          name: b.name,
          size_bytes: b.content.length,
          modified_ms: b.modified_ms,
          uri: b.uri,
        })),
      });
    },
    ensureDefaultBackupFolder() {
      ensureFolderCalls += 1;
      return JSON.stringify({
        ok: true,
        backup_mode: "media_store_default",
        folder_path: "内部存储/Documents/MuseLatchKeys/",
        backup_files: backups,
      });
    },
    openBackupFolder() {
      openFolderCalls += 1;
      return JSON.stringify({
        ok: true,
        folder_path: "内部存储/Documents/MuseLatchKeys/",
      });
    },
    saveKeyToPrivate(jsonStr) {
      privateSaved = jsonStr;
      return JSON.stringify({ ok: true, path_label: "App 私有目录/keys/active_key.json" });
    },
    loadKeyFromPrivate() {
      if (!privateSaved) return JSON.stringify({ ok: false, not_found: true });
      return JSON.stringify({ ok: true, content: privateSaved });
    },
    exportKeyToBackupFolder(filename, jsonStr) {
      const uri = "content://media/external/file/" + (backups.length + 100);
      backups.unshift({ name: filename, content: jsonStr, modified_ms: Date.now(), uri });
      return JSON.stringify({
        ok: true,
        backup_mode: "media_store_default",
        folder_name: "Documents/MuseLatchKeys",
        folder_path: "内部存储/Documents/MuseLatchKeys/",
        filename,
        uri,
      });
    },
    importBackupByUri(uri) {
      const found = backups.find((b) => b.uri === uri);
      if (!found) return JSON.stringify({ ok: false, message: "not found" });
      return JSON.stringify({ ok: true, content: found.content });
    },
    pickBackupFolder() {},
    importKeyFile() {},
    copyToClipboard(_label, text) {
      clipboardText = text;
      return JSON.stringify({ ok: true });
    },
    readFromClipboard() {
      return JSON.stringify({ ok: true, text: clipboardText });
    },
  };

  const doc = {
    readyState: "complete",
    getElementById: (id) => map[id] || null,
    createElement: () => ({ click: () => {} }),
  };

  const sandbox = {
    console,
    Date,
    Math,
    JSON,
    TextEncoder,
    TextDecoder,
    Uint8Array,
    BigInt,
    Buffer,
    btoa: (s) => Buffer.from(s, "binary").toString("base64"),
    atob: (s) => Buffer.from(s, "base64").toString("binary"),
    crypto: require("crypto").webcrypto,
    document: doc,
    AndroidApproverBridge: mockBridge,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(scriptSrc, sandbox);

  // 1. Startup displays backup folder path & default badge
  assert.strictEqual(map["backup-folder-path"].textContent, "内部存储/Documents/MuseLatchKeys/");
  assert.strictEqual(map["backup-mode-badge"].textContent, "App 自动默认目录");

  // 2. Ensure default folder button
  map["btn-ensure-default-folder"].click();
  assert.strictEqual(ensureFolderCalls, 1);
  assert.ok(map["msg-box"].textContent.includes("内部存储/Documents/MuseLatchKeys/"));

  // 3. Copy folder path button
  map["btn-copy-folder-path"].click();
  assert.strictEqual(clipboardText, "内部存储/Documents/MuseLatchKeys/");

  // 4. Open backup folder button
  map["btn-open-folder"].click();
  assert.strictEqual(openFolderCalls, 1);
  assert.ok(map["msg-box"].textContent.includes("已在系统文件管理器打开备份文件夹"));

  // 5. Keygen + export writes directly to Documents/MuseLatchKeys/ and updates in-app backup list
  map["btn-keygen"].click();
  assert.ok(privateSaved && privateSaved.includes("private_seed_b64"));
  const originalPub = map["pub-key"].value;
  map["btn-export-key"].click();
  assert.strictEqual(backups.length, 1);
  assert.ok(map["backup-files-list"].innerHTML.includes("yan-phone-031-PRIVATE-KEEP-SAFE.json"));
  assert.ok(map["backup-files-list"].innerHTML.includes(backups[0].uri));

  // 6. Direct import from in-app backup file list restores exact keypair
  map["priv-seed"].value = "";
  map["pub-key"].value = "";
  map["backup-files-list"].dispatch("click", {
    target: { getAttribute: (k) => (k === "data-import-uri" ? backups[0].uri : null) },
  });
  assert.strictEqual(map["pub-key"].value, originalPub);
  assert.ok(map["msg-box"].textContent.includes("已成功导入私钥"));

  console.log("PASS: test_approver_android_031.js (6/6 assertions passed)");
}

run().catch((err) => {
  console.error("FAIL:", err);
  process.exit(1);
});
