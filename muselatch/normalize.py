"""Identifier, rule key normalization, and verbatim text validation."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from .errors import MuseLatchError

_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WS_RE = re.compile(r"\s+")


def validate_id(value: str, field: str = "id") -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise MuseLatchError(
            "BAD_ID",
            f"字段 {field} 的值「{value}」格式无效。",
            details={"field": field, "value": value},
        )
    return value


def validate_verbatim_text(value: str, max_len: int = 6000, field: str = "raw_text") -> str:
    """Validates user original text WITHOUT rewriting, trimming, or normalizing it."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > max_len
        or _CTRL_RE.search(value)
    ):
        raise MuseLatchError(
            "BAD_TEXT",
            f"字段 {field} 为空、超长（上限 {max_len}）或包含非法控制字符。",
            details={"field": field, "max_len": max_len},
        )
    return value


def normalize_key(value: str) -> str:
    """Normalizes rule key (NFKC, trim, collapse whitespace, lowercase)."""
    validate_verbatim_text(value, max_len=64, field="rule_key")
    return _WS_RE.sub(" ", unicodedata.normalize("NFKC", value).strip()).lower()


def normalize_text_for_dedupe(value: str) -> str:
    """Normalized form used ONLY for duplicate detection; never persisted as user text."""
    return _WS_RE.sub(" ", unicodedata.normalize("NFKC", value).strip()).lower()


def validate_params(params: Any) -> dict[str, Any]:
    """Validates optional structured parameters as a JSON-serializable dict."""
    if params is None:
        return {}
    if isinstance(params, str):
        if not params.strip():
            return {}
        try:
            params = json.loads(params)
        except json.JSONDecodeError as exc:
            raise MuseLatchError("BAD_PARAMS", f"结构化参数 JSON 解析失败：{exc}") from exc
    if not isinstance(params, dict):
        raise MuseLatchError("BAD_PARAMS")
    try:
        json.dumps(params, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise MuseLatchError("BAD_PARAMS", f"结构化参数不可序列化：{exc}") from exc
    return params


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def chat_scope(chat_id: str, epoch: int) -> str:
    return f"c:{chat_id}:{epoch}"
