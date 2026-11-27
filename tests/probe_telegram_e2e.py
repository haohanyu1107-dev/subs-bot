#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真实 Telegram 端到端探针（自检用，不留痕）。

验三件事：token 有效、到 api.telegram.org 的出网通、bot 真能往管理员私聊投递。
消息发完立即 deleteMessage 删掉，不污染会话。
"""
import asyncio
import os
import sys
import time
from pathlib import Path

ROOT = Path("/opt/subs-bot")
sys.path.insert(0, str(ROOT))
for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())

from telegram import Bot  # noqa: E402
from telegram.constants import ParseMode  # noqa: E402
from telegram.error import TelegramError  # noqa: E402


async def main() -> int:
    token = os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
    admin = int(os.environ["ALLOWED_USER_IDS"].split(",")[0])
    ts = time.strftime("%H:%M:%S")
    ok, msg_id = False, None
    bot = Bot(token)
    try:
        async with bot:
            me = await bot.get_me()
            print(f"[1] getMe → @{me.username} (id={me.id})")
            m = await bot.send_message(
                chat_id=admin,
                text=f"🩺 <b>自检</b> {ts}\n启动重试补丁部署验证：本消息 2 秒后自动删除。",
                parse_mode=ParseMode.HTML,
            )
            msg_id = m.message_id
            print(f"[2] sendMessage → ok, message_id={msg_id}, chat={m.chat.id}")
            await asyncio.sleep(2)
            await bot.delete_message(chat_id=admin, message_id=msg_id)
            print("[3] deleteMessage → ok（已删除，会话不留痕）")
            ok = True
    except TelegramError as exc:
        print(f"[x] TelegramError: {type(exc).__name__}: {exc}")
    finally:
        if msg_id and not ok:
            try:
                async with Bot(token) as b2:
                    await b2.delete_message(chat_id=admin, message_id=msg_id)
                    print("[!] 异常路径已回收消息")
            except Exception as e:  # noqa: BLE001
                print(f"[!] 回收失败（请手动删除 message_id={msg_id}）: {e}")
    print("结果:", "✅ 端到端通" if ok else "❌ 失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
