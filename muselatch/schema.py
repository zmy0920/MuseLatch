"""SQLite schema definition and forward migration runner for MuseLatch 0.3."""

from __future__ import annotations

import sqlite3
from typing import Callable

from .timeutil import DEFAULT_TZ_NAME, dt_to_iso, now_dt

SCHEMA_VERSION = 5

MIGRATION_V1_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL,
    description TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_norm TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chats (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_norm TEXT NOT NULL UNIQUE,
    project_id TEXT NULL REFERENCES projects(id),
    epoch INTEGER NOT NULL DEFAULT 1 CHECK (epoch >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rules (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    scope TEXT NOT NULL,
    rule_key TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    params_json TEXT NOT NULL DEFAULT '{}',
    is_temp INTEGER NOT NULL DEFAULT 0 CHECK (is_temp IN (0, 1)),
    locked INTEGER NOT NULL DEFAULT 0 CHECK (locked IN (0, 1)),
    source_type TEXT NOT NULL,
    source_ref TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'archived')),
    effective_at TEXT NULL,
    effective_at_ms INTEGER NULL,
    expires_at TEXT NULL,
    expires_at_ms INTEGER NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(scope, rule_key, is_temp)
);

CREATE INDEX IF NOT EXISTS idx_rules_scope_status ON rules(scope, status);
CREATE INDEX IF NOT EXISTS idx_rules_key ON rules(rule_key);

CREATE TABLE IF NOT EXISTS rule_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id TEXT NOT NULL REFERENCES rules(id),
    version INTEGER NOT NULL,
    ledger_rev INTEGER NOT NULL,
    change_type TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE(rule_id, version)
);

CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    target_scope TEXT NOT NULL,
    rule_id TEXT NULL,
    name TEXT NOT NULL,
    rule_key TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    params_json TEXT NOT NULL DEFAULT '{}',
    is_temp INTEGER NOT NULL DEFAULT 0 CHECK (is_temp IN (0, 1)),
    locked INTEGER NOT NULL DEFAULT 0 CHECK (locked IN (0, 1)),
    effective_at TEXT NULL,
    effective_at_ms INTEGER NULL,
    expires_at TEXT NULL,
    expires_at_ms INTEGER NULL,
    source_type TEXT NOT NULL,
    source_ref TEXT NOT NULL DEFAULT '',
    bound_chat_id TEXT NULL,
    base_rev INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'needs_verification', 'applied', 'rejected')),
    conflict_flags_json TEXT NOT NULL DEFAULT '[]',
    warnings_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS execution_basis (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    project_id TEXT NULL,
    epoch INTEGER NOT NULL,
    ledger_rev INTEGER NOT NULL,
    stamp TEXT NOT NULL,
    action_name TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('allowed', 'denied')),
    reason_code TEXT NOT NULL DEFAULT 'OK',
    effective_rules_json TEXT NOT NULL,
    checked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS change_log (
    rev INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    op_type TEXT NOT NULL,
    actor_channel TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_ref TEXT NOT NULL DEFAULT '',
    bound_chat_id TEXT NULL,
    original_text TEXT NOT NULL,
    command_json TEXT NOT NULL,
    before_json TEXT NULL,
    after_json TEXT NOT NULL,
    warnings_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_sources (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('markdown', 'json', 'yaml', 'text', 'cron_manifest')),
    scope_hint TEXT NOT NULL DEFAULT 'global',
    registered_at TEXT NOT NULL
);
"""


def _apply_v1(conn: sqlite3.Connection, now_iso: str) -> None:
    conn.executescript(MIGRATION_V1_SQL)
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '1')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES ('ledger_rev', '0')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES ('default_tz', ?)",
        (DEFAULT_TZ_NAME,),
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at, description) "
        "VALUES (1, ?, 'Initial MuseLatch 0.2 single-ledger schema')",
        (now_iso,),
    )


def _apply_v2(conn: sqlite3.Connection, now_iso: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES ('export_seq', '0')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at, description) "
        "VALUES (2, ?, 'Add monotonic export_seq counter for same-rev snapshot ordering')",
        (now_iso,),
    )


def _apply_v3(conn: sqlite3.Connection, now_iso: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES ('db_purpose', 'standard')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at, description) "
        "VALUES (3, ?, 'Add persistent db_purpose marker (default standard for unmarked DBs)')",
        (now_iso,),
    )


def _apply_v4(conn: sqlite3.Connection, now_iso: str) -> None:
    """Upgrades proposals table to support 'withdrawn' status, request_id idempotency, and withdraw_reason."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS proposals_v4 (
            id TEXT PRIMARY KEY,
            target_scope TEXT NOT NULL,
            rule_id TEXT NULL,
            name TEXT NOT NULL,
            rule_key TEXT NOT NULL,
            raw_text TEXT NOT NULL,
            params_json TEXT NOT NULL DEFAULT '{}',
            is_temp INTEGER NOT NULL DEFAULT 0 CHECK (is_temp IN (0, 1)),
            locked INTEGER NOT NULL DEFAULT 0 CHECK (locked IN (0, 1)),
            effective_at TEXT NULL,
            effective_at_ms INTEGER NULL,
            expires_at TEXT NULL,
            expires_at_ms INTEGER NULL,
            source_type TEXT NOT NULL,
            source_ref TEXT NOT NULL DEFAULT '',
            bound_chat_id TEXT NULL,
            base_rev INTEGER NOT NULL,
            request_id TEXT NULL,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'needs_verification', 'applied', 'rejected', 'withdrawn')),
            withdraw_reason TEXT NOT NULL DEFAULT '',
            conflict_flags_json TEXT NOT NULL DEFAULT '[]',
            warnings_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        INSERT INTO proposals_v4 (
            id, target_scope, rule_id, name, rule_key, raw_text, params_json,
            is_temp, locked, effective_at, effective_at_ms, expires_at, expires_at_ms,
            source_type, source_ref, bound_chat_id, base_rev, request_id, status,
            withdraw_reason, conflict_flags_json, warnings_json, created_at, updated_at
        )
        SELECT
            id, target_scope, rule_id, name, rule_key, raw_text, params_json,
            is_temp, locked, effective_at, effective_at_ms, expires_at, expires_at_ms,
            source_type, source_ref, bound_chat_id, base_rev, NULL, status,
            '', conflict_flags_json, warnings_json, created_at, updated_at
        FROM proposals;

        DROP TABLE proposals;
        ALTER TABLE proposals_v4 RENAME TO proposals;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_proposals_request_id
            ON proposals(request_id) WHERE request_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_proposals_status_scope
            ON proposals(status, target_scope, rule_key);
        """
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at, description) "
        "VALUES (4, ?, 'Support proposal withdrawal, request_id idempotency, and dual-entry inbox')",
        (now_iso,),
    )



def _apply_v5(conn: sqlite3.Connection, now_iso: str) -> None:
    """Adds consumed_receipts table for single-use Ed25519 external approval receipt verification."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS consumed_receipts (
            receipt_id TEXT PRIMARY KEY,
            key_id TEXT NOT NULL,
            operation TEXT NOT NULL,
            target_hash TEXT NOT NULL,
            approver_channel TEXT NOT NULL,
            consumed_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_consumed_receipts_op ON consumed_receipts(operation, consumed_at);
        """
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at, description) "
        "VALUES (5, ?, 'Add consumed_receipts table for single-use cryptographic approval receipts')",
        (now_iso,),
    )


MIGRATIONS: list[tuple[int, str, Callable[[sqlite3.Connection, str], None]]] = [
    (1, "Initial MuseLatch 0.2 single-ledger schema", _apply_v1),
    (2, "Add monotonic export_seq counter for same-rev snapshot ordering", _apply_v2),
    (3, "Add persistent db_purpose marker (default standard for unmarked DBs)", _apply_v3),
    (4, "Support proposal withdrawal, request_id idempotency, and dual-entry inbox", _apply_v4),
    (5, "Add consumed_receipts table for single-use cryptographic approval receipts", _apply_v5),
]


def run_migrations(conn: sqlite3.Connection, tz_name: str = DEFAULT_TZ_NAME) -> int:
    """Applies all pending schema migrations in order and returns current version."""
    now_iso = dt_to_iso(now_dt(tz_name), tz_name)
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    applied: set[int] = set()
    if cur is not None:
        applied = {
            row[0] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
    for version, _desc, fn in MIGRATIONS:
        if version not in applied:
            fn(conn, now_iso)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
    return SCHEMA_VERSION
