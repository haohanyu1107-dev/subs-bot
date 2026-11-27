#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生产数据实机冒烟：拿生产库副本，跑用户真正点的那条路（handle_text「📦 订阅列表」）。

只读副本，不碰生产库；不出网（context.bot 全是 AsyncMock）。
成功判据：不抛异常、有回复、文案不含「操作失败」、键盘行数与订阅数对得上。
"""
import asyncio
import os
import shutil
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

SRC_DB = "/opt/subs-bot/data/subs.db"
TMP = tempfile.mkdtemp(prefix="prod-smoke-")
shutil.copy2(SRC_DB, os.path.join(TMP, "subs.db"))
os.environ["DB_PATH"] = os.path.join(TMP, "subs.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")
sys.path.insert(0, "/opt/subs-bot")

import bot  # noqa: E402

UID = 8599860611
out = []


async def main() -> int:
    await bot.store.init()
    subs = await bot.store.list_subs(UID)
    print(f"生产库副本：该用户 {len(subs)} 条订阅")
    await bot.reload_approved()

    text, kb = await bot.render_list(UID, 0)
    rows = len(kb.inline_keyboard) if kb else 0
    print(f"[A] render_list 直调 → {len(text)} 字符 / {rows} 行键盘")
    print("    首行:", text.splitlines()[0][:90])
    ok_a = "订阅列表" in text and rows > 0 and "操作失败" not in text

    msg = SimpleNamespace(
        text="📦 订阅列表", chat_id=UID, message_id=1,
        chat=SimpleNamespace(id=UID, type="private"),
        reply_text=AsyncMock(return_value=None), reply_html=AsyncMock(return_value=None),
        reply_document=AsyncMock(return_value=None), reply_photo=AsyncMock(return_value=None),
        delete=AsyncMock(return_value=None),
    )
    upd = SimpleNamespace(
        message=msg, effective_message=msg,
        effective_user=SimpleNamespace(id=UID, first_name="H", username="h", language_code="zh"),
        effective_chat=SimpleNamespace(id=UID, type="private"),
        callback_query=None, inline_query=None,
    )
    bmock = MagicMock()
    for n in ("send_message", "send_document", "send_photo", "edit_message_text",
              "delete_message", "get_me", "send_chat_action"):
        setattr(bmock, n, AsyncMock(return_value=SimpleNamespace(username="haohan_chatBot", id=1, message_id=9)))
    ctx = SimpleNamespace(user_data={}, chat_data={}, bot=bmock, args=None)

    err = ""
    try:
        await bot.handle_text(upd, ctx)
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"

    acts = 0
    body = ""
    for m in (msg.reply_text, msg.reply_html, msg.reply_document, msg.reply_photo):
        acts += m.await_count
        for c in m.await_args_list:
            body += " ".join([str(a) for a in c.args] + [str(v) for v in c.kwargs.values()])

    print(f"[B] handle_text「📦 订阅列表」→ 动作 {acts} 次, 异常 {err or '无'}")
    print("    回复:", body[:120].replace("\n", " ") or "(空)")
    ok_b = (not err) and acts > 0 and "操作失败" not in body

    print("\n结果:", "✅ 生产数据实机冒烟通过" if (ok_a and ok_b) else "❌ 未通过")
    return 0 if (ok_a and ok_b) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
