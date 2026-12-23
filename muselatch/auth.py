"""Zero-dependency RFC 8032 Ed25519 cryptographic approval receipt module.

Used to verify formal write approvals issued by a trusted external entry point
(platform-authenticated backend or independent human-held signing key) without
relying on simulated auth flags or self-reported actor claims.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from typing import Any

from .errors import MuseLatchError
from .timeutil import dt_to_iso, dt_to_ms, now_dt, parse_explicit_time

# --- Pure-Python RFC 8032 Ed25519 (stdlib only) ---
_B = 256
_Q = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _Q - 2, _Q)) % _Q
_I = pow(2, (_Q - 1) // 4, _Q)


def _h(m: bytes) -> bytes:
    return hashlib.sha512(m).digest()


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _Q - 2, _Q)
    x = pow(xx, (_Q + 3) // 8, _Q)
    if (x * x - xx) % _Q != 0:
        x = (x * _I) % _Q
    if x % 2 != 0:
        x = _Q - x
    return x


_BY = (4 * pow(5, _Q - 2, _Q)) % _Q
_BX = _xrecover(_BY)
_BASE = (_BX % _Q, _BY % _Q, 1, (_BX * _BY) % _Q)
_IDENT = (0, 1, 1, 0)


def _edwards_add(
    p: tuple[int, int, int, int], q: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = ((y1 - x1) * (y2 - x2)) % _Q
    b = ((y1 + x1) * (y2 + x2)) % _Q
    c = (2 * _D * t1 * t2) % _Q
    d = (2 * z1 * z2) % _Q
    e = (b - a) % _Q
    f = (d - c) % _Q
    g = (d + c) % _Q
    h = (b + a) % _Q
    return ((e * f) % _Q, (g * h) % _Q, (f * g) % _Q, (e * h) % _Q)


def _scalarmult(p: tuple[int, int, int, int], e: int) -> tuple[int, int, int, int]:
    res = _IDENT
    addend = p
    while e > 0:
        if e & 1:
            res = _edwards_add(res, addend)
        addend = _edwards_add(addend, addend)
        e >>= 1
    return res


def _encodepoint(p: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = p
    zi = pow(z, _Q - 2, _Q)
    x = (x * zi) % _Q
    y = (y * zi) % _Q
    y_bytes = bytearray(y.to_bytes(32, "little"))
    if x & 1:
        y_bytes[31] |= 0x80
    return bytes(y_bytes)


def _decodepoint(s: bytes) -> tuple[int, int, int, int]:
    if len(s) != 32:
        raise ValueError("Invalid Ed25519 point length")
    y_bytes = bytearray(s)
    sign = (y_bytes[31] >> 7) & 1
    y_bytes[31] &= 0x7F
    y = int.from_bytes(y_bytes, "little")
    if y >= _Q:
        raise ValueError("Invalid Ed25519 y coordinate")
    x = _xrecover(y)
    if x == 0 and sign == 1:
        raise ValueError("Invalid Ed25519 point sign")
    if (x & 1) != sign:
        x = _Q - x
    p = (x, y, 1, (x * y) % _Q)
    # Check point lies on curve: -x^2 + y^2 == 1 + d*x^2*y^2 (mod q)
    if (-x * x + y * y - 1 - _D * x * x * y * y) % _Q != 0:
        raise ValueError("Point not on Ed25519 curve")
    return p


def _clamp_scalar(seed: bytes) -> tuple[int, bytes]:
    digest = _h(seed)
    a_bytes = bytearray(digest[:32])
    a_bytes[0] &= 248
    a_bytes[31] &= 127
    a_bytes[31] |= 64
    return int.from_bytes(a_bytes, "little"), digest[32:]


def generate_keypair() -> tuple[str, str]:
    """Returns (private_seed_b64, public_key_b64) for an Ed25519 keypair."""
    seed = secrets.token_bytes(32)
    a, _ = _clamp_scalar(seed)
    pub = _encodepoint(_scalarmult(_BASE, a))
    return (
        base64.urlsafe_b64encode(seed).decode("ascii"),
        base64.urlsafe_b64encode(pub).decode("ascii"),
    )


def public_key_from_private(private_seed_b64: str) -> str:
    seed = base64.urlsafe_b64decode(private_seed_b64.encode("ascii"))
    if len(seed) != 32:
        raise ValueError("Private seed must be 32 bytes")
    a, _ = _clamp_scalar(seed)
    pub = _encodepoint(_scalarmult(_BASE, a))
    return base64.urlsafe_b64encode(pub).decode("ascii")


def ed25519_sign(private_seed_b64: str, message: bytes) -> str:
    seed = base64.urlsafe_b64decode(private_seed_b64.encode("ascii"))
    if len(seed) != 32:
        raise ValueError("Private seed must be 32 bytes")
    a, prefix = _clamp_scalar(seed)
    pub = _encodepoint(_scalarmult(_BASE, a))
    r = int.from_bytes(_h(prefix + message), "little") % _L
    r_point = _encodepoint(_scalarmult(_BASE, r))
    k = int.from_bytes(_h(r_point + pub + message), "little") % _L
    s = (r + k * a) % _L
    sig = r_point + s.to_bytes(32, "little")
    return base64.urlsafe_b64encode(sig).decode("ascii")


def ed25519_verify(public_key_b64: str, message: bytes, signature_b64: str) -> bool:
    try:
        pub = base64.urlsafe_b64decode(public_key_b64.encode("ascii"))
        sig = base64.urlsafe_b64decode(signature_b64.encode("ascii"))
        if len(pub) != 32 or len(sig) != 64:
            return False
        r_bytes = sig[:32]
        s = int.from_bytes(sig[32:], "little")
        if s >= _L:
            return False
        a_point = _decodepoint(pub)
        r_point = _decodepoint(r_bytes)
        k = int.from_bytes(_h(r_bytes + pub + message), "little") % _L
        lhs = _scalarmult(_BASE, s)
        rhs = _edwards_add(r_point, _scalarmult(a_point, k))
        return _encodepoint(lhs) == _encodepoint(rhs)
    except Exception:
        return False


# --- Canonical Approval Receipt Helpers ---

RECEIPT_FORMAT = "muselatch-approval-receipt/v1"


def canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_operation_hash(operation: str, target_payload: dict[str, Any]) -> str:
    body = {"operation": str(operation), "target": target_payload}
    return "sha256:" + hashlib.sha256(canonical_json_bytes(body)).hexdigest()


def sign_approval_receipt(
    *,
    private_seed_b64: str,
    key_id: str,
    operation: str,
    target_payload: dict[str, Any],
    base_rev: int,
    approver_channel: str = "external_trusted_signer",
    ttl_seconds: int = 300,
    tz_name: str = "Asia/Shanghai",
    now_override: str | int | None = None,
    receipt_id: str | None = None,
) -> dict[str, Any]:
    """Signs a short-lived, single-use external approval receipt."""
    if now_override is not None:
        issued_iso, issued_ms = parse_explicit_time(now_override, tz_name)
        assert issued_iso is not None and issued_ms is not None
    else:
        dt = now_dt(tz_name)
        issued_iso = dt_to_iso(dt, tz_name)
        issued_ms = dt_to_ms(dt)
    ttl_ms = max(10, int(ttl_seconds)) * 1000
    expires_ms = issued_ms + ttl_ms
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    expires_iso = datetime.fromtimestamp(expires_ms / 1000.0, tz=timezone.utc).astimezone(ZoneInfo(tz_name)).isoformat(timespec="seconds")
    payload = {
        "format": RECEIPT_FORMAT,
        "receipt_id": receipt_id or f"rcpt_{secrets.token_hex(8)}",
        "key_id": str(key_id),
        "operation": str(operation),
        "target_hash": compute_operation_hash(operation, target_payload),
        "base_rev": int(base_rev),
        "approver_channel": str(approver_channel),
        "issued_at": issued_iso,
        "issued_at_ms": issued_ms,
        "expires_at": expires_iso,
        "expires_at_ms": expires_ms,
    }
    sig = ed25519_sign(private_seed_b64, canonical_json_bytes(payload))
    return {**payload, "signature": sig}


def verify_approval_receipt_structure(
    receipt: dict[str, Any],
    *,
    expected_key_id: str,
    trusted_public_key_b64: str,
    expected_operation: str,
    expected_target_payload: dict[str, Any],
    expected_base_rev: int,
    now_ms: int,
) -> dict[str, Any]:
    """Verifies cryptographic signature, binding, expiry, and format of a receipt."""
    if not isinstance(receipt, dict):
        raise MuseLatchError("AUTH_REQUIRED", "外部批准凭证格式无效（必须为 JSON 对象）。")
    if receipt.get("format") != RECEIPT_FORMAT:
        raise MuseLatchError(
            "AUTH_REQUIRED",
            f"外部批准凭证格式不受支持：{receipt.get('format')!r}。",
        )
    sig = receipt.get("signature")
    if not isinstance(sig, str) or not sig:
        raise MuseLatchError("AUTH_REQUIRED", "外部批准凭证缺少签名。")
    if str(receipt.get("key_id") or "") != str(expected_key_id):
        raise MuseLatchError(
            "AUTH_REQUIRED",
            f"外部批准凭证的签发密钥 ID（{receipt.get('key_id')!r}）与当前规则库登记的可信公钥不匹配。",
            details={"expected_key_id": expected_key_id, "actual_key_id": receipt.get("key_id")},
        )
    if str(receipt.get("operation") or "") != str(expected_operation):
        raise MuseLatchError(
            "AUTH_REQUIRED",
            f"外部批准凭证的操作类型（{receipt.get('operation')!r}）与当前请求（{expected_operation!r}）不一致。",
        )
    if int(receipt.get("base_rev", -1)) != int(expected_base_rev):
        raise MuseLatchError(
            "STALE",
            f"外部批准凭证绑定的基准版本（rev={receipt.get('base_rev')}）已落后或不一致，当前账本版本为 rev={expected_base_rev}。",
            details={"receipt_base_rev": receipt.get("base_rev"), "current_rev": expected_base_rev},
        )
    expected_hash = compute_operation_hash(expected_operation, expected_target_payload)
    if str(receipt.get("target_hash") or "") != expected_hash:
        raise MuseLatchError(
            "AUTH_REQUIRED",
            "外部批准凭证绑定的目标内容希与当前操作不一致，已拒绝执行（防篡改）。",
            details={"expected_target_hash": expected_hash, "actual_target_hash": receipt.get("target_hash")},
        )
    expires_at_ms = int(receipt.get("expires_at_ms", 0))
    issued_at_ms = int(receipt.get("issued_at_ms", 0))
    if now_ms > expires_at_ms:
        raise MuseLatchError(
            "AUTH_REQUIRED",
            "外部批准凭证已过期，请从可信入口重新签发。",
            details={"expires_at": receipt.get("expires_at"), "now_ms": now_ms},
        )
    if issued_at_ms > now_ms + 60_000:
        raise MuseLatchError(
            "AUTH_REQUIRED",
            "外部批准凭证签发时间晚于当前时钟超过允许漂移，已拒绝。",
        )
    unsigned = {k: v for k, v in receipt.items() if k != "signature"}
    if not ed25519_verify(trusted_public_key_b64, canonical_json_bytes(unsigned), sig):
        raise MuseLatchError(
            "AUTH_REQUIRED",
            "外部批准凭证的 Ed25519 签名验证失败，已拒绝正式写入。",
        )
    return {
        "receipt_id": str(receipt["receipt_id"]),
        "key_id": str(receipt["key_id"]),
        "operation": str(receipt["operation"]),
        "target_hash": expected_hash,
        "approver_channel": str(receipt.get("approver_channel") or "external_trusted_signer"),
        "issued_at": str(receipt.get("issued_at") or ""),
        "expires_at": str(receipt.get("expires_at") or ""),
    }
