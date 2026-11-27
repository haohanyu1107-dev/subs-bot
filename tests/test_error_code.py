#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""错误码 + 管理员故障推送（on_error）回归。

用户截图里的「⚠️ 操作失败」这条提示，以前不带任何可追踪信息。
这个测试锁定三条契约：
  1) 错误码稳定：同类型同消息恒等、不同故障不同码、重启后不变（crc32，非内置 hash）；
  2) 用户提示里带码（用户截图即可对号）；
  3) 管理员只收首条：同码窗口内不重复推，不同码各自推，进程内预算有限。
"""
import os
import sys
import tempfile
import zlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

TMP = tempfile.mkdtemp(prefix="err-code-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import asyncio  # noqa: E402

import bot  # noqa: E402

FAIL = 0
OK = 0


def check(name, cond, detail=""):
    global FAIL, OK
    if cond:
        OK += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}")
        if detail:
            print(f"     {detail}")


def make_update(user_id=8599860611, text="/start"):
    """用 SimpleNamespace 冒充 Update：on_error 里是 `isinstance(update, Update)`，
    测试开头把 bot.Update 打成元组把这类假对象算进去，才能走到「回复用户」分支。
    （PTB 的 Message 有 __slots__，无法在实例上挂 AsyncMock。）"""
    msg = SimpleNamespace(
        text=text,
        chat_id=user_id,
        reply_text=AsyncMock(return_value=None),
        reply_html=AsyncMock(return_value=None),
    )
    q = SimpleNamespace(data="sub:open:1:0", answer=AsyncMock(return_value=None))
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_message=msg,
        effective_chat=SimpleNamespace(id=user_id),
        callback_query=q,
        inline_query=None,
    ), msg


def make_context(err, sent):
    async def send_message(chat_id=None, text=None, **kw):
        sent.append((chat_id, text))
        return None

    bot_stub = SimpleNamespace(send_message=send_message, send_photo=AsyncMock())
    return SimpleNamespace(error=err, bot=bot_stub)


async def main():
    _real_update = bot.Update
    bot.Update = (_real_update, SimpleNamespace)   # 让假 Update 也进 isinstance
    try:
        return await _main()
    finally:
        bot.Update = _real_update
        _ERR_CLOSE = getattr(bot, "store", None)
        if _ERR_CLOSE is not None:
            with __import__("contextlib").suppress(Exception):
                await _ERR_CLOSE.close()


async def _main():
    # 1) 错误码契约
    a = bot.err_code(ValueError("boom"))
    b = bot.err_code(ValueError("boom"))
    c = bot.err_code(ValueError("boom2"))
    d = bot.err_code(NameError("name 'eff_used' is not defined"))
    check("同类型同消息码稳定", a == b, f"{a} != {b}")
    check("不同消息不同码", a != c, f"{a} == {c}")
    check("码形如 E-XXXXXX", len(a) == 8 and a.startswith("E-"), a)
    expect = "E-%06X" % (zlib.crc32(b"ValueError|boom") & 0xFFFFFF)
    check("重启不变（crc32 而非内置 hash）", a == expect, f"got {a}, want {expect}")
    check("NameError 也能算码", d.startswith("E-") and d != a, d)

    # 2) + 3) on_error 端到端
    sent = []
    upd, msg = make_update()
    ctx = make_context(ValueError("boom"), sent)
    await bot.on_error(upd, ctx)
    check("用户收到失败提示", msg.reply_text.await_count == 1)
    text = msg.reply_text.await_args.args[0] if msg.reply_text.await_args else ""
    check("提示里带错误码", a in text, text)
    check("提示保持原文案", "操作失败" in text and "管理员" in text, text)
    check("管理员收到首条", len(sent) == 1, str(sent))
    admin_text = sent[0][1] if sent else ""
    check("管理员消息带码与载荷", a in admin_text and "sub:open:1:0" in admin_text, admin_text[:200])

    # 同码 10 分钟内不重复推
    upd2, _ = make_update(text="/start")
    await bot.on_error(upd2, make_context(ValueError("boom"), sent))
    check("同码窗口内不重复推送", len(sent) == 1, f"sent={len(sent)}")

    # 不同码各自推
    upd3, _ = make_update()
    await bot.on_error(upd3, make_context(NameError("name 'eff_total' is not defined"), sent))
    check("不同码分别推送", len(sent) == 2, f"sent={len(sent)}")

    # not-modified 属正常现象，不该报错打扰
    upd4, msg4 = make_update()
    await bot.on_error(upd4, make_context(Exception("Bad Request: message is not modified"), sent))
    check("not-modified 静默", msg4.reply_text.await_count == 0 and len(sent) == 2)

    # 预算耗尽后不再打扰管理员，但用户提示与日志照旧
    bot._ERR_NOTIFY_BUDGET[0] = 0
    sent.clear()
    upd5, msg5 = make_update()
    await bot.on_error(upd5, make_context(RuntimeError("budget"), sent))
    check("预算耗尽不推管理员", len(sent) == 0, str(sent))
    check("预算耗尽用户仍有提示", msg5.reply_text.await_count == 1)

    print(f"\n=== 错误可观测性: {OK} 通过 / {FAIL} 失败 ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
