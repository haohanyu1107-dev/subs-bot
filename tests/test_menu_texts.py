#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""键盘按钮 ↔ 菜单文案一致性测试（防「点按钮没反应」漂移）。"""
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="menu-texts-")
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
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f" {detail}"))
    if not cond:
        FAIL += 1


labels = [b.text for row in bot.MAIN_KB.keyboard for b in row]
check("MAIN_KB 至少 10 个按钮", len(labels) >= 10, str(len(labels)))
check("每个按钮文案都在 MENU_TEXTS 里", all(t in bot.MENU_TEXTS for t in labels),
      str([t for t in labels if t not in bot.MENU_TEXTS]))
check("去 emoji 变体也被收录（订阅列表）", "订阅列表" in bot.MENU_TEXTS)
check("没有漏掉的按钮", bot.menu_texts_missing() == [], str(bot.menu_texts_missing()))
check("别名仍在（导出/lock）", {"📦 导出", "lock"} <= bot.MENU_TEXTS)
check("非按钮文本不会误判", "https://example.com/sub" not in bot.MENU_TEXTS)

print(f"\n{'✅ 全部通过' if not FAIL else '❌ 有失败'}")
sys.exit(1 if FAIL else 0)
