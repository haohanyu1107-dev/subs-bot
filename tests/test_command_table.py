#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命令表一致性测试：☰ 菜单里每条命令都必须有 handler。"""
import os
import re
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="cmd-table-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import bot  # noqa: E402

FAIL = 0


def check(name, cond, detail=""):
    global FAIL
    print(("  ✅ " if cond else "  ❌ ") + name)
    if not cond:
        FAIL += 1
        if detail:
            print(f"     {detail}")


app = bot.build_app()
missing = bot.check_command_table(app)

names = [c for c, _ in bot.BOT_COMMANDS]
check("菜单命令无重复", len(names) == len(set(names)), str([n for n in names if names.count(n) > 1]))
check("命令名符合 Telegram 规范",
      all(re.fullmatch(r"[a-z0-9_]{1,32}", n) for n in names),
      str([n for n in names if not re.fullmatch(r"[a-z0-9_]{1,32}", n)]))
check("描述不为空且不超 256 字",
      all(d and len(d) <= 256 for _, d in bot.BOT_COMMANDS),
      str([c for c, d in bot.BOT_COMMANDS if not d or len(d) > 256]))
check("☰ 里没有死命令（全部有 handler）", missing == [], str(missing))
check("/help 文案里提到的命令都已注册",
      all(n in {c for c, _ in bot.BOT_COMMANDS} for n in ("rule", "ping", "auto", "token", "ad", "route")),
      "")

print(f"\n{'✅ 全部通过' if not FAIL else '❌ 有失败'}")
sys.exit(1 if FAIL else 0)
