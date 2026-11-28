#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""键盘排版契约 —— 「按钮排列对齐」这件事必须能自动验收。

Telegram 的两条硬约束（细节见 kbd.py）：常驻键盘同一行两格会被拉成等宽，
所以标签长度不一致右边缘就是歪的；行内键盘按钮等分行宽，所以同一个键盘里
混进 1 个 / 3 个按钮的行就会破格。这里把线上真实会发出去的每个键盘都量一遍：

  [1] MAIN_KB：每行 2 个按钮、所有标签显示宽度一致、标签唯一；
  [2] 每个 MAIN_KB 标签都能在 bot.py 的分派文本里找到（键上有字、点了没反应 = 故障）；
  [3] 订阅详情键盘：固定 6×2，callback_data 与旧版完全一致（换排版不能动协议）；
  [4] 订阅列表键盘：翻页固定两格，页码只出现在标题里，单页时不出现翻页行；
  [5] 「更新所有」结果键盘：2/2/1 结构，且没有内核时抽样测速静默跳过；
  [6] 单节点合集面板：2 列网格。
"""
import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

TMP = tempfile.mkdtemp(prefix="kbd-layout-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import bot  # noqa: E402
import kbd  # noqa: E402
import subs_list  # noqa: E402

UID = 8599860611
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ✅ " if ok else "  ❌ ") + name + (f"  {detail}" if detail and not ok else ""))


def labels(keyboard):
    return [kbd._label(btn) for row in kbd.rows_of(keyboard) for btn in row]


def datas(keyboard):
    out = []
    for row in kbd.rows_of(keyboard):
        for btn in row:
            out.append(getattr(btn, "callback_data", None))
    return out


def case_main_kb():
    print("\n[1] 常驻主菜单 MAIN_KB")
    rows = kbd.rows_of(bot.MAIN_KB)
    check("7 行 × 2 列", [len(r) for r in rows] == [2] * 7, str([len(r) for r in rows]))
    check("每行按钮数一致 + 标签等宽", kbd.validate_reply_rows(bot.MAIN_KB) == [],
          str(kbd.validate_reply_rows(bot.MAIN_KB)))
    widths = sorted({kbd.disp_width(t) for t in labels(bot.MAIN_KB)})
    check(f"全部标签显示宽度相同（实测 {widths}）", len(widths) == 1, str(widths))
    all_labels = labels(bot.MAIN_KB)
    check("标签无重复", len(all_labels) == len(set(all_labels)))
    check("不再出现旧的「📶 延迟测试」", "📶 延迟测试" not in all_labels, str(all_labels))
    check("换成「🚀 网速测试」", "🚀 网速测试" in all_labels)


def case_menu_dispatch():
    print("\n[2] 主菜单每个键都能被分派")
    src = open(os.path.join(ROOT, "bot.py"), encoding="utf-8").read()
    missing = [t for t in labels(bot.MAIN_KB) if f'"{t}"' not in src]
    check("每个标签都出现在 bot.py 的分派/文案表里", not missing, str(missing))
    check("MAIN_KB 与菜单集合一致（menu_texts_missing 为空）", bot.menu_texts_missing() == [],
          str(bot.menu_texts_missing()))
    check("每个按钮文案都在 keyboard_menu_texts() 里",
          all(t in bot.keyboard_menu_texts() for t in labels(bot.MAIN_KB)),
          str([t for t in labels(bot.MAIN_KB) if t not in bot.keyboard_menu_texts()]))
    # 改名后旧叫法仍要能用：老用户的肌肉记忆与旧消息里的文字都还在
    for old in ("延迟测试", "去广告", "单节点合集"):
        check(f"旧叫法「{old}」仍被接受", f'"{old}"' in src)


def case_detail_keyboard():
    print("\n[3] 订阅详情键盘")
    kb = subs_list.detail_keyboard(7, 2, 12)
    rows = kbd.rows_of(kb)
    check("固定 6 行", len(rows) == 6, str(len(rows)))
    check("每行 2 个按钮", all(len(r) == 2 for r in rows), str([len(r) for r in rows]))
    check("过 kbd 网格校验", kbd.validate_grid(kb) == [], str(kbd.validate_grid(kb)))
    got = [d for d in datas(kb) if d]
    expect = [
        "sub:refresh:7:2", "sub:ping:7", "sub:vn:7:2:0", "sub:exit:7",
        "sub:rename:7:2", "sub:short:7", "sub:setflow:7:2", "sub:setexp:7:2",
        "sub:editurl:7:2", "sub:tokenask:7:2", "sub:delask:7:2", "sub:back:2",
    ]
    check("callback_data 与旧版逐条一致（换排版不动协议）", got == expect, f"{got}")
    check("网速测试按钮文案已换", "🚀 网速测试" in labels(kb))
    check("没有残留「📶 延迟测试」", "📶 延迟测试" not in labels(kb))
    kb0 = subs_list.detail_keyboard(7, 0, 0)
    check("节点数未知时标签退化为「📦 节点列表」", "📦 节点列表" in labels(kb0))


def case_list_keyboard():
    print("\n[4] 订阅列表键盘")
    subs = [{"id": i, "name": f"订阅{i}", "url": "https://e.com/s", "nodes_json": "[]"} for i in range(1, 13)]
    items = [(i, subs[i - 1]) for i in range(1, 6)]
    kb = subs_list.list_keyboard(1, total=12, page_size=5, items=items)
    rows = kbd.rows_of(kb)
    nav = [r for r in rows if any("上一页" in kbd._label(b) or "下一页" in kbd._label(b) for b in r)]
    check("有翻页行", len(nav) == 1, str(len(nav)))
    check("翻页行固定两个按钮", nav and len(nav[0]) == 2, str([len(r) for r in nav]))
    check("页码不再塞进按钮文字", all("📄" not in kbd._label(b) for r in rows for b in r),
          str(labels(kb)[:6]))
    check("过 kbd 网格校验", kbd.validate_grid(kb) == [], str(kbd.validate_grid(kb)))
    kb1 = subs_list.list_keyboard(0, total=3, page_size=5, items=[(i, subs[i - 1]) for i in range(1, 4)])
    check("单页时不出翻页行",
          not any("上一页" in kbd._label(b) or "下一页" in kbd._label(b)
                  for r in kbd.rows_of(kb1) for b in r),
          str(labels(kb1)))


def case_update_all_keyboard():
    print("\n[5] 「更新所有」结果键盘 + 抽样测速静默降级")
    async def run():
        real_list = bot.store.list_subs
        real_refresh = bot.refresh_sub
        sub = await bot.store.add_sub(UID, "排版测试订阅", "https://example.com/sub")
        async def fake_list(_uid):
            return [sub]
        async def fake_refresh(_uid, _sub, rename=False):
            return _sub
        sent = SimpleNamespace(send_document=AsyncMock(), send_message=AsyncMock())
        update = SimpleNamespace(effective_user=SimpleNamespace(id=UID))
        bot.store.list_subs = fake_list
        bot.refresh_sub = fake_refresh
        try:
            await bot.run_update_all(update, SimpleNamespace(bot=sent))
        finally:
            bot.store.list_subs = real_list
            bot.refresh_sub = real_refresh
        return sent

    sent = asyncio.get_event_loop().run_until_complete(run())
    check("发出了汇总消息", sent.send_message.await_count == 1, str(sent.send_message.await_count))
    kb = sent.send_message.await_args.kwargs.get("reply_markup")
    text = sent.send_message.await_args.kwargs.get("text") or ""
    rows = kbd.rows_of(kb)
    check("结果键盘 2/2/1", [len(r) for r in rows] == [2, 2, 1], str([len(r) for r in rows]))
    check("过 kbd 网格校验", kbd.validate_grid(kb) == [], str(kbd.validate_grid(kb)))
    check("没有内核时不硬塞测速段（静默跳过）", "网速抽样" not in text, text[-120:])


def case_collect_panel():
    print("\n[6] 单节点合集面板")
    async def run():
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=UID),
            effective_message=SimpleNamespace(
                reply_html=AsyncMock(), reply_text=AsyncMock(),
            ),
        )
        real_deny, real_temp = bot.deny, bot.store.list_temp
        real_collect, real_ensure = bot.collect_nodes, bot.ensure_collect_sub

        async def fake_deny(_u):
            return False

        async def fake_temp(_uid):
            return [{"name": "n1", "type": "ss", "server": "1.1.1.1", "port": 443}]

        async def fake_collect(_uid):
            return [{"name": "n1", "type": "ss", "server": "1.1.1.1", "port": 443},
                    {"name": "n2", "type": "vmess", "server": "2.2.2.2", "port": 443}]

        async def fake_ensure(_uid):
            return {"id": 1, "name": "单节点合集", "url": "collect://local", "nodes_json": "[]"}

        bot.deny, bot.store.list_temp = fake_deny, fake_temp
        bot.collect_nodes, bot.ensure_collect_sub = fake_collect, fake_ensure
        try:
            await bot.cmd_collect(update, SimpleNamespace())
        finally:
            bot.deny, bot.store.list_temp = real_deny, real_temp
            bot.collect_nodes, bot.ensure_collect_sub = real_collect, real_ensure
        return update.effective_message.reply_html

    reply = asyncio.get_event_loop().run_until_complete(run())
    kb = reply.await_args.kwargs.get("reply_markup")
    rows = kbd.rows_of(kb)
    check("合集面板过 kbd 网格校验", kbd.validate_grid(kb) == [], str(kbd.validate_grid(kb)))
    check("动作区两列 + 末行全宽", [len(r) for r in rows] == [2, 2, 2, 1],
          str([len(r) for r in rows]))
    check("测速按钮改叫「🚀 测速/清理」", "🚀 测速/清理" in labels(kb), str(labels(kb)))


def main():
    case_main_kb()
    case_menu_dispatch()
    case_detail_keyboard()
    case_list_keyboard()
    case_update_all_keyboard()
    case_collect_panel()
    print(f"\n键盘排版测试：{len(PASS)} 通过 / {len(FAIL)} 失败")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
