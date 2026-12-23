/* MuseLatch 0.3.0-rc1 — Read-only & Editable adapters for Nero UI.
 *
 * 1. createNeroReadOnlyAdapter(loadSnapshotFn):
 *    - 100% backward compatible with 0.2.x tests (read / effective / preview / propose / save).
 *    - Adds readBundle(chatId) to derive state + effective from ONE single snapshot load,
 *      eliminating cross-version mixed display (rev/seq mismatch).
 *
 * 2. createNeroEditableAdapter(apiBaseUrl, fetchImpl):
 *    - Connects nero_app.html to local muselatch_web.py (127.0.0.1) or compatible bridge.
 *    - Supports atomic single-version readBundle(), getRuleDetail(), propose() (verbatim +
 *      SQLite readback), withdraw(), and rollback() (honoring formal write lock).
 */
(function (root, factory) {
  const exported = factory();
  if (typeof module !== "undefined" && module.exports) {
    // Keep default export as createNeroReadOnlyAdapter for full 0.2.x compatibility
    module.exports = exported.createNeroReadOnlyAdapter;
    module.exports.createNeroReadOnlyAdapter = exported.createNeroReadOnlyAdapter;
    module.exports.createNeroEditableAdapter = exported.createNeroEditableAdapter;
  } else {
    root.createNeroReadOnlyAdapter = exported.createNeroReadOnlyAdapter;
    root.createNeroEditableAdapter = exported.createNeroEditableAdapter;
    root.MuseLatchNeroAdapter = exported;
  }
})(globalThis, function () {
  "use strict";

  const READ_ONLY_NOTICE = "只读展示快照，仅用于空间展示，不可作为执行授权依据。";

  function makeError(code, message, details) {
    const err = new Error(message);
    err.code = code;
    if (details) err.details = details;
    return err;
  }

  function readOnlyError() {
    return makeError(
      "NO_AUTH",
      "当前空间处于只读快照模式，界面按钮不可冒充写入授权；请通过主 Muse 提交提议并经可信授权后同步。"
    );
  }

  function mapRuleToNero(r, snapshotAtMs) {
    const effectiveAtMs = r.effective_at_ms ?? r.effective_at ?? null;
    const untilMs = r.until ?? r.expires_at_ms ?? null;
    const isFuture = effectiveAtMs !== null && snapshotAtMs !== null && effectiveAtMs > snapshotAtMs;
    const isExpired = untilMs !== null && snapshotAtMs !== null && untilMs <= snapshotAtMs;
    const baseEnabled = typeof r.enabled === "boolean" ? r.enabled : r.status === "active";
    return {
      id: r.id,
      scope: r.scope,
      key: r.key ?? r.rule_key,
      name: r.name ?? r.key ?? r.rule_key,
      text: r.text ?? r.raw_text,
      effective_at: effectiveAtMs,
      effective_at_iso: r.effective_at_iso ?? (typeof r.effective_at === "string" ? r.effective_at : null),
      until: untilMs,
      expires_at_iso: r.expires_at ?? null,
      locked: Boolean(r.locked),
      enabled: Boolean(baseEnabled && !isFuture && !isExpired),
      pending_activation: Boolean(isFuture),
      expired: Boolean(isExpired),
      version: r.version,
      is_temp: Boolean(r.is_temp ?? (untilMs !== null)),
      source_type: r.source_type ?? "unknown",
      status: r.status ?? (baseEnabled ? "active" : "paused"),
      ui_control: r.ui_control === "toggle" ? "toggle" : null,
      updated_at: r.updated_at ?? null,
    };
  }

  function redactProposalSummary(p) {
    return {
      id: p.id,
      target_scope: p.target_scope,
      rule_key: p.rule_key,
      is_temp: Boolean(p.is_temp),
      locked: Boolean(p.locked),
      source_type: p.source_type,
      status: p.status,
      conflict_flags: Array.isArray(p.conflict_flags) ? p.conflict_flags.slice() : [],
      created_at: p.created_at || null,
      redacted: true,
    };
  }

  function buildStateFromSnap(snap) {
    if (!snap || !snap.nero_state) {
      throw makeError("SNAPSHOT_MISSING", "空间快照缺失或格式不兼容（缺少 nero_state）。");
    }
    const snapMs = snap.snapshot_at_ms ?? snap.generated_at_ms ?? null;
    const state = JSON.parse(JSON.stringify(snap.nero_state));
    // Enrich nero_state rules with source_type / ISO timestamps from snap.rules when available
    const metaById = {};
    for (const sr of snap.rules || []) metaById[sr.id] = sr;
    state.rules = (state.rules || []).map((r) => {
      const extra = metaById[r.id] || {};
      return mapRuleToNero(
        {
          ...extra,
          ...r,
          source_type: extra.source_type ?? r.source_type,
          status: extra.status ?? r.status,
          ui_control: extra.ui_control ?? r.ui_control ?? null,
          effective_at_iso: extra.effective_at ?? null,
          expires_at: extra.expires_at ?? null,
        },
        snapMs
      );
    });
    state.snapshot_at = snap.snapshot_at ?? snap.generated_at ?? state.snapshot_at ?? null;
    state.snapshot_at_ms = snapMs;
    state.export_seq = snap.export_seq ?? state.export_seq ?? null;
    state.content_digest = snap.content_digest ?? null;
    state.possibly_stale = Boolean(snap.sync_meta && snap.sync_meta.possibly_stale);
    state.sync_error = (snap.sync_meta && snap.sync_meta.last_error) || null;
    state.pending_proposals = Array.isArray(snap.pending_proposals)
      ? snap.pending_proposals.map(redactProposalSummary)
      : [];
    state.conflicts = Array.isArray(snap.conflicts) ? snap.conflicts.slice() : [];
    state.read_only = true;
    state.read_only_notice = snap.read_only_notice || READ_ONLY_NOTICE;
    return state;
  }

  function buildEffectiveFromSnap(snap, chatId, expectedStamp) {
    if (!snap || !snap.effective_by_chat) {
      throw makeError("SNAPSHOT_MISSING", "空间快照缺失或未包含 effective_by_chat。");
    }
    const eff = snap.effective_by_chat[chatId];
    if (!eff) {
      throw makeError("NOT_FOUND", "快照中未找到该对话的有效规则记录：" + chatId);
    }
    if (expectedStamp !== undefined && expectedStamp !== null && expectedStamp !== eff.stamp) {
      throw makeError(
        "RELOAD",
        "预期执行凭据 stamp 与当前快照不一致，请重新读取最新快照（只读界面数据不可作为执行授权）。"
      );
    }
    const snapMs = snap.snapshot_at_ms ?? snap.generated_at_ms ?? null;
    const mappedRules = (eff.rules || [])
      .map((r) => mapRuleToNero(r, snapMs))
      .filter((r) => !r.pending_activation && !r.expired && r.enabled);
    return {
      rev: eff.ledger_rev,
      export_seq: snap.export_seq ?? null,
      project: eff.project_id,
      epoch: eff.epoch,
      rules: mappedRules,
      shadowed: eff.shadowed || [],
      stamp: eff.stamp,
      next_expiry_ms: eff.next_expiry_ms ?? null,
      next_transition_ms: eff.next_transition_ms ?? null,
      snapshot_at: snap.snapshot_at ?? snap.generated_at ?? eff.resolved_at ?? null,
      snapshot_at_ms: snapMs,
      possibly_stale: Boolean(snap.sync_meta && snap.sync_meta.possibly_stale),
      read_only: true,
      read_only_notice: snap.read_only_notice || READ_ONLY_NOTICE,
    };
  }

  function createNeroReadOnlyAdapter(loadSnapshotFn) {
    return Object.freeze({
      mode: "readonly_snapshot",
      async read() {
        const snap = await loadSnapshotFn();
        return buildStateFromSnap(snap);
      },

      async effective(chatId, expectedStamp) {
        const snap = await loadSnapshotFn();
        return buildEffectiveFromSnap(snap, chatId, expectedStamp);
      },

      async readBundle(chatId) {
        // Single snapshot load guarantees state & effective share identical (rev, export_seq)
        const snap = await loadSnapshotFn();
        const state = buildStateFromSnap(snap);
        let effective = null;
        if (chatId && snap.effective_by_chat && snap.effective_by_chat[chatId]) {
          effective = buildEffectiveFromSnap(snap, chatId);
        }
        return { state, effective, pending_inbox: state.pending_proposals, editable: false };
      },

      async preview() { throw readOnlyError(); },
      async propose() { throw readOnlyError(); },
      async withdraw() { throw readOnlyError(); },
      async save() { throw readOnlyError(); },
    });
  }

  function createNeroEditableAdapter(apiBaseUrl, fetchImpl) {
    const base = String(apiBaseUrl || "").replace(/\/+$/, "");
    const doFetch = fetchImpl || globalThis.fetch;

    async function callApi(path, options) {
      const resp = await doFetch(base + path, options);
      const body = await resp.json();
      if (!body || !body.ok) {
        const errInfo = (body && body.error) || {};
        const err = makeError(errInfo.code || "API_ERROR", errInfo.message || "请求失败", errInfo.details);
        if (body && body.approval_challenge) err.approval_challenge = body.approval_challenge;
        throw err;
      }
      return body.data;
    }

    return Object.freeze({
      mode: "editable_local_bridge",
      async readBundle(chatId) {
        const data = await callApi("/api/bundle", { method: "GET" });
        const state = buildStateFromSnap(data);
        state.read_only = false;
        state.db_purpose = data.db_purpose;
        state.formal_write_enabled = Boolean(data.formal_write_enabled);
        let effective = null;
        if (chatId && data.effective_by_chat && data.effective_by_chat[chatId]) {
          effective = buildEffectiveFromSnap(data, chatId);
        }
        return {
          state,
          effective,
          pending_inbox: data.pending_inbox || [],
          editable: true,
          db_purpose: data.db_purpose,
          approver: data.approver || { configured: false, key_id: null, auth_mode: "formal_locked_no_pubkey" },
          formal_write_enabled: Boolean(data.formal_write_enabled),
          patrol_config: data.patrol_config || null,
        };
      },

      async getRuleDetail(ruleId) {
        return callApi("/api/rule/" + encodeURIComponent(ruleId), { method: "GET" });
      },

      async propose(payload) {
        return callApi("/api/propose", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload || {}),
        });
      },

      async withdraw(proposalId, reason) {
        return callApi("/api/withdraw", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ proposal_id: proposalId, reason: reason || "" }),
        });
      },

      async rollback(payload) {
        return callApi("/api/rollback", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload || {}),
        });
      },

      async createProject(payload) {
        return callApi("/api/project/create", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload || {}),
        });
      },

      async bindChat(payload) {
        return callApi("/api/chat/bind", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload || {}),
        });
      },

      async applyProposal(payload) {
        return callApi("/api/apply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload || {}),
        });
      },

      async applyProposalsBatch(payload) {
        return callApi("/api/apply/batch", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload || {}),
        });
      },

      async pauseRule(payload) {
        return callApi("/api/pause", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload || {}),
        });
      },

      async restoreRule(payload) {
        return callApi("/api/restore", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload || {}),
        });
      },

      async getChallenge(payload) {
        return callApi("/api/challenge", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload || {}),
        });
      },

      async bindApproverPubkey(payload) {
        return callApi("/api/approver/bind", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload || {}),
        });
      },

      async createBackup() {
        return callApi("/api/backup/create", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
      },

      async verifyBackup(backupPath) {
        return callApi("/api/backup/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ backup_path: backupPath }),
        });
      },

      async getPatrolConfig() {
        return callApi("/api/patrol/config", { method: "GET" });
      },

      async runPatrol(payload) {
        return callApi("/api/patrol/run", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload || {}),
        });
      },
    });
  }

  return { createNeroReadOnlyAdapter, createNeroEditableAdapter };
});
