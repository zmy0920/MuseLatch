"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const crypto = require("crypto");

function loadOfflineApprover() {
  const htmlPath = path.join(__dirname, "..", "offline_approver", "MuseLatch-Offline-Approver.html");
  const html = fs.readFileSync(htmlPath, "utf8");
  const m = html.match(/<script id="offline-approver-script">([\s\S]*?)<\/script>/);
  assert.ok(m && m[1], "offline-approver-script block must exist");
  const sb = {
    globalThis: null,
    window: null,
    MUSELATCH_OFFLINE_APPROVER_NO_DOM: true,
    crypto: {
      getRandomValues(arr) {
        arr.set(crypto.randomBytes(arr.length));
        return arr;
      },
    },
    TextEncoder,
    TextDecoder,
    Uint8Array,
    BigInt,
    Date,
    JSON,
    Object,
    Array,
    String,
    Number,
    Boolean,
    Math,
    Error,
    Set,
    btoa: (s) => Buffer.from(s, "binary").toString("base64"),
    atob: (s) => Buffer.from(s, "base64").toString("binary"),
    console,
  };
  sb.globalThis = sb;
  sb.window = sb;
  vm.createContext(sb);
  vm.runInContext(m[1], sb);
  return { api: sb.MuseLatchOfflineApprover, html };
}

function run() {
  const { api, html } = loadOfflineApprover();
  const kp = api.generateKeypair();

  const items = [
    { proposal_id: "p_01", preview_hash: "h1", scope: "global", rule_key: "回答风格", raw_text: "保持简洁。" },
    { proposal_id: "p_02", preview_hash: "h2", scope: "global", rule_key: "书单格式", raw_text: "每本书不超过 60 字。" },
    { proposal_id: "p_03", preview_hash: "h3", scope: "global", rule_key: "提醒规则", raw_text: "不回复时持续提醒。" },
  ];
  const challenge = {
    format: "muselatch-approval-receipt/v1",
    operation: "apply_proposals_batch",
    target_payload: { items },
    target_hash: api.computeOperationHash("apply_proposals_batch", { items }),
    base_rev: 3,
    key_id: "example-device-ed25519-01",
  };

  // [1/4] Parse batch challenge & expose verbatim raw_text for each item
  const parsed = api.parseChallengeSummary(challenge);
  assert.strictEqual(parsed.is_batch, true);
  assert.strictEqual(parsed.batch_items.length, 3);
  assert.strictEqual(parsed.batch_items[1].raw_text, "每本书不超过 60 字。");

  // [2/4] Uncheck middle item -> sign remaining 2 without affecting them
  const kept = [items[0], items[2]];
  const rcpt = api.signChallenge({
    privateSeedB64: kp.private_seed_b64,
    keyId: "example-device-ed25519-01",
    challenge,
    selectedProposalIds: ["p_01", "p_03"],
    ttlSeconds: 300,
  });
  assert.deepStrictEqual(rcpt.selected_proposal_ids, ["p_01", "p_03"]);
  assert.strictEqual(rcpt.base_rev, 3);
  assert.strictEqual(
    rcpt.target_hash,
    api.computeOperationHash("apply_proposals_batch", { items: kept }),
    "target_hash must match only checked items"
  );
  const { signature, ...unsigned } = rcpt;
  assert.strictEqual(
    api.ed25519Verify(kp.public_key_b64, new TextEncoder().encode(api.canonicalJson(unsigned)), signature),
    true,
    "batch receipt signature must verify"
  );

  // [3/4] Unchecking all items throws clear error
  assert.throws(
    () =>
      api.signChallenge({
        privateSeedB64: kp.private_seed_b64,
        keyId: "example-device-ed25519-01",
        challenge,
        selectedProposalIds: [],
      }),
    /至少需要勾选 1 条/
  );

  // [4/4] Single-page UI + collapsible key drawer + glassmorphism / floating bubbles / animations / mobile
  assert.ok(html.includes('id="key-drawer"') && html.includes("<details"), "key section must be collapsible");
  assert.ok(html.includes("ambient-bubbles") && html.includes('class="b5"'), "must include 5 floating ambient bubbles");
  assert.ok(html.includes("backdrop-filter: blur("), "must include glassmorphism blur");
  assert.ok(html.includes("@keyframes bubbleFloat") && html.includes("@keyframes fadeInUp"), "must include float & fade animations");
  assert.ok(html.includes("prefers-reduced-motion: reduce"), "must respect reduced motion preference");
  assert.ok(html.includes("@media (max-width: 640px)"), "must include mobile responsive rules");

  console.log("PASS: test_offline_approver_043.js (4/4 assertions passed)");
}

run();
