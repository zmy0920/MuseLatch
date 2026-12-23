#!/usr/bin/env python3
"""MuseLatch 独立外部可信签批器（人类侧离线签名工具，零第三方依赖）.

安全定位：
- 当 Muse 平台本身尚未提供独立于共享 workspace 的可信身份签发服务时，
  由人类在独立终端（或独立操作系统用户）持有 Ed25519 私钥，对规则库生成的
  Canonical Approval Challenge 签发短期、单次、防篡改的批准凭证（Receipt）。
- 规则库内只保存对应的 Ed25519 公钥（trusted_approver_pubkey），私钥绝不进入
  AI workspace 或数据库。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from muselatch.auth import generate_keypair, public_key_from_private, sign_approval_receipt


def _cmd_keygen(args: argparse.Namespace) -> int:
    priv, pub = generate_keypair()
    out_path = Path(args.out_priv).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists() and not args.force:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"私钥文件已存在：{out_path}（如确需覆盖请显式加 --force）",
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 1
    payload = {
        "key_id": args.key_id,
        "algorithm": "Ed25519",
        "private_seed_b64": priv,
        "public_key_b64": pub,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(out_path, 0o600)
    except OSError:
        pass
    print(
        json.dumps(
            {
                "ok": True,
                "key_id": args.key_id,
                "private_key_file": str(out_path),
                "public_key_b64": pub,
                "next_step": (
                    f"请仅将公钥登记到规则库（切勿把私钥放进 AI workspace）："
                    f"python3 -B muselatch_cli.py --db ~/.muselatch/muselatch.db init "
                    f"--approver-key-id {args.key_id} --approver-pubkey {pub}"
                ),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_sign(args: argparse.Namespace) -> int:
    priv_path = Path(args.priv).expanduser()
    if not priv_path.is_file():
        print(json.dumps({"ok": False, "error": f"找不到私钥文件：{priv_path}"}, ensure_ascii=False), file=sys.stderr)
        return 1
    key_doc = json.loads(priv_path.read_text(encoding="utf-8"))
    priv_seed = key_doc["private_seed_b64"]
    key_id = args.key_id or key_doc.get("key_id")
    if not key_id:
        print(json.dumps({"ok": False, "error": "缺少 key_id"}, ensure_ascii=False), file=sys.stderr)
        return 1

    if args.challenge_file:
        challenge: dict[str, Any] = json.loads(Path(args.challenge_file).read_text(encoding="utf-8"))
    elif args.challenge_json:
        challenge = json.loads(args.challenge_json)
    else:
        challenge = json.loads(sys.stdin.read())

    # Allow passing either the raw challenge object or an API response envelope containing approval_challenge
    if "approval_challenge" in challenge and isinstance(challenge["approval_challenge"], dict):
        challenge = challenge["approval_challenge"]
    elif "data" in challenge and isinstance(challenge["data"], dict) and "operation" in challenge["data"]:
        challenge = challenge["data"]

    receipt = sign_approval_receipt(
        private_seed_b64=priv_seed,
        key_id=str(key_id),
        operation=str(challenge["operation"]),
        target_payload=dict(challenge["target_payload"]),
        base_rev=int(challenge["base_rev"]),
        approver_channel=args.channel,
        ttl_seconds=args.ttl,
    )
    out = json.dumps(receipt, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(out + "\n", encoding="utf-8")
    print(out)
    return 0


def _cmd_pubkey(args: argparse.Namespace) -> int:
    priv_path = Path(args.priv).expanduser()
    key_doc = json.loads(priv_path.read_text(encoding="utf-8"))
    pub = public_key_from_private(key_doc["private_seed_b64"])
    print(json.dumps({"ok": True, "key_id": key_doc.get("key_id"), "public_key_b64": pub}, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MuseLatch 外部人类侧 Ed25519 签批器（零依赖）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_kg = sub.add_parser("keygen", help="生成人类侧 Ed25519 密钥对（私钥仅存于本机受保护路径）")
    p_kg.add_argument("--key-id", default="human-approver-01")
    p_kg.add_argument("--out-priv", required=True, help="私钥保存路径（建议存于 AI workspace 之外，权限 0600）")
    p_kg.add_argument("--force", action="store_true")

    p_sg = sub.add_parser("sign", help="对规则库输出的批准挑战 JSON 签发一次性外部批准凭证")
    p_sg.add_argument("--priv", required=True, help="人类侧私钥文件路径")
    p_sg.add_argument("--key-id", default=None)
    p_sg.add_argument("--challenge-json", default=None)
    p_sg.add_argument("--challenge-file", default=None)
    p_sg.add_argument("--channel", default="human_offline_terminal")
    p_sg.add_argument("--ttl", type=int, default=300, help="凭证有效期（秒，默认 300）")
    p_sg.add_argument("--out", default=None, help="可选：同时写入凭证 JSON 文件")

    p_pk = sub.add_parser("pubkey", help="从私钥文件导出对应公钥")
    p_pk.add_argument("--priv", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "keygen":
        return _cmd_keygen(args)
    if args.cmd == "sign":
        return _cmd_sign(args)
    if args.cmd == "pubkey":
        return _cmd_pubkey(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
