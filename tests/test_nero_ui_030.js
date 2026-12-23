"use strict";

/**
 * MuseLatch 0.3.0-rc1 — Joint simulated-DOM regression tests for:
 *   1. Cross-version mixed display prevention (nero_readonly.html + nero_adapter.js)
 *   2. Fast scope switch race prevention (monotonic reqToken)
 *   3. Reliable page auto-boot & tab click event binding (rules / inbox / history)
 *   4. Draft isolation across project/scope switching (切项目草稿不串)
 *   5. Dual-entry inbox, verbatim space proposal + readback, withdraw, and AUTH_REQUIRED rollback
 */

const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");

const adapterMod = require("../muse_adapter/nero_adapter.js");
const { createNeroReadOnlyAdapter } = adapterMod;

const rootDir = path.resolve(__dirname, "..");
const roHtml = fs.readFileSync(path.join(rootDir, "muse_adapter", "nero_readonly.html"), "utf-8");
const appHtml = fs.readFileSync(path.join(rootDir, "muse_adapter", "nero_app.html"), "utf-8");

function extractScript(html, id) {
  const re = new RegExp(`<script id="${id}">([\\s\\S]*?)<\\/script>`);
  const m = html.match(re);
  assert.ok(m && m[1], `缺少 <script id="${id}">`);
  return m[1];
}

function makeMockNode(id) {
  const classes = new Set();
  return {
    id,
    textContent: "",
    innerHTML: "",
    className: "",
    value: "",
    listeners: {},
    attrs: {},
    classList: {
      toggle(c, force) {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c);
          else classes.add(c);
        } else if (force) classes.add(c);
        else classes.delete(c);
      },
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      contains(c) { return classes.has(c); },
    },
    getAttribute(k) { return this.attrs[k] ?? null; },
    addEventListener(ev, fn) { this.listeners[ev] = fn; },
    click(target) {
      if (this.listeners.click) this.listeners.click({ target: target || this });
    },
  };
}

function createMockDoc(ids) {
  const nodes = {};
  for (const id of ids) nodes[id] = makeMockNode(id);
  const tabBtns = ["rules", "inbox", "proposals", "history"].map((t) => {
    const n = makeMockNode("tab_" + t);
    n.attrs["data-tab"] = t;
    return n;
  });
  if (nodes["tab-bar"]) {
    nodes["tab-bar"].querySelectorAll = () => tabBtns;
  }
  return {
    readyState: "complete",
    nodes,
    tabBtns,
    getElementById(id) { return nodes[id] || null; },
  };
}

function runPy(dbPath, args) {
  return execFileSync("python3", ["-B", path.join(rootDir, "muselatch_cli.py"), "--db", dbPath, ...args], {
    encoding: "utf-8",
  });
}

async function main() {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "muselatch_ui_030_"));
  try {
    const dbPath = path.join(tmpDir, "drill.db");
    const snapPath = path.join(tmpDir, "snap.json");
    runPy(dbPath, ["init", "--drill", "--seed", path.join(rootDir, "fixtures", "seed_data.json")]);
    runPy(dbPath, ["export", "--at", "2031-04-01T10:00:00+08:00", "--out", snapPath]);
    const snap1 = JSON.parse(fs.readFileSync(snapPath, "utf-8"));
    const snap2 = JSON.parse(JSON.stringify(snap1));
    snap2.ledger_rev = snap1.ledger_rev + 1;
    snap2.export_seq = snap1.export_seq + 1;
    snap2.nero_state.rev = snap2.ledger_rev;
    snap2.nero_state.export_seq = snap2.export_seq;
    for (const k of Object.keys(snap2.effective_by_chat)) {
      snap2.effective_by_chat[k].ledger_rev = snap2.ledger_rev;
    }

    // 1. Cross-version mixed display prevention (read() gets rev N, effective() gets rev N+1 -> rejected, never mixed!)
    const roDoc1 = createMockDoc([
      "readonly-badge", "meta-rev", "meta-seq", "meta-snapshot-at", "btn-refresh",
      "readonly-notice", "stale-banner", "boundary-banner", "side-nav", "scope-title",
      "scope-subtitle", "search-input", "content-area", "tab-bar",
    ]);
    const roSb = {
      globalThis: null, document: roDoc1, createNeroReadOnlyAdapter, MUSELATCH_AUTO_BOOT: false,
      Date, console, JSON, Number, String, Boolean, Array, Set, Object,
    };
    roSb.globalThis = roSb;
    vm.createContext(roSb);
    vm.runInContext(extractScript(roHtml, "nero-readonly-app"), roSb);

    const mismatchedAdapter = {
      async read() { return createNeroReadOnlyAdapter(async () => snap1).read(); },
      async effective(cid) { return createNeroReadOnlyAdapter(async () => snap2).effective(cid); },
    };
    const roCtrlMismatch = roSb.MuseLatchReadOnlyUI.createReadOnlyController({ document: roDoc1, adapter: mismatchedAdapter });
    const mmRes = await roCtrlMismatch.refresh();
    assert.equal(mmRes.ok, false, "跨版本 rev/seq 不一致时绝不可混显，必须报错阻止");
    assert.equal(mmRes.error.code, "VERSION_MISMATCH");

    // 2. Fast scope switch race condition: slow request for chat a MUST NOT overwrite fast switch to chat b!
    const racingAdapter = {
      async readBundle(cid) {
        const delay = cid === "a" ? 70 : 5;
        await new Promise((r) => setTimeout(r, delay));
        return createNeroReadOnlyAdapter(async () => snap1).readBundle(cid);
      },
    };
    const roCtrlRace = roSb.MuseLatchReadOnlyUI.createReadOnlyController({ document: roDoc1, adapter: racingAdapter });
    await roCtrlRace.refresh();
    const pSlowA = roCtrlRace.selectScope("c:a:1");
    const pFastB = roCtrlRace.selectScope("c:b:1");
    await Promise.all([pSlowA, pFastB]);
    assert.equal(roCtrlRace.getContext().scope, "c:b:1", "快速切换时慢响应不得覆盖后点击的 c:b:1");
    assert.equal(roCtrlRace.getContext().effective.rules.length, 3);

    // 3. Tab click event binding works via real tab-bar click listener
    const histBtn = roDoc1.tabBtns.find((b) => b.attrs["data-tab"] === "history");
    roDoc1.nodes["tab-bar"].click(histBtn);
    assert.equal(roCtrlRace.getContext().tab, "history", "点击 tab-bar 按钮应切换至 history 页签");
    assert.equal(histBtn.classList.contains("active"), true);

    // 4. Auto-boot does NOT stay stuck on "加载中…" even when snapshot is missing
    const bootDoc = createMockDoc([
      "readonly-badge", "meta-rev", "meta-seq", "meta-snapshot-at", "btn-refresh",
      "readonly-notice", "stale-banner", "boundary-banner", "side-nav", "scope-title",
      "scope-subtitle", "search-input", "content-area", "tab-bar",
    ]);
    const bootSb = {
      globalThis: null, document: bootDoc, createNeroReadOnlyAdapter, MUSELATCH_AUTO_BOOT: true,
      Date, console, JSON, Number, String, Boolean, Array, Set, Object,
    };
    bootSb.globalThis = bootSb;
    vm.createContext(bootSb);
    vm.runInContext(extractScript(roHtml, "nero-readonly-app"), bootSb);
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(bootDoc.nodes["scope-title"].textContent, "暂无只读快照", "自动启动在无快照时应明确渲染缺失态而非卡在加载中");

    // 5. 0.3 Editable UI (nero_app.html): draft isolation across projects + dual-entry inbox + withdraw + rollback lock
    const appDoc = createMockDoc([
      "mode-badge", "meta-rev", "meta-seq", "meta-snapshot-at", "btn-refresh", "btn-drawer",
      "status-notice", "feedback-banner", "stale-banner", "boundary-banner", "side-wrap",
      "side-nav", "scope-title", "scope-subtitle", "tab-bar", "inbox-badge", "proposal-editor",
      "editor-scope-pill", "draft-key", "draft-expires", "draft-text", "btn-clear-draft",
      "btn-submit-proposal", "search-input", "content-area", "detail-drawer",
    ]);
    const appSb = {
      globalThis: null, document: appDoc, createNeroReadOnlyAdapter, MUSELATCH_AUTO_BOOT: false,
      Date, console, JSON, Number, String, Boolean, Array, Set, Object,
    };
    appSb.globalThis = appSb;
    vm.createContext(appSb);
    vm.runInContext(extractScript(appHtml, "nero-app-script"), appSb);

    let mockInbox = [
      {
        id: "prop_chat_01",
        target_scope: "p:books",
        rule_key: "书单长度",
        raw_text: "对话提议：推荐 4 本书。",
        source_type: "chat_proposal",
        status: "needs_verification",
        base_rev: snap1.ledger_rev,
        created_at: "2031-04-01T10:00:00+08:00",
        concurrent_count: 1,
        can_withdraw: true,
      },
    ];
    const editableMockAdapter = {
      async readBundle(cid) {
        const b = await createNeroReadOnlyAdapter(async () => snap1).readBundle(cid);
        b.state.read_only = false;
        return { ...b, pending_inbox: mockInbox.slice(), editable: true, db_purpose: "standard", formal_write_enabled: false };
      },
      async propose(payload) {
        const rec = {
          id: "prop_space_01",
          target_scope: payload.scope,
          rule_key: payload.rule_key,
          raw_text: payload.raw_text,
          source_type: "space_proposal",
          status: "needs_verification",
          base_rev: snap1.ledger_rev,
          created_at: "2031-04-01T10:01:00+08:00",
          concurrent_count: 2,
          can_withdraw: true,
        };
        mockInbox = [rec, ...mockInbox.map((x) => ({ ...x, concurrent_count: 2 }))];
        return rec;
      },
      async withdraw(pid) {
        const found = mockInbox.find((x) => x.id === pid);
        mockInbox = mockInbox.filter((x) => x.id !== pid);
        return { ...found, status: "withdrawn" };
      },
      async rollback() {
        const err = new Error("正式库默认关闭写入");
        err.code = "AUTH_REQUIRED";
        throw err;
      },
    };

    const appCtrl = appSb.MuseLatchEditableUI.createEditableController({ document: appDoc, adapter: editableMockAdapter });
    await appCtrl.refresh();

    // Draft isolation test: type draft in p:books, switch to p:trip -> editor MUST NOT carry p:books draft!
    await appCtrl.selectScope("p:books");
    appDoc.nodes["draft-key"].value = "书单长度";
    appDoc.nodes["draft-text"].value = "书单项目未提交草稿";
    await appCtrl.selectScope("p:trip");
    assert.equal(appDoc.nodes["draft-key"].value, "", "切到 p:trip 后不得串入 p:books 的草稿键");
    assert.equal(appDoc.nodes["draft-text"].value, "", "切到 p:trip 后不得串入 p:books 的草稿正文");

    // Switch back to p:books -> original draft is preserved
    await appCtrl.selectScope("p:books");
    assert.equal(appDoc.nodes["draft-key"].value, "书单长度");
    assert.equal(appDoc.nodes["draft-text"].value, "书单项目未提交草稿");

    // Submit space proposal on same rule -> inbox badge becomes 2, feedback confirms readback
    const subRes = await appCtrl.submitProposal();
    assert.equal(subRes.ok, true);
    assert.equal(appDoc.nodes["inbox-badge"].textContent, "2", "双入口同规则提议应统一汇总至主入口计数 2");
    assert.ok(appDoc.nodes["feedback-banner"].textContent.includes("回读核验"));

    // Click inbox tab via tab-bar listener & verify both space + chat entries appear
    const inboxTabBtn = appDoc.tabBtns.find((b) => b.attrs["data-tab"] === "inbox");
    appDoc.nodes["tab-bar"].click(inboxTabBtn);
    assert.equal(appCtrl.getContext().tab, "inbox");
    assert.ok(appDoc.nodes["content-area"].innerHTML.includes("空间提议"));
    assert.ok(appDoc.nodes["content-area"].innerHTML.includes("对话提议"));

    // Withdraw space proposal -> inbox badge drops back to 1
    const wdRes = await appCtrl.withdrawProposal("prop_space_01");
    assert.equal(wdRes.ok, true);
    assert.equal(appDoc.nodes["inbox-badge"].textContent, "1");

    // Rollback on standard DB returns AUTH_REQUIRED cleanly (never fakes activation)
    const rbRes = await appCtrl.requestRollback("r_000001", 1);
    assert.equal(rbRes.ok, false);
    assert.equal(rbRes.error.code, "AUTH_REQUIRED");

    // [8/8] 空间直管（新建项目免命令行）+ 外部批准凭证挑战与核验执行联调
    let projCreated = false;
    const rc2Adapter = {
      async readBundle() {
        return {
          state: {
            schema: 1, rev: projCreated ? 4 : 3, export_seq: 1,
            snapshot_at: "2026-12-21T06:00:00+08:00", snapshot_at_ms: Date.now(),
            projects: projCreated ? [{ id: "p1", name: "个人出版" }, { id: "p_new", name: "空间直管项目" }] : [{ id: "p1", name: "个人出版" }],
            chats: [], rules: [], history: [],
          },
          effective: null,
          pending_inbox: [],
          editable: true,
          db_purpose: "standard",
          approver: { configured: true, key_id: "yan-key-01" },
          formal_write_enabled: true,
        };
      },
      async createProject(body) {
        if (!body.approval_receipt) {
          const e = new Error("必须提供外部可信入口签发的 Ed25519 批准凭证");
          e.code = "AUTH_REQUIRED";
          e.approval_challenge = { operation: "create_project", target_payload: { project_id: body.project_id, name: body.name, description: "" }, base_rev: 3 };
          throw e;
        }
        projCreated = true;
        return { rev: 4, id: body.project_id };
      },
    };
    const rc2Doc = createMockDoc([
      "mode-badge", "meta-rev", "meta-seq", "meta-snapshot-at", "status-notice", "feedback-banner",
      "stale-banner", "boundary-banner", "side-wrap", "side-nav", "scope-title", "scope-subtitle",
      "tab-bar", "tab-inbox-btn", "inbox-badge", "proposal-editor", "editor-scope-pill",
      "draft-key", "draft-text", "draft-expires", "search-input", "content-area", "detail-drawer",
      "manage-panel", "approver-status-pill", "mg-proj-id", "mg-proj-name", "mg-chat-id", "mg-chat-name",
      "mg-chat-proj", "challenge-preview", "receipt-input",
    ]);
    const rc2Ctrl = appSb.MuseLatchEditableUI.createEditableController({ document: rc2Doc, adapter: rc2Adapter });
    await rc2Ctrl.refresh();
    rc2Doc.nodes["mg-proj-id"].value = "p_new";
    rc2Doc.nodes["mg-proj-name"].value = "空间直管项目";
    const blockedRes = await rc2Ctrl.createProjectDirect();
    assert.equal(blockedRes.ok, false, "无外部凭证时必须被 AUTH_REQUIRED 拦截");
    assert.equal(blockedRes.error.code, "AUTH_REQUIRED");
    assert.ok(rc2Doc.nodes["challenge-preview"].value.includes("create_project"), "被拦截后界面应自动展示待签核 Challenge JSON");
    assert.equal(rc2Ctrl.getContext().tab, "manage");
    const execRes = await rc2Ctrl.executeWithReceipt({ format: "muselatch-approval-receipt/v1", receipt_id: "rcpt_demo", signature: "sig_ok" });
    assert.equal(execRes.ok, true, "贴入外部批准凭证后应正式执行成功并回读");
    assert.equal(rc2Ctrl.getContext().state.rev, 4);


    // [9/9] 图形化首次公钥绑定 + 图形化回滚Challenge/Receipt + 图形化一键备份（全免命令行）
    let rc3Pinned = false;
    let rc3RolledBack = false;
    const rc3Adapter = {
      async readBundle() {
        return {
          state: {
            schema: 1, rev: rc3RolledBack ? 5 : 4, export_seq: 1,
            snapshot_at: "2026-12-21T06:10:00+08:00", snapshot_at_ms: Date.now(),
            projects: [{ id: "p1", name: "个人出版" }],
            chats: [],
            rules: [{ id: "r_000001", scope: "p:p1", key: "字数要求", text: rc3RolledBack ? "v1原文" : "v2原文", version: rc3RolledBack ? 3 : 2, enabled: true }],
            history: [],
          },
          effective: null,
          pending_inbox: [],
          editable: true,
          db_purpose: "standard",
          approver: { configured: rc3Pinned, key_id: rc3Pinned ? "yan-phone-01" : null },
          formal_write_enabled: rc3Pinned,
        };
      },
      async bindApproverPubkey(body) {
        if (rc3Pinned) throw Object.assign(new Error("已绑定"), { code: "AUTH_REQUIRED" });
        rc3Pinned = true;
        return { approver_key_id: body.key_id, readback_verified: true };
      },
      async rollback(body) {
        if (!body.approval_receipt) {
          const e = new Error("回滚需要外部批准凭证");
          e.code = "AUTH_REQUIRED";
          e.approval_challenge = { operation: "rollback_rule", target_payload: { rule_id: body.rule_id, to_version: body.to_version }, base_rev: 4 };
          throw e;
        }
        rc3RolledBack = true;
        return { rev: 5, after: { id: body.rule_id, raw_text: "v1原文" } };
      },
      async createBackup() {
        return { backup_path: "/tmp/demo_backup.db", sha256: "abc123def456", ledger_rev: 5 };
      },
    };
    const rc3Doc = createMockDoc([
      "mode-badge", "meta-rev", "meta-seq", "meta-snapshot-at", "status-notice", "feedback-banner",
      "stale-banner", "boundary-banner", "side-wrap", "side-nav", "scope-title", "scope-subtitle",
      "tab-bar", "tab-inbox-btn", "inbox-badge", "proposal-editor", "editor-scope-pill",
      "draft-key", "draft-text", "draft-expires", "search-input", "content-area", "detail-drawer",
      "manage-panel", "approver-status-pill", "approver-bind-box", "bind-key-id", "bind-pubkey",
      "mg-proj-id", "mg-proj-name", "mg-chat-id", "mg-chat-name", "mg-chat-proj",
      "challenge-preview", "receipt-input", "feedback-banner",
    ]);
    const rc3Ctrl = appSb.MuseLatchEditableUI.createEditableController({ document: rc3Doc, adapter: rc3Adapter });
    await rc3Ctrl.refresh();
    assert.strictEqual(rc3Doc.nodes["approver-bind-box"].classList.contains("hidden"), false, "未绑定公钥时应展示首次图形化绑定卡片");

    // 1. Bind pubkey graphically
    rc3Doc.nodes["bind-key-id"].value = "yan-phone-01";
    rc3Doc.nodes["bind-pubkey"].value = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
    const bindRes = await rc3Ctrl.bindApproverDirect();
    assert.strictEqual(bindRes.ok, true, "首次图形化绑定公钥应成功");
    assert.strictEqual(rc3Doc.nodes["approver-bind-box"].classList.contains("hidden"), true, "绑定成功后绑定卡片应自动隐藏");

    // 2. Graphical rollback -> Challenge -> Receipt -> Rollback executed
    const rbChallengeRes = await rc3Ctrl.requestRollback("r_000001", 1);
    assert.strictEqual(rbChallengeRes.ok, false);
    assert.strictEqual(rbChallengeRes.error.code, "AUTH_REQUIRED");
    assert.ok(rc3Doc.nodes["challenge-preview"].value.includes("rollback_rule"), "图形化回滚被拦截后应自动展示回滚 Challenge");
    const rbExecRes = await rc3Ctrl.executeWithReceipt({ format: "muselatch-approval-receipt/v1", receipt_id: "rcpt_rb_1", signature: "sig_rb" });
    assert.strictEqual(rbExecRes.ok, true, "贴入回滚凭证后应成功回滚恢复旧版");
    assert.strictEqual(rc3Ctrl.getContext().state.rev, 5);

    // 3. Graphical one-click backup
    const bkRes = await rc3Ctrl.createBackupDirect();
    assert.strictEqual(bkRes.ok, true, "图形化一键备份应成功");
    assert.ok(rc3Doc.nodes["feedback-banner"].textContent.includes("demo_backup.db"));

    console.log("NERO_030_UI_TESTS_OK (9/9)");
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error("NERO_030_UI_TESTS_FAILED:", err);
  process.exit(1);
});
