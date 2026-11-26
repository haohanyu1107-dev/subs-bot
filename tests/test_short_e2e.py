#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""短链直出改造 —— TG 侧端到端模拟（PY-12 附加）。

用 mock 的 callback query 走完整 on_callback 流程，验证用户点选客户端后
实际收到的消息：直接给出短链 + 复制按钮 + 一键导入深链。

覆盖：
  1) agg:fmt:cmfa  → 短链 target 带 /clash 后缀、消息含深链、按钮含复制
  2) agg:fmt:smart → target 无后缀（UA 自适应）、无深链
  3) sub:shortpick:<id>:clash → 本条订阅短链直出
  4) collect:fmt 合集路径

用法: cd /opt/subs-bot && .venv/bin/python tests/test_short_e2e.py
"""
import asyncio
import json
import re
import os
import shutil
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="short-e2e-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

_mod = os.environ.get("BOT_MODULE_PATH")
if _mod:
    import importlib.util
    _moddir = os.path.dirname(os.path.abspath(_mod))
    sys.path.insert(0, _moddir)
    spec = importlib.util.spec_from_file_location("bot", _mod)
    bot = importlib.util.module_from_spec(spec)
    sys.modules["bot"] = bot
    spec.loader.exec_module(bot)
else:
    import bot

PASS = FAIL = 0


def ok(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", name)
    else:
        FAIL += 1
        print("  FAIL", name, "::", str(extra)[:300])


UID = 8599860611


class FakeMessage:
    def __init__(self):
        self.sent = []

    async def reply_html(self, text, **kw):
        self.sent.append({"text": text, **kw})

    async def reply_text(self, text, **kw):
        self.sent.append({"text": text, **kw})


class FakeQuery:
    def __init__(self):
        self.data = ""
        self.answers = []
        self.edits = []
        self.message = FakeMessage()

    async def answer(self, text="", **kw):
        self.answers.append({"text": text, **kw})

    async def edit_message_text(self, text, **kw):
        self.edits.append({"text": text, **kw})

    async def edit_message_reply_markup(self, **kw):
        pass


class FakeUpdate:
    def __init__(self, data):
        self.callback_query = FakeQuery()
        self.callback_query.data = data
        self.effective_user = type("U", (), {"id": UID})()
        self.effective_message = self.callback_query.message
        self.message = self.callback_query.message


class FakeContext:
    def __init__(self):
        self.user_data = {}


async def main():
    print("module under test:", getattr(bot, "__file__", "?"))

    # 数据准备：一条订阅（含节点）+ 一条合集节点
    sub = await bot.store.add_sub(UID, "测试订阅", "")
    sub_id = int(sub["id"])
    node = {"name": "HK-1", "type": "vless", "server": "h1.probe-host.net",
            "port": 443, "uuid": "11111111-1111-1111-1111-111111111111"}
    await bot.store.update_sub(UID, sub_id, nodes_json=json.dumps([node]))
    await bot.add_nodes_to_collect(UID, [f"vless://u1@h2.probe-host.net:443?type=tcp#n1"])
    await bot.reload_approved()

    async def run(data):
        up = FakeUpdate(data)
        await bot.on_callback(up, FakeContext())
        return up.callback_query

    # ── [1] agg:fmt:cmfa ──
    print("\n[1] agg:fmt:cmfa")
    q = await run("agg:fmt:cmfa")
    ok(len(q.message.sent) == 1, "发出 1 条消息", len(q.message.sent))
    msg = q.message.sent[0]
    text = msg["text"]
    kb = msg["reply_markup"]
    ok("Clash Meta 安卓" in text, "标题含客户端名", text[:120])
    ok("/s/" in text, "正文含短链")
    ok("clashmeta://install-config" in text, "正文含 CMFA 深链")
    row0 = kb.inline_keyboard[0][0]
    ok(row0.copy_text is not None, "复制按钮存在")
    # strip('</code>') removes c/o/d/e from random codes, causing flaky failures.
    # Extract the URL-safe code without modifying its characters.
    code = re.search(r"/s/([A-Za-z0-9_-]+)", text).group(1)
    row = await bot.store.get_short(code)
    ok(row is not None and row["target_url"].endswith("/clash"),
       "短链 target 带 /clash 后缀", row and row["target_url"])

    # ── [2] agg:fmt:smart ──
    print("\n[2] agg:fmt:smart")
    q = await run("agg:fmt:smart")
    msg = q.message.sent[0]
    text = msg["text"]
    ok("智能适配" in text, "标题 = 智能适配（修复前是 Clash Meta）", text[:100])
    ok("📲" not in text, "smart 无深链（预期）")
    code = re.search(r"/s/([A-Za-z0-9_-]+)", text).group(1)
    row = await bot.store.get_short(code)
    # Assert the exact opaque token target, not merely the presence of /agg/.
    from urllib.parse import urlsplit
    token = await bot.store.get_or_create_agg_token(UID)
    ok(row is not None and urlsplit(row["target_url"]).path == f"/agg/{token}",
       "短链 target = 无后缀聚合令牌地址", row and row["target_url"])

    # ── [3] sub:shortpick:<id>:clash ──
    print("\n[3] sub:shortpick:clash")
    q = await run(f"sub:shortpick:{sub_id}:clash")
    msg = q.message.sent[0]
    text = msg["text"]
    ok("Clash Meta" in text, "标题含格式名")
    ok("/s/" in text, "正文含短链")
    code = re.search(r"/s/([A-Za-z0-9_-]+)", text).group(1)
    row = await bot.store.get_short(code)
    ok(row is not None and row["target_url"].endswith("/clash"), "短链 target 带 /clash", row and row["target_url"])
    kb = msg["reply_markup"]
    ok(kb.inline_keyboard[0][0].copy_text is not None, "复制按钮存在")

    # ── [4] collect:fmt:clash ──
    print("\n[4] collect:fmt:clash")
    q = await run("collect:fmt:clash")
    msg = q.message.sent[0]
    text = msg["text"]
    ok("/s/" in text, "合集短链直出", text[:120])
    code = re.search(r"/s/([A-Za-z0-9_-]+)", text).group(1)
    row = await bot.store.get_short(code)
    ok(row is not None and "/collect/" in row["target_url"], "短链 target 指向 /collect/", row and row["target_url"])

    # ── [5] 旧版 sub:pick 兼容路径 ──
    print("\n[5] sub:pick 兼容路径")
    q = await run(f"sub:pick:{sub_id}:clash")
    msg = q.message.sent[0]
    ok("/s/" in msg["text"], "sub:pick 同样直出短链", msg["text"][:120])

    print(f"\n=== short e2e: {PASS} passed, {FAIL} failed ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(rc)
