"use strict";

const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const createNeroReadOnlyAdapter = require("../muse_adapter/nero_adapter.js");

const rootDir = path.resolve(__dirname, "..");
const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "muselatch_js_"));
const dbPath = path.join(tmpDir, "ledger.db");
const snapPath = path.join(tmpDir, "snap.json");
const snapFuturePath = path.join(tmpDir, "snap_future.json");

function runPy(args, extraEnv = {}) {
  return execFileSync("python3", ["-B", path.join(rootDir, "muselatch_cli.py"), "--db", dbPath, ...args], {
    encoding: "utf-8",
    env: { ...process.env, ...extraEnv },
  });
}

async function main() {
  try {
    runPy(["init", "--drill", "--seed", path.join(rootDir, "fixtures", "seed_data.json")]);
    runPy(["export", "--out", snapPath]);
    const snapshot = JSON.parse(fs.readFileSync(snapPath, "utf-8"));

    const api = createNeroReadOnlyAdapter(async () => snapshot);

    // 1. 正常读取 read() 与 effective('a')
    const state = await api.read();
    assert.equal(state.schema, 1);
    assert.equal(state.read_only, true);
    assert.ok(state.snapshot_at, "read() 必须标注 snapshot_at");
    assert.ok(Array.isArray(state.rules) && state.rules.length > 0);
    assert.ok(state.rules[0].key, "read() 首项规则必须含 key");
    assert.ok(state.rules[0].text, "read() 首项规则必须含 text");

    const effA = await api.effective("a");
    assert.ok(Array.isArray(effA.rules) && effA.rules.length > 0);
    assert.ok(effA.rules[0].key, "effective() 首项规则必须映射 key");
    assert.ok(effA.rules[0].text, "effective() 首项规则必须映射 text");
    assert.ok("until" in effA.rules[0], "effective() 规则必须含 until");
    assert.ok("enabled" in effA.rules[0], "effective() 规则必须含 enabled");
    assert.ok("scope" in effA.rules[0], "effective() 规则必须含 scope");
    assert.ok("version" in effA.rules[0], "effective() 规则必须含 version");
    assert.ok(effA.snapshot_at, "effective() 必须标注快照时点 snapshot_at");
    assert.equal(effA.read_only, true, "effective() 必须标明只读展示不可作执行授权");

    // 2. RECHECK 07 核心：传入不匹配的 expectedStamp 必须拒绝并提示重新读取
    let rejected = false;
    try {
      await api.effective("a", "outdated-sample");
    } catch (err) {
      rejected = true;
      assert.equal(err.code, "RELOAD", "过期 stamp 应返回 code=RELOAD");
    }
    assert.equal(rejected, true, "传入不匹配的 expectedStamp 时必须拒绝");

    // 3. 切换对话 effective('b')
    const effB = await api.effective("b", snapshot.effective_by_chat.b.stamp);
    assert.equal(effB.project, "trip");

    // 4. 未来未到起点的临时规则不得在前端提前显示为生效
    const stOut = JSON.parse(runPy(["status"]));
    const rev = stOut.data.ledger_rev;
    const pvOut = JSON.parse(
      runPy([
        "preview",
        "--scope", "p:books",
        "--key", "未来临时测试",
        "--text", "未来时段才生效的规则",
        "--temp",
        "--effective-at", "2031-05-01T14:00:00+08:00",
        "--expires-at", "2031-05-01T16:00:00+08:00",
        "--base-rev", String(rev),
      ])
    );
    runPy(
      [
        "--sim-auth-drill", "js_test",
        "apply",
        "--base-rev", String(rev),
        "--request-id", "js_future_01",
        "--scope", "p:books",
        "--key", "未来临时测试",
        "--text", "未来时段才生效的规则",
        "--temp",
        "--effective-at", "2031-05-01T14:00:00+08:00",
        "--expires-at", "2031-05-01T16:00:00+08:00",
        "--preview-hash", pvOut.data.preview_hash,
        "--confirm",
      ],
      { MUSELATCH_ALLOW_SIM_AUTH: "1" }
    );
    runPy(["export", "--at", "2031-05-01T10:00:00+08:00", "--out", snapFuturePath]);
    const snapFuture = JSON.parse(fs.readFileSync(snapFuturePath, "utf-8"));
    const apiFuture = createNeroReadOnlyAdapter(async () => snapFuture);
    const stateFuture = await apiFuture.read();
    const futureRuleInState = stateFuture.rules.find((r) => r.key === "未来临时测试");
    assert.ok(futureRuleInState, "read() 应包含未来规则记录");
    assert.equal(futureRuleInState.enabled, false, "未到起点的规则不得在 read() 中显示为已生效");
    assert.equal(futureRuleInState.pending_activation, true);

    const effFuture = await apiFuture.effective("a");
    assert.equal(
      effFuture.rules.some((r) => r.key === "未来临时测试"),
      false,
      "未到起点的规则不得出现在 effective() 生效列表中"
    );

    // 5. 只读写入拦截（预览/提议/保存均拒绝，不冒充授权）
    for (const method of ["preview", "propose", "save"]) {
      let blocked = false;
      try {
        await api[method]();
      } catch (err) {
        blocked = true;
        assert.equal(err.code, "NO_AUTH");
      }
      assert.equal(blocked, true, `${method}() 必须被只读模式拦截`);
    }

    console.log("JS_ADAPTER_TESTS_OK (5/5)");
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error("JS_ADAPTER_TESTS_FAILED:", err.message);
  process.exit(1);
});
