#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""格式目录（对齐 @haohan_subbot）：全局入口只做目录，取链接按对象来。

用户反馈（m01890）：「功能不对按照另一个bot进行完善」。
对照 `/opt/substore-bot/bot.mjs`：
  · `formatsText()` —— 全局「🧩 格式列表」只有目录（分组 + label + desc + code），
    不产出任何链接；取链接的入口挂在**具体对象**上（`linkfmt` 走订阅卡片）。
  · `formatDownloadLink(entry, client)` —— 链接属于某一条 entry（单订阅/聚合/合集），
    `/s/{code}/{client}`。

旧实现把全局入口直接绑到「合集」，对象错位。本文件锁定：
  [1] 目录文本：标题计数、四个分组、每个客户端的 label 与 code 都在；不含任何 /s/ 链接；
  [2] 目录键盘：只两个按钮（合集全格式 txt / 主菜单）；
  [3] cmd_formats 与 fmt:home 都走目录；
  [4] 每条订阅取链：sub:fmt → 平台 → 客户端 → 只代理本条订阅的短链；
  [5] 合集取链仍走 collect:fmt（对象各自的入口，互不替代）；
  [6] 排版：目录键盘两格、订阅详情 7 行、客户端页两列。
"""
import asyncio
import json
import os
import re
import sys
import tempfile
from types import SimpleNamespace

TMP = tempfile.mkdtemp(prefix="format-catalog-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import bot as B  # noqa: E402
import subs_list  # noqa: E402
import kbd  # noqa: E402

UID = 8599860611
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ✅ " if ok else "  ❌ ") + name + (f"  {detail}" if detail and not ok else ""))


class FakeMsg:
    def __init__(self):
        self.sent = []
        self.edits = []

    async def reply_html(self, text, **kw):
        self.sent.append((text, kw))
        return SimpleNamespace(message_id=90 + len(self.sent))

    async def reply_text(self, text, **kw):
        self.sent.append((text, kw))
        return SimpleNamespace(message_id=90 + len(self.sent))

    async def edit_text(self, text, **kw):
        self.edits.append((text, kw))
        return SimpleNamespace(message_id=1)


class FakeQuery:
    def __init__(self, data, msg=None):
        self.data = data
        self.message = msg or FakeMsg()
        self.answers = []
        self.edited = []
        self.from_user = SimpleNamespace(id=UID)

    async def answer(self, text="", **kw):
        self.answers.append((text, kw))

    async def edit_message_text(self, text, **kw):
        self.edited.append((text, kw))


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def datas(markup):
    return [b.callback_data or "" for row in markup.inline_keyboard for b in row]


async def tap(data):
    q = FakeQuery(data)
    upd = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=UID),
                          effective_message=q.message)
    ctx = SimpleNamespace(user_data={}, args=[], bot=SimpleNamespace(send_message=None))
    await asyncio.wait_for(B.on_callback(upd, ctx), 40)
    return q


NODES = json.dumps([
    {"name": "香港01", "type": "ss", "server": "1.1.1.1", "port": 8388,
     "cipher": "aes-128-gcm", "password": "p"},
    {"name": "日本02", "type": "ss", "server": "1.1.1.2", "port": 8388,
     "cipher": "aes-128-gcm", "password": "p"},
], ensure_ascii=False)


async def main() -> int:
    store = B.store
    await store.init()
    sub = await store.add_sub(UID, "测试订阅", "https://example.com/sub")
    await store.update_sub(UID, int(sub["id"]), nodes_json=NODES)
    await store.add_temp(UID, "ss://YWVzLTEyOC1nY206cA==@1.1.1.3:8388#合集节点", "合集节点")

    print("\n[1] 目录文本")
    text, kb = B.formats_catalog()
    total = sum(len(items) for _n, items in B.AB.FORMAT_PLATFORMS.values())
    check("标题带格式总数", f"可用格式 · {total} 种" in text, text[:40])
    check("四个分组都在", all(g in text for g, _i in B.AB.FORMAT_PLATFORMS.values()))
    missed = []
    for group, items in B.AB.FORMAT_PLATFORMS.values():
        for key, label, desc in items:
            if label not in text:
                missed.append(f"{group}/{label}")
            if key not in text:
                missed.append(f"{group}/code:{key}")
    check("每个客户端的 label 与 code 都在", not missed, str(missed[:4]))
    check("目录不含任何短链（不冒充取链入口）", "/s/" not in text)
    check("指路三处入口", all(k in text for k in ("🧩 格式", "📦 聚合订阅", "🎯 选择客户端格式")))

    print("\n[2] 目录键盘")
    check("只有两个按钮", len(datas(kb)) == 2, str(datas(kb)))
    check("第一格是合集全格式", datas(kb)[0] == "fmt:all", str(datas(kb)))
    check("第二格回主菜单", datas(kb)[1] == "list:home", str(datas(kb)))
    check("行内两格", [len(r) for r in kbd.rows_of(kb)] == [2], str([len(r) for r in kbd.rows_of(kb)]))

    print("\n[3] 入口接线")
    src = open(os.path.join(os.path.dirname(HERE), "bot.py"), encoding="utf-8").read()
    check("cmd_formats 用目录", "text, kb = formats_catalog()" in src)
    check("fmt:home 用目录", src.count("text, kb = formats_catalog()") >= 2)
    check("格式工厂面板已移除", "format_factory_panel" not in src)
    msg = FakeMsg()
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=UID), effective_message=msg,
                          message=msg, callback_query=None)
    await asyncio.wait_for(B.cmd_formats(upd, SimpleNamespace(user_data={}, args=[])), 20)
    check("cmd_formats 真发目录", bool(msg.sent) and "可用格式" in msg.sent[0][0])

    q = await tap("fmt:home")
    edited = q.edited[-1][0] if q.edited else (q.message.sent[-1][0] if q.message.sent else "")
    check("fmt:home 出目录", "可用格式" in edited, edited[:40])

    print("\n[4] 每条订阅取链（对象=本条订阅）")
    q = await tap(f"sub:fmt:{sub['id']}")
    edited = q.edited[-1][0]
    kb1 = q.edited[-1][1]["reply_markup"]
    check("平台页标题带订阅名", "测试订阅" in edited, edited[:40])
    check("平台页有智能适配", any(d.endswith(":smart") for d in datas(kb1)), str(datas(kb1)[:4]))
    q = await tap(f"sub:pick:{sub['id']}:platform:android")
    edited = q.edited[-1][0]
    kb2 = q.edited[-1][1]["reply_markup"]
    check("客户端页列出安卓客户端", any(d.endswith(":cmfa") for d in datas(kb2)), str(datas(kb2)[:4]))
    q = await tap(f"sub:pick:{sub['id']}:cmfa")
    text3 = q.message.sent[-1][0]
    m = re.search(r"/s/([A-Za-z0-9_-]+)", text3)
    code = m.group(1) if m else ""
    check("生成该订阅的短链", bool(code), text3[:60])
    row = await store.get_short(code) if code else None
    check("短链指向本条订阅的 /sub/<token>/<kind>",
          bool(row) and f"/sub/{sub['token']}/" in str(row.get("target_url")), str(row and row.get("target_url")))
    check("短链不指向合集/聚合", bool(row) and "/collect/" not in str(row.get("target_url"))
          and "/agg/" not in str(row.get("target_url")))

    print("\n[5] 合集取链仍独立")
    q = await tap("collect:fmt:c:clash")
    text4 = q.message.sent[-1][0] if q.message.sent else ""
    check("合集取链给出短链", "/s/" in text4, text4[:60])
    mc = re.search(r"/s/([A-Za-z0-9_-]+)", text4)
    codec = mc.group(1) if mc else ""
    rowc = await store.get_short(codec) if codec else None
    check("合集短链指向 /collect/", bool(rowc) and "/collect/" in str(rowc.get("target_url")),
          str(rowc and rowc.get("target_url")))

    print("\n[6] 排版")
    dkb = subs_list.detail_keyboard(7, 2, 12)
    rows = kbd.rows_of(dkb)
    check("详情页 7 行", len(rows) == 7, str(len(rows)))
    check("动作区两列、末行整宽", [len(r) for r in rows[:-1]] == [2] * 6 and len(rows[-1]) == 1,
          str([len(r) for r in rows]))
    check("详情页有「🧩 格式」", "🧩 格式" in labels(dkb))
    _t, pkb = subs_list.format_platform_picker(
        title="x", action="sub:pick", target_id=sub["id"], platform="android",
        back_action=f"sub:fmt:{sub['id']}",
    )
    widths = [len(r) for r in pkb.inline_keyboard]
    check("客户端页两列（末行返回）", widths[-1] == 1 and all(w == 2 for w in widths[:-1]), str(widths))

    print(f"\n=== 格式目录：{len(PASS)} 通过 / {len(FAIL)} 失败 ===")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
