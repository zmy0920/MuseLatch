"""Module 6: Read-only legacy rule pollution scanner & external source registry.

Strict safety boundaries:
- Strictly READ-ONLY: never modifies any scanned file.
- Scoped strictly to an explicitly provided restricted root directory.
- Refuses system root (/) or user home root (~) scans.
- Explicitly skips credential, private key, secret, and token files.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .errors import MuseLatchError
from .normalize import normalize_key, normalize_text_for_dedupe, validate_verbatim_text
from .store import RuleStore

SUPPORTED_EXTS = {".md", ".markdown", ".json", ".yaml", ".yml", ".txt"}

_SENSITIVE_NAME_RE = re.compile(
    r"(?:^\.env|secret|token|credential|password|passwd|private|id_rsa|id_ed25519|\.pem$|\.key$|\.p12$|\.pfx$)",
    re.IGNORECASE,
)
_SENSITIVE_DIRS = {".git", ".ssh", ".aws", ".gnupg", ".config", "node_modules", "__pycache__", ".venv"}

# Simple key: value / Markdown bullet rule extractors (stdlib only, zero PyYAML dep)
_KV_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?([^\s:#]{1,40})\s*[:：]\s*(.+?)\s*$")


def _validate_safe_root(root_dir: str | Path) -> Path:
    resolved = Path(root_dir).expanduser().resolve()
    if not resolved.is_dir():
        raise MuseLatchError("NOT_FOUND", f"扫描目录不存在：{resolved}")
    home = Path.home().resolve()
    if resolved == Path("/") or resolved == home or str(resolved) in ("/etc", "/var", "/usr", "/root"):
        raise MuseLatchError(
            "UNSAFE_SCAN_ROOT",
            f"禁止扫描不受限目录：{resolved}",
        )
    return resolved


def _is_sensitive_path(path: Path) -> bool:
    for part in path.parts:
        if part in _SENSITIVE_DIRS:
            return True
    return bool(_SENSITIVE_NAME_RE.search(path.name))


def register_source(
    store: RuleStore,
    *,
    name: str,
    path: str | Path,
    source_kind: str,
    scope_hint: str = "global",
    now: str | int | datetime | None = None,
) -> dict[str, Any]:
    if source_kind not in ("markdown", "json", "yaml", "text", "cron_manifest"):
        raise MuseLatchError("BAD_TEXT", f"不支持的来源类型：{source_kind}")
    validate_verbatim_text(name, max_len=64, field="name")
    resolved = str(Path(path).expanduser().resolve())
    now_iso, _ms = store._now(now)
    sid = f"src_{uuid.uuid4().hex[:8]}"
    with store._write_tx() as conn:
        existing = conn.execute("SELECT * FROM audit_sources WHERE path = ?", (resolved,)).fetchone()
        if existing is not None:
            return dict(existing)
        conn.execute(
            """
            INSERT INTO audit_sources (id, name, path, source_kind, scope_hint, registered_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (sid, name.strip(), resolved, source_kind, scope_hint, now_iso),
        )
        row = conn.execute("SELECT * FROM audit_sources WHERE id = ?", (sid,)).fetchone()
        return dict(row)


def list_sources(store: RuleStore) -> list[dict[str, Any]]:
    with store._read_conn() as conn:
        rows = conn.execute("SELECT * FROM audit_sources ORDER BY registered_at DESC").fetchall()
        return [dict(r) for r in rows]


def _extract_entries_from_text(content: str, ext: str) -> list[tuple[str | None, str]]:
    """Extracts (optional_key, text_snippet) pairs from md/json/yaml/txt using stdlib only."""
    entries: list[tuple[str | None, str]] = []
    if ext == ".json":
        try:
            obj = json.loads(content)
            _walk_json(obj, entries)
            return entries
        except json.JSONDecodeError:
            pass
    for line in content.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = _KV_LINE_RE.match(s)
        if m:
            k_raw, v_raw = m.group(1).strip("`\"' "), m.group(2).strip("`\"' ")
            if v_raw:
                entries.append((k_raw, v_raw))
        else:
            entries.append((None, s))
    return entries


def _walk_json(obj: Any, out: list[tuple[str | None, str]]) -> None:
    if isinstance(obj, dict):
        if "key" in obj and "text" in obj and isinstance(obj["key"], str) and isinstance(obj["text"], str):
            out.append((obj["key"], obj["text"]))
        elif "rule_key" in obj and "raw_text" in obj:
            out.append((str(obj["rule_key"]), str(obj["raw_text"])))
        else:
            for k, v in obj.items():
                if isinstance(v, str) and v.strip():
                    out.append((str(k), v))
                else:
                    _walk_json(v, out)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, str) and item.strip():
                out.append((None, item))
            else:
                _walk_json(item, out)


def scan_pollution(
    store: RuleStore,
    *,
    root_dir: str | Path,
    cron_manifest: str | Path | None = None,
    now: str | int | datetime | None = None,
) -> dict[str, Any]:
    """Scans a restricted directory + optional desensitized cron manifest (READ-ONLY)."""
    root = _validate_safe_root(root_dir)
    now_iso, now_ms = store._now(now)

    with store._read_conn() as conn:
        rules = [store._row_to_rule(r) for r in conn.execute("SELECT * FROM rules").fetchall()]
        chats = [dict(r) for r in conn.execute("SELECT * FROM chats").fetchall()]
        versions = [dict(r) for r in conn.execute("SELECT * FROM rule_versions").fetchall()]
        registered_paths = {
            r["path"] for r in conn.execute("SELECT path FROM audit_sources").fetchall()
        }

    active_rules = [r for r in rules if store._is_rule_active(r, chats, now_ms)]
    inactive_rules = [r for r in rules if not store._is_rule_active(r, chats, now_ms)]

    active_by_key: dict[str, list[dict[str, Any]]] = {}
    active_norm_texts: dict[str, dict[str, Any]] = {}
    for r in active_rules:
        active_by_key.setdefault(r["rule_key"], []).append(r)
        active_norm_texts[normalize_text_for_dedupe(r["raw_text"])] = r

    # Collect superseded legacy texts (existed in rule_versions, no longer active)
    legacy_texts: dict[str, dict[str, Any]] = {}
    for v in versions:
        snap = json.loads(v["snapshot_json"])
        norm = normalize_text_for_dedupe(snap["raw_text"])
        if norm not in active_norm_texts and len(norm) >= 4:
            legacy_texts[norm] = {
                "rule_id": snap["id"],
                "rule_key": snap["rule_key"],
                "version": snap["version"],
                "raw_text": snap["raw_text"],
            }

    inactive_texts: dict[str, dict[str, Any]] = {}
    for r in inactive_rules:
        norm = normalize_text_for_dedupe(r["raw_text"])
        if norm not in active_norm_texts and len(norm) >= 4:
            inactive_texts[norm] = r

    findings: list[dict[str, Any]] = []
    scanned_files: list[str] = []
    skipped_sensitive: list[str] = []

    def _inspect_entries(source_label: str, is_registered: bool, entries: list[tuple[str | None, str]], raw_blob: str) -> None:
        blob_norm = normalize_text_for_dedupe(raw_blob)
        matched_any = False

        # 1. Legacy superseded values lingering in external source
        for lnorm, lmeta in legacy_texts.items():
            if lnorm in blob_norm:
                matched_any = True
                findings.append(
                    {
                        "kind": "LEGACY_VALUE_RESIDUE",
                        "severity": "high",
                        "source": source_label,
                        "rule_id": lmeta["rule_id"],
                        "rule_key": lmeta["rule_key"],
                        "legacy_version": lmeta["version"],
                        "matched_text": lmeta["raw_text"],
                        "message": f"检测到旧版规则「{lmeta['rule_key']}」(v{lmeta['version']}) 残留值。",
                    }
                )

        # 2. Inactive / paused / archived / expired / detached rule references
        for inorm, irule in inactive_texts.items():
            if inorm in blob_norm:
                matched_any = True
                findings.append(
                    {
                        "kind": "INACTIVE_OR_EXPIRED_RULE_REF",
                        "severity": "medium",
                        "source": source_label,
                        "rule_id": irule["id"],
                        "rule_key": irule["rule_key"],
                        "rule_status": irule["status"],
                        "message": f"引用了已失效/停用/过期的规则「{irule['rule_key']}」（{irule['id']}）。",
                    }
                )

        # 3. Duplicate active rule copies & conflicting key values
        for k_raw, v_raw in entries:
            v_norm = normalize_text_for_dedupe(v_raw)
            if v_norm in active_norm_texts and len(v_norm) >= 4:
                matched_any = True
                ar = active_norm_texts[v_norm]
                findings.append(
                    {
                        "kind": "DUPLICATE_RULE_COPY",
                        "severity": "medium",
                        "source": source_label,
                        "rule_id": ar["id"],
                        "rule_key": ar["rule_key"],
                        "message": f"外部文件存在与唯一规则库「{ar['rule_key']}」重复的规则副本。",
                    }
                )
            if k_raw:
                try:
                    kn = normalize_key(k_raw)
                except MuseLatchError:
                    kn = ""
                if kn in active_by_key:
                    matched_any = True
                    active_norms = {normalize_text_for_dedupe(r["raw_text"]) for r in active_by_key[kn]}
                    if v_norm not in active_norms:
                        findings.append(
                            {
                                "kind": "CONFLICT_REFERENCE",
                                "severity": "high",
                                "source": source_label,
                                "rule_key": kn,
                                "external_value": v_raw,
                                "active_values": [r["raw_text"] for r in active_by_key[kn]],
                                "message": f"规则键「{kn}」在外部来源中的值与当前唯一规则库不一致。",
                            }
                        )

        if matched_any and not is_registered:
            findings.append(
                {
                    "kind": "UNREGISTERED_SOURCE",
                    "severity": "low",
                    "source": source_label,
                    "message": "该外部来源包含规则引用但未在 audit_sources 中登记。",
                }
            )

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SENSITIVE_DIRS]
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            if _is_sensitive_path(fpath):
                skipped_sensitive.append(str(fpath))
                continue
            if fpath.suffix.lower() not in SUPPORTED_EXTS:
                continue
            try:
                content = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            resolved_str = str(fpath.resolve())
            scanned_files.append(resolved_str)
            entries = _extract_entries_from_text(content, fpath.suffix.lower())
            _inspect_entries(resolved_str, resolved_str in registered_paths, entries, content)

    if cron_manifest is not None:
        cm_path = Path(cron_manifest).expanduser().resolve()
        if not cm_path.is_file():
            raise MuseLatchError("NOT_FOUND", f"定时任务脱敏清单不存在：{cm_path}")
        raw_cm = cm_path.read_text(encoding="utf-8")
        try:
            cm_data = json.loads(raw_cm)
        except json.JSONDecodeError as exc:
            raise MuseLatchError("BAD_TEXT", f"定时任务清单 JSON 格式无效：{exc}") from exc
        tasks = cm_data.get("tasks", cm_data) if isinstance(cm_data, dict) else cm_data
        if isinstance(tasks, list):
            for idx, task in enumerate(tasks):
                label = f"cron:{task.get('id', idx)}({task.get('name', 'unnamed')})" if isinstance(task, dict) else f"cron:{idx}"
                blob = json.dumps(task, ensure_ascii=False)
                entries = _extract_entries_from_text(blob, ".json")
                _inspect_entries(label, str(cm_path) in registered_paths, entries, blob)

    summary_by_kind: dict[str, int] = {}
    for f in findings:
        summary_by_kind[f["kind"]] = summary_by_kind.get(f["kind"], 0) + 1

    return {
        "read_only": True,
        "scanned_at": now_iso,
        "root_dir": str(root),
        "scanned_file_count": len(scanned_files),
        "skipped_sensitive_count": len(skipped_sensitive),
        "total_findings": len(findings),
        "summary_by_kind": summary_by_kind,
        "findings": findings,
    }
