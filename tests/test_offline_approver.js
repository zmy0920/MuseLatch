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
        const buf = crypto.randomBytes(arr.length);
        arr.set(buf);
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
    btoa: (s) => Buffer.from(s, "binary").toString("base64"),
    atob: (s) => Buffer.from(s, "base64").toString("binary"),
    console,
  };
  sb.globalThis = sb;
  sb.window = sb;
  vm.createContext(sb);
  vm.runInContext(m[1], sb);
  assert.ok(sb.MuseLatchOfflineApprover, "window.MuseLatchOfflineApprover must be exported");
  return sb.MuseLatchOfflineApprover;
}

function run() {
  const api = loadOfflineApprover();

  // [1/4] Key generation & deterministic public key derivation
  const kp = api.generateKeypair();
  assert.ok(kp.private_seed_b64 && kp.public_key_b64, "keygen must produce private_seed_b64 and public_key_b64");
  const derivedPub = api.publicKeyFromPrivate(kp.private_seed_b64);
  assert.strictEqual(derivedPub, kp.public_key_b64, "derived public key must match generated public key");

  // [2/4] Visual Challenge parsing & target_hash tamper rejection
  const payload = {
    proposal_id: "prop_demo_1",
    scope: "p:books",
    rule_key: "书单格式",
    raw_text: "每本书不超过 60 字。",
    preview_hash: "abc123",
  };
  const validChallenge = {
    format: "muselatch-approval-receipt/v1",
    operation: "apply_proposal",
    target_payload: payload,
    target_hash: api.computeOperationHash("apply_proposal", payload),
    base_rev: 5,
    key_id: "yan-phone-01",
  };
  const parsed = api.parseChallengeSummary(validChallenge);
  assert.strictEqual(parsed.challenge.operation, "apply_proposal");
  assert.strictEqual(parsed.base_rev, 5);
  assert.strictEqual(parsed.op_label, "批准待决提议正式生效");
  assert.ok(parsed.target_summary.includes("每本书不超过 60 字"));

  const tamperedChallenge = { ...validChallenge, target_hash: "sha256:" + "0".repeat(64) };
  assert.throws(
    () => api.parseChallengeSummary(tamperedChallenge),
    /篡改|不一致/,
    "tampered target_hash in Challenge must be rejected before signing"
  );

  // [3/4] Sign approval receipt & local Ed25519 self-verification
  const rcpt = api.signChallenge({
    privateSeedB64: kp.private_seed_b64,
    keyId: "yan-phone-01",
    challenge: validChallenge,
    ttlSeconds: 300,
  });
  assert.strictEqual(rcpt.format, "muselatch-approval-receipt/v1");
  assert.strictEqual(rcpt.key_id, "yan-phone-01");
  assert.strictEqual(rcpt.base_rev, 5);
  assert.ok(rcpt.receipt_id && rcpt.signature, "receipt must include receipt_id and signature");
  const { signature, ...unsigned } = rcpt;
  const msgBytes = new TextEncoder().encode(api.canonicalJson(unsigned));
  assert.strictEqual(
    api.ed25519Verify(kp.public_key_b64, msgBytes, signature),
    true,
    "locally signed receipt must pass Ed25519 verification"
  );

  // [4/4] Tampered receipt content must fail Ed25519 verification
  const tamperedUnsigned = { ...unsigned, base_rev: 6 };
  const tamperedBytes = new TextEncoder().encode(api.canonicalJson(tamperedUnsigned));
  assert.strictEqual(
    api.ed25519Verify(kp.public_key_b64, tamperedBytes, signature),
    false,
    "tampered receipt base_rev must fail Ed25519 signature check"
  );

  console.log("OFFLINE_APPROVER_JS_TESTS_OK (4/4)");
}

run();
