#!/usr/bin/env python3
"""MuseLatch 0.3.0-rc3 普通用户图形一键启动器（免命令行，自动建库并打开浏览器）."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from muselatch_web import main as web_main


def main() -> int:
    db_path = os.environ.get("MUSELATCH_DB", str(Path.home() / ".muselatch" / "muselatch.db"))
    port = os.environ.get("MUSELATCH_PORT", "8765")
    argv = ["--db", db_path, "--host", "127.0.0.1", "--port", str(port), "--open-browser"]
    return web_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
