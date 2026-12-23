/**
 * MuseLatch Approver 0.4.6 — multi-key keyring tests.
 * All keys are fictional and generated fresh in this run.
 * Covers: legacy single-key migration, two named keys + switching,
 * duplicate key_id generation rejected without overwrite, importing a legacy
 * backup into the keyring, challenge key_id mismatch blocking (single+batch),
 * matching-key signing + signature verification, batch signing,
 * simulated Android bridge DOM flow, and no-bridge web flow.
 */
"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const nodeCrypto = require("crypto");

const htmlPath = path.resolve(
  __dirname,
  "../approver_android/app/src/main/assets/approver.html"
);
const html = fs.readFileSync(htmlPath, "utf8");
const m = html.match(/<script id="offline-approver-script">([\s\S]*?)<\/script>/);
assert.ok(m && m[1], "offline-approver-script block must exist");
const scriptSrc = m[1];

function baseSandbox(extra) {
  const sb = Object.assign(
    {
      console,
      Date,
      Math,
      JSON,
      TextEncoder,
      TextDecoder,
      Uint8Array,
      BigInt,
      Buffer,
      setTimeout,
      btoa: (s) => Buffer.from(s, "binary").toString("base64"),
      atob: (s) => Buffer.from(s, "base64").toString("binary"),
      crypto: nodeCrypto.webcrypto,
    },
    extra || {}
  );
  sb.globalThis = sb;
  sb.window = sb;
  vm.createContext(sb);
  vm.runInContext(scriptSrc, sb);
  return sb;
}

function loadCore() {
  return baseSandbox({ MUSELATCH_OFFLINE_APPROVER_NO_DOM: true }).MuseLatchOfflineApprover;
}

function makeChallenge(api, keyId, batch) {
  const items = [
    { proposal_id: "p_01", preview_hash: "h1", scope: "global", rule_key: "示例规则甲", raw_text: "虚构提议一。" },
    { proposal_id: "p_02", preview_hash: "h2", scope: "global", rule_key: "示例规则乙", raw_text: "虚构提议二。" },
  ];
  const operation = batch ? "apply_proposals_batch" : "apply_proposal";
  const target_payload = batch ? { items } : { proposal_id: "p_01", preview_hash: "h1" };
  return {
    format: "muselatch-approval-challenge/v1",
    operation,
    target_payload,
    target_hash: api.computeOperationHash(operation, target_payload),
    base_rev: 7,
    key_id: keyId,
  };
}

function verifyReceipt(api, pubB64, rcpt) {
  const { signature, ...unsigned } = rcpt;
  return api.ed25519Verify(
    pubB64,
    new TextEncoder().encode(api.canonicalJson(unsigned)),
    signature
  );
}

let passed = 0;
function ok(name) {
  passed += 1;
  console.log("  ok - " + name);
}

function coreTests(api) {
  console.log("[core keyring]");

  // 1. Legacy single-key migration keeps the exact key, nickname 一号
  const kp1 = api.generateKeypair();
  const legacy = {
    key_id: "demo-key-01",
    algorithm: "Ed25519",
    private_seed_b64: kp1.private_seed_b64,
    public_key_b64: kp1.public_key_b64,
  };
  const migrated = api.parseKeyringOrLegacy(JSON.stringify(legacy));
  assert.strictEqual(migrated.migrated, true);
  assert.strictEqual(migrated.source, "legacy");
  let ring = migrated.keyring;
  assert.strictEqual(ring.format, "muselatch-keyring/v1");
  assert.strictEqual(ring.keys.length, 1);
  assert.strictEqual(ring.keys[0].nickname, "一号");
  assert.strictEqual(ring.keys[0].private_seed_b64, kp1.private_seed_b64);
  assert.strictEqual(ring.active_key_id, "demo-key-01");
  const reparsed = api.parseKeyringOrLegacy(api.serializeKeyring(ring));
  assert.strictEqual(reparsed.migrated, false);
  assert.strictEqual(reparsed.keyring.keys[0].private_seed_b64, kp1.private_seed_b64);
  ok("legacy single-key migrates to keyring first key （一号）, seed preserved");

  // 2. Generate second named key, switch back and forth
  const gen2 = api.generateKeyInKeyring(ring, { nickname: "二号", key_id: "demo-key-02" });
  ring = gen2.keyring;
  assert.strictEqual(ring.keys.length, 2);
  assert.strictEqual(api.getActiveKey(ring).nickname, "二号");
  assert.strictEqual(api.findKey(ring, "demo-key-01").public_key_b64, kp1.public_key_b64);
  ring = api.switchActiveKey(ring, "demo-key-01").keyring;
  assert.strictEqual(api.getActiveKey(ring).nickname, "一号");
  ok("second key generated as 二号/demo-key-02, switching works, first key intact");

  // 3. Duplicate key_id generation rejected, no overwrite, input untouched
  const before = api.serializeKeyring(ring);
  assert.throws(
    () => api.generateKeyInKeyring(ring, { nickname: "冒充", key_id: "demo-key-01" }),
    /已存在于钥匙环，已拒绝生成，不会覆盖/
  );
  assert.strictEqual(api.serializeKeyring(ring), before);
  ok("duplicate key_id generation rejected without overwriting");

  // 4. Import legacy backup joins keyring; same key again switches;
  //    same key_id with different public key is rejected
  const kp3 = api.generateKeypair();
  const backup3 = {
    key_id: "demo-key-03",
    algorithm: "Ed25519",
    private_seed_b64: kp3.private_seed_b64,
    public_key_b64: kp3.public_key_b64,
  };
  const imp = api.importKeyIntoKeyring(ring, backup3, { nickname: "三号" });
  ring = imp.keyring;
  assert.strictEqual(imp.action, "added");
  assert.strictEqual(ring.keys.length, 3);
  assert.strictEqual(api.getActiveKey(ring).nickname, "三号");
  ring = api.switchActiveKey(ring, "demo-key-01").keyring;
  const impAgain = api.importKeyIntoKeyring(ring, JSON.stringify(backup3), {});
  assert.strictEqual(impAgain.action, "switched");
  assert.strictEqual(impAgain.keyring.keys.length, 3);
  assert.strictEqual(api.getActiveKey(impAgain.keyring).key_id, "demo-key-03");
  ring = impAgain.keyring;
  const kpEvil = api.generateKeypair();
  assert.throws(
    () =>
      api.importKeyIntoKeyring(ring, {
        key_id: "demo-key-03",
        algorithm: "Ed25519",
        private_seed_b64: kpEvil.private_seed_b64,
        public_key_b64: kpEvil.public_key_b64,
      }),
    /公钥不同，已拒绝导入，不会覆盖/
  );
  assert.strictEqual(api.findKey(ring, "demo-key-03").public_key_b64, kp3.public_key_b64);
  ok("legacy backup import joins keyring; identical re-import switches; conflicting key_id rejected");

  // 5. Per-key export is legacy-format JSON with key_id in the filename
  const doc2 = api.exportKeyDoc(ring, "demo-key-02");
  assert.deepStrictEqual(Object.keys(doc2).sort(), [
    "algorithm",
    "key_id",
    "private_seed_b64",
    "public_key_b64",
  ]);
  assert.strictEqual(api.exportKeyFilename(api.findKey(ring, "demo-key-02")), "muselatch-key-demo-key-02.json");
  const roundTrip = api.parseKeyringOrLegacy(JSON.stringify(doc2));
  assert.strictEqual(roundTrip.keyring.keys[0].public_key_b64, doc2.public_key_b64);
  ok("per-key export uses legacy single-key format + muselatch-key-<key_id>.json filename");

  // 6. Challenge key_id mismatch blocks signing (single + batch), matching key signs
  ring = api.switchActiveKey(ring, "demo-key-01").keyring;
  const ch2 = makeChallenge(api, "demo-key-02", false);
  const check = api.checkChallengeKey(ring, "demo-key-02");
  assert.strictEqual(check.blocked, true);
  assert.strictEqual(check.matching_key.nickname, "二号");
  assert.throws(() => api.signChallengeWithKeyring(ring, ch2, {}), /已阻止签发.*切换到「二号」/);
  const batch2 = makeChallenge(api, "demo-key-02", true);
  assert.throws(
    () => api.signChallengeWithKeyring(ring, batch2, { selectedProposalIds: ["p_01"] }),
    /已阻止签发/
  );
  assert.throws(
    () =>
      api.signChallenge({
        challenge: ch2,
        privateSeedB64: kp1.private_seed_b64,
        keyId: "demo-key-01",
      }),
    /不一致，已阻止签发/
  );
  ok("challenge key_id mismatch blocks single and batch signing");

  ring = api.switchActiveKey(ring, "demo-key-02").keyring;
  const rcpt = api.signChallengeWithKeyring(ring, ch2, { ttlSeconds: 300 });
  assert.strictEqual(rcpt.key_id, "demo-key-02");
  assert.strictEqual(verifyReceipt(api, api.findKey(ring, "demo-key-02").public_key_b64, rcpt), true);
  ok("after switching to matching key, receipt signs and verifies");

  // 7. Batch signing with subset selection
  const batchRcpt = api.signChallengeWithKeyring(ring, batch2, {
    selectedProposalIds: ["p_02"],
    ttlSeconds: 300,
  });
  assert.deepStrictEqual(batchRcpt.selected_proposal_ids, ["p_02"]);
  assert.strictEqual(
    batchRcpt.target_hash,
    api.computeOperationHash("apply_proposals_batch", {
      items: [batch2.target_payload.items[1]],
    })
  );
  assert.strictEqual(
    verifyReceipt(api, api.findKey(ring, "demo-key-02").public_key_b64, batchRcpt),
    true
  );
  ok("batch signing keeps only checked items and verifies");

  // 8. Whole-keyring import merges atomically; conflict rejects everything
  const other = api.generateKeyInKeyring(api.emptyKeyring(), {
    nickname: "四号",
    key_id: "demo-key-04",
  }).keyring;
  const merged = api.importKeyIntoKeyring(ring, api.serializeKeyring(other), {});
  assert.strictEqual(merged.action, "merged");
  assert.strictEqual(merged.keyring.keys.length, 4);
  const conflictRing = {
    format: "muselatch-keyring/v1",
    active_key_id: "demo-key-01",
    keys: [
      {
        nickname: "冲突",
        key_id: "demo-key-01",
        algorithm: "Ed25519",
        private_seed_b64: kpEvil.private_seed_b64,
        public_key_b64: kpEvil.public_key_b64,
      },
    ],
  };
  assert.throws(() => api.importKeyIntoKeyring(ring, conflictRing, {}), /公钥不同/);
  assert.strictEqual(ring.keys.length, 3);
  ok("keyring import merges; conflicting keyring import rejected atomically");
}

// ---------- Simulated DOM ----------
function makeEl(id) {
  const listeners = {};
  const classes = new Set();
  return {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    className: "",
    disabled: false,
    open: false,
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
      toggle: (c, force) => {
        if (force === undefined) classes.has(c) ? classes.delete(c) : classes.add(c);
        else force ? classes.add(c) : classes.delete(c);
      },
    },
    addEventListener: (ev, fn) => {
      (listeners[ev] = listeners[ev] || []).push(fn);
    },
    click: () => {
      for (const fn of listeners.click || []) fn({});
    },
    dispatch: (ev, payload) => {
      for (const fn of listeners[ev] || []) fn(payload || {});
    },
    focus: () => {},
    select: () => {},
    querySelectorAll: () => [],
    closest: () => null,
    getAttribute: () => null,
  };
}

const IDS = [
  "msg-box", "key-status-pill", "drawer-key-label", "key-nickname", "key-id",
  "ttl-sec", "app-storage-bar", "app-backup-panel", "backup-mode-badge",
  "backup-folder-path", "btn-ensure-default-folder", "btn-open-folder",
  "btn-copy-folder-path", "btn-pick-folder", "backup-files-list",
  "keyring-list", "btn-keygen", "btn-export-key", "btn-import-trigger",
  "import-key-file", "pub-key", "btn-copy-pub", "priv-seed", "challenge-in",
  "btn-paste-ch", "btn-clear-ch", "btn-parse-ch", "btn-sign-ch",
  "visual-summary", "receipt-out", "btn-copy-rcpt", "btn-download-rcpt",
  "key-drawer", "batch-selected-count", "batch-items-list", "btn-batch-all",
  "btn-batch-none", "btn-switch-challenge-key",
];

function loadDom(extra) {
  const map = {};
  for (const id of IDS) map[id] = makeEl(id);
  map["ttl-sec"].value = "300";
  const created = [];
  const doc = {
    readyState: "complete",
    getElementById: (id) => map[id] || null,
    createElement: () => {
      const a = { href: "", download: "", click() { this.clicked = true; } };
      created.push(a);
      return a;
    },
  };
  const sb = baseSandbox(
    Object.assign(
      {
        document: doc,
        navigator: { clipboard: { writeText: async () => {}, readText: async () => "" } },
      },
      extra || {}
    )
  );
  return { sb, map, created };
}

function androidDomTests(api) {
  console.log("[android bridge DOM]");
  const kp1 = api.generateKeypair();
  let privateSaved = JSON.stringify({
    key_id: "demo-key-01",
    algorithm: "Ed25519",
    private_seed_b64: kp1.private_seed_b64,
    public_key_b64: kp1.public_key_b64,
  });
  const backups = [];
  let clipboardText = "";
  const bridge = {
    getStorageInfo() {
      return JSON.stringify({
        platform: "android_app",
        app_version: "0.4.6",
        has_private_key: Boolean(privateSaved),
        backup_mode: "media_store_default",
        backup_folder_path: "内部存储/Documents/MuseLatchKeys/",
        backup_files: backups.map((b) => ({
          name: b.name,
          size_bytes: b.content.length,
          modified_ms: b.modified_ms,
          uri: b.uri,
        })),
      });
    },
    ensureDefaultBackupFolder: () =>
      JSON.stringify({ ok: true, folder_path: "内部存储/Documents/MuseLatchKeys/", backup_files: [] }),
    openBackupFolder: () =>
      JSON.stringify({ ok: true, folder_path: "内部存储/Documents/MuseLatchKeys/" }),
    saveKeyToPrivate(jsonStr) {
      privateSaved = jsonStr;
      return JSON.stringify({ ok: true });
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
        folder_path: "内部存储/Documents/MuseLatchKeys/",
        filename,
        uri,
      });
    },
    importBackupByUri(uri) {
      const found = backups.find((b) => b.uri === uri);
      return JSON.stringify(
        found ? { ok: true, content: found.content } : { ok: false, message: "not found" }
      );
    },
    pickBackupFolder() {},
    importKeyFile() {},
    copyToClipboard(_label, text) {
      clipboardText = text;
      return JSON.stringify({ ok: true });
    },
    readFromClipboard: () => JSON.stringify({ ok: true, text: clipboardText }),
  };

  const { sb, map } = loadDom({ AndroidApproverBridge: bridge });
  const savedRing = () => JSON.parse(privateSaved);

  // Startup migration: legacy file rewritten as keyring, pill shows 一号
  assert.strictEqual(savedRing().format, "muselatch-keyring/v1");
  assert.strictEqual(savedRing().keys[0].nickname, "一号");
  assert.strictEqual(savedRing().keys[0].private_seed_b64, kp1.private_seed_b64);
  assert.ok(map["key-status-pill"].textContent.includes("一号"));
  assert.ok(map["key-status-pill"].textContent.includes("demo-key-01"));
  assert.ok(map["keyring-list"].innerHTML.includes("当前钥匙"));
  ok("startup migrates legacy key, pill + list show current 一号/demo-key-01");

  // Generate 二号
  map["key-nickname"].value = "二号";
  map["key-id"].value = "demo-key-02";
  map["btn-keygen"].click();
  assert.strictEqual(savedRing().keys.length, 2);
  assert.strictEqual(savedRing().active_key_id, "demo-key-02");
  assert.ok(map["key-status-pill"].textContent.includes("二号"));
  const pub2 = savedRing().keys.find((k) => k.key_id === "demo-key-02").public_key_b64;
  ok("generate 二号 via UI, keyring persisted with 2 keys");

  // Generate again without changing fields -> duplicate rejected, nothing overwritten
  map["btn-keygen"].click();
  assert.ok(map["msg-box"].textContent.includes("已存在"));
  assert.strictEqual(savedRing().keys.length, 2);
  assert.strictEqual(
    savedRing().keys.find((k) => k.key_id === "demo-key-02").public_key_b64,
    pub2
  );
  ok("duplicate key_id generation via UI rejected, existing key untouched");

  // Switch back to 一号 via list, export 二号 individually + export current
  map["keyring-list"].dispatch("click", {
    target: { getAttribute: (k) => (k === "data-switch-key" ? "demo-key-01" : null) },
  });
  assert.strictEqual(savedRing().active_key_id, "demo-key-01");
  assert.ok(map["key-status-pill"].textContent.includes("一号"));
  map["keyring-list"].dispatch("click", {
    target: { getAttribute: (k) => (k === "data-export-key" ? "demo-key-02" : null) },
  });
  assert.strictEqual(backups[0].name, "muselatch-key-demo-key-02.json");
  const exported2 = JSON.parse(backups[0].content);
  assert.strictEqual(exported2.key_id, "demo-key-02");
  assert.strictEqual(exported2.nickname, undefined);
  map["btn-export-key"].click();
  assert.strictEqual(backups[0].name, "muselatch-key-demo-key-01.json");
  ok("list switching works; per-key and current-key export filenames carry key_id");

  // Import legacy backup as 三号; conflicting import rejected
  const kp3 = api.generateKeypair();
  map["key-nickname"].value = "三号";
  sb.onNativeKeyImported({
    ok: true,
    content: JSON.stringify({
      key_id: "demo-key-03",
      algorithm: "Ed25519",
      private_seed_b64: kp3.private_seed_b64,
      public_key_b64: kp3.public_key_b64,
    }),
  });
  assert.strictEqual(savedRing().keys.length, 3);
  assert.strictEqual(savedRing().active_key_id, "demo-key-03");
  assert.strictEqual(
    savedRing().keys.find((k) => k.key_id === "demo-key-03").nickname,
    "三号"
  );
  const kpEvil = api.generateKeypair();
  sb.onNativeKeyImported({
    ok: true,
    content: JSON.stringify({
      key_id: "demo-key-03",
      algorithm: "Ed25519",
      private_seed_b64: kpEvil.private_seed_b64,
      public_key_b64: kpEvil.public_key_b64,
    }),
  });
  assert.ok(map["msg-box"].textContent.includes("公钥不同"));
  assert.strictEqual(savedRing().keys.length, 3);
  assert.strictEqual(
    savedRing().keys.find((k) => k.key_id === "demo-key-03").public_key_b64,
    kp3.public_key_b64
  );
  ok("import legacy backup joins keyring as 三号; conflicting import rejected");

  // Challenge for 二号 while current is 三号: red warning, sign blocked,
  // one-click switch, then sign succeeds and verifies
  map["challenge-in"].value = JSON.stringify(makeChallenge(api, "demo-key-02", false));
  map["btn-parse-ch"].click();
  assert.ok(map["visual-summary"].innerHTML.includes("已阻止签发"));
  assert.ok(map["visual-summary"].innerHTML.includes("一键切换到「二号」"));
  assert.strictEqual(map["btn-sign-ch"].disabled, true);
  map["receipt-out"].value = "";
  map["btn-sign-ch"].click(); // even if clicked, handler must refuse
  assert.strictEqual(map["receipt-out"].value, "");
  assert.ok(map["msg-box"].textContent.includes("已阻止签发"));
  map["btn-switch-challenge-key"].click();
  assert.strictEqual(savedRing().active_key_id, "demo-key-02");
  assert.strictEqual(map["btn-sign-ch"].disabled, false);
  map["btn-sign-ch"].click();
  const rcpt = JSON.parse(map["receipt-out"].value);
  assert.strictEqual(rcpt.key_id, "demo-key-02");
  assert.strictEqual(verifyReceipt(api, pub2, rcpt), true);
  ok("mismatch warns + blocks, one-click switch to 二号, then signing verifies");

  // Batch challenge mismatch also blocks; switch then batch-sign
  map["keyring-list"].dispatch("click", {
    target: { getAttribute: (k) => (k === "data-switch-key" ? "demo-key-01" : null) },
  });
  map["challenge-in"].value = JSON.stringify(makeChallenge(api, "demo-key-02", true));
  map["btn-parse-ch"].click();
  assert.strictEqual(map["btn-sign-ch"].disabled, true);
  map["receipt-out"].value = "";
  map["btn-sign-ch"].click();
  assert.strictEqual(map["receipt-out"].value, "");
  map["btn-switch-challenge-key"].click();
  assert.strictEqual(map["btn-sign-ch"].disabled, false);
  map["btn-sign-ch"].click();
  const batchRcpt = JSON.parse(map["receipt-out"].value);
  assert.deepStrictEqual(batchRcpt.selected_proposal_ids, ["p_01", "p_02"]);
  assert.strictEqual(verifyReceipt(api, pub2, batchRcpt), true);
  ok("batch challenge mismatch blocks; after switch batch signing verifies");

  // Direct import from backup list switches to existing key
  const uri1 = backups.find((b) => b.name === "muselatch-key-demo-key-01.json").uri;
  map["backup-files-list"].dispatch("click", {
    target: { getAttribute: (k) => (k === "data-import-uri" ? uri1 : null) },
  });
  assert.strictEqual(savedRing().active_key_id, "demo-key-01");
  assert.strictEqual(savedRing().keys.length, 3);
  ok("backup-list import of existing key switches to it without duplicating");
}

function webDomTests(api) {
  console.log("[web, no Android bridge]");
  let lastBlob = null;
  class FakeBlob {
    constructor(parts) {
      this.parts = parts;
      lastBlob = this;
    }
  }
  class FakeFileReader {
    readAsText(file) {
      this.result = file.content;
      this.onload();
    }
  }
  const { map, created } = loadDom({
    Blob: FakeBlob,
    URL: { createObjectURL: () => "blob:mock" },
    FileReader: FakeFileReader,
  });
  assert.ok(map["msg-box"].textContent.includes("网页模式"));

  map["key-nickname"].value = "一号";
  map["key-id"].value = "demo-web-01";
  map["btn-keygen"].click();
  assert.ok(map["key-status-pill"].textContent.includes("一号"));
  map["key-nickname"].value = "二号";
  map["key-id"].value = "demo-web-02";
  map["btn-keygen"].click();
  assert.ok(map["key-status-pill"].textContent.includes("二号"));
  assert.ok(map["keyring-list"].innerHTML.includes("demo-web-01"));
  ok("web mode generates two named keys in memory without bridge errors");

  map["btn-export-key"].click();
  assert.strictEqual(created[created.length - 1].download, "muselatch-key-demo-web-02.json");
  assert.strictEqual(JSON.parse(lastBlob.parts[0]).key_id, "demo-web-02");
  ok("web export downloads legacy-format backup file");

  const kp3 = api.generateKeypair();
  map["key-nickname"].value = "三号";
  map["import-key-file"].dispatch("change", {
    target: {
      files: [
        {
          content: JSON.stringify({
            key_id: "demo-web-03",
            algorithm: "Ed25519",
            private_seed_b64: kp3.private_seed_b64,
            public_key_b64: kp3.public_key_b64,
          }),
        },
      ],
      value: "x",
    },
  });
  assert.ok(map["key-status-pill"].textContent.includes("三号"));
  ok("web import file joins keyring as 三号");

  map["challenge-in"].value = JSON.stringify(makeChallenge(api, "demo-web-01", false));
  map["btn-parse-ch"].click();
  assert.strictEqual(map["btn-sign-ch"].disabled, true);
  map["btn-switch-challenge-key"].click();
  assert.ok(map["key-status-pill"].textContent.includes("一号"));
  map["btn-sign-ch"].click();
  const rcpt = JSON.parse(map["receipt-out"].value);
  assert.strictEqual(rcpt.key_id, "demo-web-01");
  ok("web mismatch blocks, one-click switch, signing works");
}

function staticChecks() {
  console.log("[static UI]");
  assert.ok(html.includes("ambient-bubbles") && html.includes('class="b5"'), "floating bubbles kept");
  assert.ok(html.includes("backdrop-filter: blur("), "glassmorphism kept");
  assert.ok(html.includes("@keyframes bubbleFloat") && html.includes("@keyframes fadeInUp"), "animations kept");
  assert.ok(html.includes("@media (max-width: 640px)"), "mobile rules kept");
  assert.ok(html.includes('id="keyring-list"') && html.includes('id="key-nickname"'), "keyring UI present");
  assert.ok(html.includes("0.4.6"), "version label 0.4.6");
  ok("glass/bubbles/animations/mobile CSS retained, keyring UI present");
}

const api = loadCore();
coreTests(api);
androidDomTests(api);
webDomTests(api);
staticChecks();
console.log("PASS: test_keyring_046.js (" + passed + " groups passed)");
