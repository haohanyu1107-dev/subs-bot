#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""列表/详情渲染冒烟测试 —— 防止模块拆分后符号断链又变成「操作失败」。

2026-11-27：subs_list.py 切出时漏了 eff_used/eff_total/eff_expire/hum_gb 等
已搬到 subs_format.py 的符号，线上「订阅列表」「订阅详情」全 NameError。
本测试直接调真实渲染函数，任何 NameError / 属性缺失都会红。
"""
import asyncio
import json
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="list-render-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import bot  # noqa: E402
import subs_list  # noqa: E402

FAIL = 0


def check(name, cond, detail=""):
    global FAIL
    print(("  ✅ " if cond else "  ❌ ") + name)
    if not cond:
        FAIL += 1
        if detail:
            print(f"     {detail}")


NODES = [
    {"name": "🇭🇰 香港 01", "type": "ss", "server": "1.1.1.1", "port": 443},
    {"name": "🇯🇵 日本 01", "type": "vmess", "server": "2.2.2.2", "port": 8443},
]


async def main():
    await bot.store.init()
    uid = 8599860611
    sub = await bot.store.add_sub(uid, "冒烟机场", "https://example.com/sub?token=abc")
    await bot.store.update_sub(
        uid, int(sub["id"]),
        nodes_json=json.dumps(NODES, ensure_ascii=False),
        traffic_used=12.0, traffic_total=100.0,  # 库里统一存 GB
        expire_at=4102416000,  # 2100-01-01
        last_error=None,
    )
    await bot.store.add_sub(uid, "已用尽机场", "https://example.com/sub2")
    subs = await bot.store.list_subs(uid)

    # 1) 列表页（用户截图里报错的就是这条路径）
    text, kb = await bot.render_list(uid, 0)
    check("render_list 返回表头", isinstance(text, str) and "共2个" in text, text[:80])
    check("render_list 返回键盘", kb is not None and bool(kb.inline_keyboard))
    labels = [b.text for row in kb.inline_keyboard for b in row]
    check("列表按钮带订阅名", any("冒烟机场" in t for t in labels), str(labels[:3]))

    # 2) 列表键盘（list_keyboard -> eff_total 曾 NameError）
    kb2 = subs_list.list_keyboard(0, len(subs), 10, [(0, subs[0]), (1, subs[1])])
    check("list_keyboard 可用", kb2 is not None and bool(kb2.inline_keyboard))
    check("按钮里带流量/状态", any("GB" in b.text for row in kb2.inline_keyboard for b in row),
          str([b.text for row in kb2.inline_keyboard for b in row][:2]))

    # 3) 详情页（detail_text -> eff_used 曾 NameError）
    d = subs_list.detail_text(subs[0], 1, NODES)
    check("detail_text 含订阅名", "冒烟机场" in d, d[:120])
    check("detail_text 含流量", "GB" in d and "PB" not in d, d[:160])

    # 4) 流量/到期生效值（手动覆盖优先级）
    check("eff_total 源站值（GB）", bot.eff_total(subs[0]) == 100.0, str(bot.eff_total(subs[0])))
    check("eff_used 源站值（GB）", bot.eff_used(subs[0]) == 12.0, str(bot.eff_used(subs[0])))
    manual = await bot.store.update_sub(uid, int(subs[0]["id"]), manual_total=500.0, manual_used=50.0)
    check("手动流量优先", bot.eff_total(manual) == 500.0 and bot.eff_used(manual) == 50.0,
          f"{bot.eff_total(manual)}/{bot.eff_used(manual)}")
    check("hum_gb 可读化", "GB" in bot.hum_gb(500.0), bot.hum_gb(500.0))

    # 5) 本地导入（uploaded://）详情卡：不把内部标记当订阅链接，直接给 /sub/<token>
    imp = await bot.store.add_imported_sub(uid, "本地导入机场", NODES)
    dimp = subs_list.detail_text(imp, 3, NODES)
    check("uploaded:// 不进卡片", "uploaded://" not in dimp, dimp[:200])
    check("本地导入卡片给出导出链接", f"/sub/{imp['token']}" in dimp, dimp[:200])
    check("sub link is tap-to-copy <code>", ('<code>' + bot.sub_smart_url(imp["token"]) + '</code>') in dimp and '<a href="' + bot.sub_smart_url(imp["token"]) + '"' not in dimp, dimp[:260])


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{'✅ 全部通过' if not FAIL else '❌ 有失败'}")
    sys.exit(1 if FAIL else 0)
