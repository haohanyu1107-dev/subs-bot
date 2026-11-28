#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""格式工厂：格式列表不再是说明书，点一下就出「合集」的该格式链接。

用户反馈（m01646）：「格式列表实际没有什么用处，给我增加功能进去」。
旧实现 cmd_formats 只回 AB.formats_text() 一段静态说明，点完什么也做不了。

本文件锁定五件事：
  [1] 面板：带合集统计与域名，按钮能进平台、能打包、能回列表；合集为空给空态；
  [2] fmt:c:platform:android → 二级菜单出客户端按钮，返回键回工厂；
  [3] fmt:c:clash → 直接给短链（带复制/二维码/一键导入），返回键回工厂；
  [4] fmt:all → build_format_bundle 每个格式一条短链，txt 内容可解析；
  [5] collect:fmt:c:clash 仍走同一实现（不出现两套取链逻辑）。
"""
import asyncio
import os
import re
import sys
import tempfile
from types import SimpleNamespace

TMP = tempfile.mkdtemp(prefix="format-factory-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import bot as B  # noqa: E402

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


def cb_data(markup):
    out = []
    for row in markup.inline_keyboard:
        for btn in row:
            out.append(btn.callback_data or "")
    return out


async def tap(data):
    q = FakeQuery(data)
    upd = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=UID),
                          effective_message=q.message)
    ctx = SimpleNamespace(user_data={}, args=[], bot=SimpleNamespace(send_message=None))
    await asyncio.wait_for(B.on_callback(upd, ctx), 40)
    return q


async def main() -> int:
    store = B.store
    await store.init()

    print("\n[1] 空合集：面板给空态，不假装修链")
    text, kb = await B.format_factory_panel(UID)
    check("标题是格式工厂", "格式工厂" in text, text[:60])
    check("提示先加节点", "空" in text and "节点" in text, text[:80])
    check("空态按钮指向合集", "collect:home" in cb_data(kb), cb_data(kb))
    q = await tap("collect:none:fmt:platform:android")
    q2 = await tap("collect:fmt:x:platform:android")
    check("空合集点平台不炸", q2.answers or q2.edited, (q2.answers, q2.edited))

    print("\n[2] 有节点：面板统计 + 平台入口")
    for i in range(3):
        ok = await store.add_temp(UID, f"vless://11111111-2222-3333-4444-55555555555{i}@1.1.1.{i + 1}:443?encryption=none&security=tls#n{i}", f"n{i}")
        check(f"add_temp {i}", ok)
    text, kb = await B.format_factory_panel(UID)
    cbs = cb_data(kb)
    check("统计有效节点 3", "有效 <b>3</b>" in text, text[:120])
    base_host = B.PUBLIC_BASE_URL.replace("https://", "").replace("http://", "").rstrip("/")
    check("带部署域名", base_host in text, text[:120])
    check("智能适配按钮", "fmt:c:smart" in cbs, cbs)
    for p in ("android", "ios", "desktop", "generic"):
        check(f"平台按钮 {p}", f"fmt:c:platform:{p}" in cbs, cbs)
    check("全部格式按钮", "fmt:all" in cbs, cbs)
    check("返回主菜单", "list:home" in cbs, cbs)

    print("\n[3] fmt:c:platform:android → 客户端二级菜单")
    q = await tap("fmt:c:platform:android")
    check("有编辑结果", bool(q.edited), q.answers)
    if q.edited:
        t, kw = q.edited[0]
        mark = kw.get("reply_markup")
        cbs2 = cb_data(mark) if mark else []
        check("出现客户端回调", any(c.startswith("fmt:c:") and "platform" not in c for c in cbs2), cbs2[:8])
        check("返回键回工厂", "fmt:home" in cbs2, cbs2)

    print("\n[4] fmt:c:clash → 直接给短链")
    q = await tap("fmt:c:clash")
    check("落到会话里", bool(q.message.sent), q.answers)
    code_clash = ""
    if q.message.sent:
        t, kw = q.message.sent[0]
        mark = kw.get("reply_markup")
        cbs3 = cb_data(mark) if mark else []
        m = re.search(r"/s/([A-Za-z0-9_\-]+)", t)
        code_clash = m.group(1) if m else ""
        check("含部署域名短链", f"{B.PUBLIC_BASE_URL}/s/" in t, t[:200])
        check("返回键回工厂", "fmt:home" in cbs3, cbs3)
        has_copy = any(getattr(b, "copy_text", None) is not None
                       for row in (mark.inline_keyboard if mark else []) for b in row)
        check("带复制按钮", has_copy or "复制" in t, t[:200])
    row = await store.get_short(code_clash) if code_clash else None
    check("短链写进库且指向合集", bool(row) and "/collect/" in str(row.get("target_url")), row)
    check("短链归本人", bool(row) and row.get("user_id") == UID, row)

    print("\n[5] fmt:all → 全部格式打包")
    fname, body = await B.build_format_bundle(UID)
    check("文件名 .txt", fname.endswith(".txt"), fname)
    lines = [ln for ln in body.splitlines() if ln and not ln.startswith("#")]
    check("有表头", lines and lines[0].startswith("格式"), lines[:2])
    rows = lines[1:]
    check("格式数量 >= 10", len(rows) >= 10, len(rows))
    check("每行含短链", all(f"{B.PUBLIC_BASE_URL}/s/" in r for r in rows), rows[:2])
    check("kind 去重", len({r.split("\t")[1] for r in rows}) == len(rows), len(rows))
    q = await tap("fmt:all")
    check("fmt:all 先回面板", bool(q.edited), q.answers)

    print("\n[6] collect:fmt:c:clash 走同一实现")
    q = await tap("collect:fmt:x:clash")
    check("collect 取链仍可用", bool(q.message.sent), q.answers)
    if q.message.sent:
        t, kw = q.message.sent[0]
        cbs4 = cb_data(kw.get("reply_markup")) if kw.get("reply_markup") else []
        check("collect 返回键是合集", "collect:home" in cbs4, cbs4)
        m = re.search(r"/s/([A-Za-z0-9_\-]+)", t)
        row2 = await store.get_short(m.group(1)) if m else None
        tgt = str((row2 or {}).get("target_url") or "")
        check("同一实现：目标带 /collect/ 且 /clash", "/collect/" in tgt and tgt.endswith("/clash"), row2)

    print("\n[7] 菜单入口指向面板")
    src = open(os.path.join(os.path.dirname(HERE), "bot.py"), encoding="utf-8").read()
    check("cmd_formats 用面板", "format_factory_panel(update.effective_user.id)" in src)
    check("不再直接回静态说明", "AB.formats_text(), reply_markup=MAIN_KB" not in src)
    check("fmt: 分支在 collect: 之前", src.index('data.startswith("fmt:")') < src.index('if data.startswith("collect:")'))

    print("\n[8] 排版：所有行都是两列（没有半行）")
    text, kb = await B.format_factory_panel(UID)
    widths = [len(row) for row in kb.inline_keyboard]
    check("面板四行全两列", widths == [2, 2, 2, 2], widths)
    check("面板不出现单格行", all(w == 2 for w in widths), widths)

    q = await tap("fmt:c:platform:android")
    if q.edited:
        mark = q.edited[0][1].get("reply_markup")
        widths2 = [len(row) for row in mark.inline_keyboard]
        check("平台页除末行外都是两列", all(w == 2 for w in widths2[:-1]), widths2)
        check("平台页末行只有返回", widths2[-1] == 1, widths2)
        check("平台页行数被压到 5 以内", len(widths2) <= 5, widths2)

    from subs_list import format_picker, format_platform_picker
    _t, kb_plat = format_picker(title="x", action="sub:fmt", target_id=1, back_action="sub:back:1")
    widths3 = [len(row) for row in kb_plat.inline_keyboard]
    check("一级格式菜单两列", all(w == 2 for w in widths3[:-1]), widths3)
    _t, kb_cli = format_platform_picker(title="x", action="sub:fmt", target_id=1, platform="android", back_action="sub:fmt:1")
    widths4 = [len(row) for row in kb_cli.inline_keyboard]
    check("客户端菜单两列", all(w == 2 for w in widths4[:-1]), widths4)

    print(f"\n=== 格式工厂：{len(PASS)} 通过 / {len(FAIL)} 失败 ===")
    if FAIL:
        for n in FAIL:
            print("  ❌ " + n)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
