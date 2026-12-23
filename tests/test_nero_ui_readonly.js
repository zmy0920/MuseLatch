"use strict";

/**
 * MuseLatch 0.2.2 — Joint simulated-DOM tests for muse_adapter/nero_readonly.html
 * wired to muse_adapter/nero_adapter.js.
 *
 * Loads the ACTUAL <script id="nero-readonly-app"> source from nero_readonly.html
 * and evaluates it with nero_adapter.js inside a simulated DOM harness.
 */

const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");

const createNeroReadOnlyAdapter = require("../muse_adapter/nero_adapter.js");

const rootDir = path.resolve(__dirname, "..");
const htmlPath = path.join(rootDir, "muse_adapter", "nero_readonly.html");
const htmlSource = fs.readFileSync(htmlPath, "utf-8");

function extractAppScript(html) {
  const m = html.match(/<script id="nero-readonly-app">([\s\S]*?)<\/script>/);
  assert.ok(m && m[1], "nero_readonly.html 必须包含 <script id=\"nero-readonly-app\">");
  return m[1];
}

function createMockDocument() {
  const ids = [
    "readonly-badge",
    "meta-rev",
    "meta-seq",
    "meta-snapshot-at",
    "btn-refresh",
    "readonly-notice",
    "stale-banner",
    "boundary-banner",
    "side-nav",
    "scope-title",
    "scope-subtitle",
    "search-input",
    "content-area",
  ];
  const nodes = {};
  for (const id of ids) {
    nodes[id] = {
      id,
      textContent: "",
      innerHTML: "",
      className: "",
      value: "",
      listeners: {},
      addEventListener(ev, fn) {
        this.listeners[ev] = fn;
      },
    };
  }
  return {
    nodes,
    getElementById(id) {
      return nodes[id] || null;
    },
    dumpText() {
      return Object.values(nodes)
        .map((n) => `${n.textContent}\n${n.innerHTML}`)
        .join("\n");
    },
  };
}

function bootReadOnlyUI(adapter, nowFn) {
  const doc = createMockDocument();
  const sandbox = {
    globalThis: null,
    document: doc,
    createNeroReadOnlyAdapter,
    MUSELATCH_AUTO_BOOT: false,
    Date,
    console,
    JSON,
    Number,
    String,
    Boolean,
    Array,
    Set,
    Object,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(extractAppScript(htmlSource), sandbox, { filename: "nero_readonly.html#app" });
  const ctrl = sandbox.MuseLatchReadOnlyUI.createReadOnlyController({
    document: doc,
    adapter,
    nowFn: nowFn || (() => Date.now()),
  });
  return { doc, ctrl, api: sandbox.MuseLatchReadOnlyUI };
}

const FORBIDDEN_WRITE_LABELS = [
  "＋ 新指令",
  "调项目",
  "＋ 项目",
  "＋ 对话",
  "模拟对话修改",
  "编辑",
  "停用",
  "重新启用",
  "恢复此版",
  "本对话另设",
  "修改上级原规则",
];

function assertNoWriteControls(text) {
  for (const label of FORBIDDEN_WRITE_LABELS) {
    assert.equal(
      text.includes(label),
      false,
      `纯只读页面不得出现误导性写入按钮/文案：${label}`
    );
  }
  assert.equal(
    text.includes("此刻实际生效"),
    false,
    "只读快照页面不得将快照时刻误标为“此刻实际生效”"
  );
}

function runPy(dbPath, args, extraEnv = {}) {
  return execFileSync("python3", ["-B", path.join(rootDir, "muselatch_cli.py"), "--db", dbPath, ...args], {
    encoding: "utf-8",
    env: { ...process.env, ...extraEnv },
  });
}

async function main() {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "muselatch_ui_022_"));
  try {
    // Static HTML sanity: no forbidden write buttons in markup itself
    assertNoWriteControls(htmlSource);

    // Prepare seeded drill DB & snapshot
    const dbPath = path.join(tmpDir, "drill.db");
    const snapPath = path.join(tmpDir, "snap.json");
    runPy(dbPath, ["init", "--drill", "--seed", path.join(rootDir, "fixtures", "seed_data.json")]);
    // Add an unverified proposal with sensitive-looking secret text to verify redaction in UI
    runPy(dbPath, [
      "propose",
      "--scope", "p:books",
      "--key", "未核实草稿",
      "--text", "SECRET_UNVERIFIED_PROPOSAL_BODY_SHOULD_NOT_APPEAR",
      "--source-type", "chat_proposal",
    ]);
    runPy(dbPath, ["export", "--at", "2031-04-01T10:00:00+08:00", "--out", snapPath]);
    const snap = JSON.parse(fs.readFileSync(snapPath, "utf-8"));

    // Wrap adapter with spy to assert zero write method calls
    let writeCalls = 0;
    const rawAdapter = createNeroReadOnlyAdapter(async () => snap);
    const spiedAdapter = {
      read: () => rawAdapter.read(),
      effective: (cid, st) => rawAdapter.effective(cid, st),
      preview: async () => { writeCalls++; return rawAdapter.preview(); },
      propose: async () => { writeCalls++; return rawAdapter.propose(); },
      save: async () => { writeCalls++; return rawAdapter.save(); },
    };

    const snapMs = snap.snapshot_at_ms;
    let fakeNow = snapMs + 1000;
    const { doc, ctrl } = bootReadOnlyUI(spiedAdapter, () => fakeNow);

    // 1. Initial screen: dynamically picks c:a:1 (NOT hardcoded c:a:2) and shows 4 rules
    const rInit = await ctrl.refresh();
    assert.equal(rInit.ok, true);
    assert.equal(rInit.scope, "c:a:1", "首屏必须动态选中有效初始作用域 c:a:1");
    assert.equal(rInit.effective.rules.length, 4, "对话 a 首屏应显示 4 条有效规则");
    assert.ok(doc.nodes["meta-rev"].textContent.includes("ledger_rev: #" + snap.ledger_rev));
    assert.ok(doc.nodes["meta-seq"].textContent.includes("export_seq: #" + snap.export_seq));
    assert.ok(doc.nodes["meta-snapshot-at"].textContent.includes(snap.snapshot_at));
    assertNoWriteControls(doc.dumpText());

    // 2. Switch chat to b -> 3 effective rules
    await ctrl.selectScope("c:b:1");
    const ctxB = ctrl.getContext();
    assert.equal(ctxB.scope, "c:b:1");
    assert.equal(ctxB.effective.rules.length, 3, "切换到对话 b 应显示 3 条有效规则");

    // 3. Pending proposals tab shows redacted summary only (never raw unverified text)
    ctrl.selectTab("proposals");
    const propHtml = doc.nodes["content-area"].innerHTML;
    assert.ok(propHtml.includes("未核实草稿"), "待核实提议页应显示规则键摘要");
    assert.ok(propHtml.includes("已脱敏"), "待核实提议页应标明已脱敏");
    assert.equal(
      propHtml.includes("SECRET_UNVERIFIED_PROPOSAL_BODY_SHOULD_NOT_APPEAR"),
      false,
      "待核实提议正文绝不可在只读界面泄露"
    );

    // 4. History tab renders history entries without rollback/restore buttons
    ctrl.selectTab("history");
    const histHtml = doc.nodes["content-area"].innerHTML;
    assert.ok(histHtml.includes("rev #"), "历史页应展示修订记录");
    assertNoWriteControls(histHtml);

    // 5. Missing/failed snapshot -> explicit error state, NEVER falls back to demo data
    const errAdapter = createNeroReadOnlyAdapter(async () => null);
    const errBoot = bootReadOnlyUI(errAdapter, () => fakeNow);
    const errRes = await errBoot.ctrl.refresh();
    assert.equal(errRes.ok, false);
    assert.ok(errBoot.doc.nodes["content-area"].innerHTML.includes('data-state="error"'));
    assert.ok(errBoot.doc.nodes["stale-banner"].textContent.includes("不会回退到演示假数据"));

    // 6. Empty DB -> dynamically selects global with explicit empty state
    const emptyDb = path.join(tmpDir, "empty.db");
    const emptySnapPath = path.join(tmpDir, "empty_snap.json");
    runPy(emptyDb, ["init"]);
    runPy(emptyDb, ["export", "--at", "2031-04-01T10:00:00+08:00", "--out", emptySnapPath]);
    const emptySnap = JSON.parse(fs.readFileSync(emptySnapPath, "utf-8"));
    const emptyBoot = bootReadOnlyUI(createNeroReadOnlyAdapter(async () => emptySnap), () => emptySnap.snapshot_at_ms);
    const emptyRes = await emptyBoot.ctrl.refresh();
    assert.equal(emptyRes.ok, true);
    assert.equal(emptyRes.scope, "global", "空库应安全回退至 global 范围");
    assert.ok(emptyBoot.doc.nodes["content-area"].innerHTML.includes('data-state="empty"'));

    // 7. Future & expired rules + local clock crossing temp boundary -> reload banner
    const revNow = JSON.parse(runPy(dbPath, ["status"])).data.ledger_rev;
    const pvFut = JSON.parse(
      runPy(dbPath, [
        "preview",
        "--scope", "p:books",
        "--key", "未来活动临时规则",
        "--text", "14:00 才生效的规则",
        "--temp",
        "--effective-at", "2031-04-01T14:00:00+08:00",
        "--expires-at", "2031-04-01T16:00:00+08:00",
        "--base-rev", String(revNow),
      ])
    );
    runPy(
      dbPath,
      [
        "--sim-auth-drill", "ui_test",
        "apply",
        "--base-rev", String(revNow),
        "--request-id", "ui_fut_01",
        "--scope", "p:books",
        "--key", "未来活动临时规则",
        "--text", "14:00 才生效的规则",
        "--temp",
        "--effective-at", "2031-04-01T14:00:00+08:00",
        "--expires-at", "2031-04-01T16:00:00+08:00",
        "--preview-hash", pvFut.data.preview_hash,
        "--confirm",
      ],
      { MUSELATCH_ALLOW_SIM_AUTH: "1" }
    );
    const snapTimePath = path.join(tmpDir, "snap_time.json");
    runPy(dbPath, ["export", "--at", "2031-04-01T10:00:00+08:00", "--out", snapTimePath]);
    const snapTime = JSON.parse(fs.readFileSync(snapTimePath, "utf-8"));

    // Local clock at 10:05 (before 14:00 activation): no boundary warning, future rule NOT active
    let clockMs = Date.parse("2031-04-01T10:05:00+08:00");
    const timeBoot = bootReadOnlyUI(createNeroReadOnlyAdapter(async () => snapTime), () => clockMs);
    const tRes1 = await timeBoot.ctrl.refresh();
    assert.equal(tRes1.effective.rules.some((r) => r.key === "未来活动临时规则"), false);
    assert.equal(tRes1.boundaryWarning, null);
    assert.ok(timeBoot.doc.nodes["boundary-banner"].className.includes("hidden"));

    // Advance local clock past 14:00 without refreshing snapshot -> boundary reload banner MUST show
    clockMs = Date.parse("2031-04-01T14:05:00+08:00");
    await timeBoot.ctrl.refresh();
    assert.ok(timeBoot.ctrl.getContext().boundaryWarning, "跨过临时规则边界必须触发重拉提示");
    assert.equal(timeBoot.doc.nodes["boundary-banner"].className.includes("hidden"), false);

    // 8. possibly_stale=true banner
    const staleSnap = JSON.parse(JSON.stringify(snapTime));
    staleSnap.sync_meta = { possibly_stale: true, last_error: "模拟空间网络超时" };
    const staleBoot = bootReadOnlyUI(createNeroReadOnlyAdapter(async () => staleSnap), () => snapTime.snapshot_at_ms);
    await staleBoot.ctrl.refresh();
    assert.equal(staleBoot.doc.nodes["stale-banner"].className.includes("hidden"), false);
    assert.ok(staleBoot.doc.nodes["stale-banner"].textContent.includes("possibly_stale=true"));

    // 9. Zero write calls occurred on adapter
    assert.equal(writeCalls, 0, "纯只读页面绝不得调用任何写入接口");

    console.log("NERO_READONLY_UI_TESTS_OK (9/9)");
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error("NERO_READONLY_UI_TESTS_FAILED:", err);
  process.exit(1);
});
