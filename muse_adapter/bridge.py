"""Muse platform adapter bridging Muse actions, desensitized cron manifests, and space sync.

Design boundary:
- Core ledger (muselatch/) has zero Muse-specific code.
- This adapter prepares payloads for Muse's platform actions (read-only space sync),
  without assuming the space can directly read local workspace files.
- Under shared Ubuntu system identity, identity isolation cannot be enforced locally;
  unverified chat requests are routed to propose() rather than direct apply().
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from muselatch.errors import MuseLatchError
from muselatch.store import RuleStore
from muselatch.sync import apply_snapshot_to_space_cache, export_snapshot


class MuseSpaceAdapter:
    """Thin adapter for Muse to drive MuseLatch 0.2.2 safely."""

    def __init__(self, store: RuleStore, cache_path: str | Path | None = None) -> None:
        self.store = store
        self.cache_path = Path(cache_path) if cache_path else None

    def stage_unverified_chat_proposal(
        self,
        *,
        chat_id: str,
        target: str,
        rule_key: str,
        raw_text: str,
        params: dict[str, Any] | None = None,
        expires_at: str | None = None,
        source_ref: str = "",
    ) -> dict[str, Any]:
        """Stages a chat-originated proposal safely without activating it.

        Because all Muse chats share the same Ubuntu system identity, proposals
        never self-approve into active rules; formal apply requires explicit
        external authorization.
        """
        chats = self.store.list_chats()
        chat = next((c for c in chats if c["id"] == chat_id), None)
        if chat is None:
            raise MuseLatchError("NOT_FOUND", f"对话未登记：{chat_id}")
        if target == "project":
            if not chat["project_id"]:
                raise MuseLatchError("BAD_SCOPE", f"对话 {chat_id} 尚未绑定项目，无法提议项目规则。")
            scope = f"p:{chat['project_id']}"
        elif target == "chat":
            scope = f"c:{chat['id']}:{chat['epoch']}"
        else:
            raise MuseLatchError("BAD_SCOPE", "对话提议仅允许 target='chat' 或 target='project'。")

        return self.store.propose(
            scope=scope,
            rule_key=rule_key,
            raw_text=raw_text,
            params=params,
            is_temp=bool(expires_at),
            expires_at=expires_at,
            source_type="chat_proposal",
            source_ref=source_ref or f"muse_chat:{chat_id}",
            bound_chat_id=chat_id,
            needs_verification=True,
        )

    def sync_readonly_snapshot(
        self,
        *,
        action_writer: Callable[[dict[str, Any]], None] | None = None,
        now: str | int | datetime | None = None,
    ) -> dict[str, Any]:
        """Exports a read-only snapshot and pushes it via Muse's space action callback.

        0.2.2 Deduplication:
        - Compares `content_digest` against the local cache (excluding volatile
          export_seq / timestamps). When display content is unchanged and the
          cache is NOT marked `possibly_stale`, skips invoking `action_writer`
          and returns `status='noop_unchanged', pushed=False`.
        - Still pushes whenever a temp rule crosses its activation/expiry boundary,
          pending proposals change, or the cache needs recovery from `possibly_stale=True`.
        - On `action_writer` failure, retains the last complete valid cache marked
          `possibly_stale=True` and raises `SYNC_FAILED`.
        """
        prev = None
        if self.cache_path and self.cache_path.is_file():
            try:
                prev = json.loads(self.cache_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                prev = None

        snapshot = export_snapshot(self.store, prev_snapshot=prev, now=now)
        if snapshot["incremental"].get("mode") == "unchanged" or not snapshot["incremental"].get(
            "changed", True
        ):
            return {
                "status": "noop_unchanged",
                "pushed": False,
                "ledger_rev": snapshot["ledger_rev"],
                "export_seq": snapshot["export_seq"],
                "snapshot_digest": snapshot["snapshot_digest"],
                "content_digest": snapshot["content_digest"],
                "possibly_stale": False,
            }

        if action_writer is not None:
            try:
                action_writer(snapshot)
            except Exception as exc:
                if self.cache_path:
                    try:
                        apply_snapshot_to_space_cache(
                            self.cache_path, snapshot, simulate_failure=True
                        )
                    except MuseLatchError:
                        pass
                raise MuseLatchError(
                    "SYNC_FAILED",
                    f"调用空间 action 同步失败：{exc}（已保留上次完整快照并标明可能过期）。",
                ) from exc

        did_push = action_writer is not None
        if self.cache_path:
            cache_res = apply_snapshot_to_space_cache(self.cache_path, snapshot)
            return {
                **cache_res,
                "pushed": did_push,
                "local_cache_updated": True,
                "delivery_mode": "remote_and_local" if did_push else "local_cache_only",
                "snapshot_digest": snapshot["snapshot_digest"],
                "content_digest": snapshot["content_digest"],
            }
        return {
            "status": "pushed_only" if did_push else "exported_only",
            "pushed": did_push,
            "local_cache_updated": False,
            "delivery_mode": "remote_only" if did_push else "exported_only",
            "ledger_rev": snapshot["ledger_rev"],
            "export_seq": snapshot["export_seq"],
            "snapshot_digest": snapshot["snapshot_digest"],
            "content_digest": snapshot["content_digest"],
        }

    def stage_space_proposal(
        self,
        *,
        scope: str,
        rule_key: str,
        raw_text: str,
        name: str | None = None,
        params: dict[str, Any] | None = None,
        expires_at: str | None = None,
        effective_at: str | None = None,
        base_rev: int | None = None,
        request_id: str | None = None,
        source_ref: str = "space_ui",
    ) -> dict[str, Any]:
        """Stages a verbatim space-UI proposal and reads it back from the single ledger."""
        return self.store.propose(
            scope=scope,
            rule_key=rule_key,
            name=name,
            raw_text=raw_text,
            params=params,
            is_temp=bool(expires_at),
            effective_at=effective_at,
            expires_at=expires_at,
            source_type="space_proposal",
            source_ref=source_ref,
            needs_verification=True,
            base_rev=base_rev,
            request_id=request_id,
        )

    def withdraw_proposal(self, proposal_id: str, *, reason: str = "") -> dict[str, Any]:
        return self.store.withdraw_proposal(proposal_id, reason=reason)
