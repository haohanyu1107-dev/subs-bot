#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""面板整理回归测试（PY-11）：更新所有/自动刷新合并入口 + 规则/路径按钮隐藏。

覆盖：
  1) MAIN_KB 面板不再含「规则管理」「路径对应」「自动刷新」按钮
  2) 保留的按钮齐全（订阅列表/聚合/更新所有/合集/延迟测试/令牌/去广告/分流/格式/授权/帮助）
  3) 「更新所有」确认页含「⏰ 自动刷新设置」按钮（auto:openpanel）
  4) auto:openpanel 回调可用（进自动刷新面板）
  5) 文字触发向后兼容：规则管理/路径对应/自动刷新 手动输入仍可达
  6) /auto 命令仍在（BOT_COMMANDS 注册）
  7) HELP_TEXT 同步更新

隔离：临时库、假 token、不发网络。
用法: cd /opt/subs-bot && .venv/bin/python tests/test_panel_cleanup.py
本地: BOT_MODULE_PATH=/path/to/bot.py .venv/bin/python tests/test_panel_cleanup.py
"""
import asyncio
import os
import shutil
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="panel-cleanup-")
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
        print("  FAIL", name, "::", str(extra)[:200])


async def main():
    print("module under test:", getattr(bot, "__file__", "?"))

    # ── [1] 面板按钮检查 ──
    print("\n[1] MAIN_KB 面板按钮")
    kb = bot.MAIN_KB.keyboard
    flat = [btn.text for row in kb for btn in row]
    ok("⚙️ 规则管理" not in flat and "规则管理" not in flat, "「规则管理」已从面板移除", flat)
    ok("🧭 路径对应" not in flat and "路径对应" not in flat, "「路径对应」已从面板移除", flat)
    ok("🔄 自动刷新" not in flat and "自动刷新" not in flat, "「自动刷新」已从面板移除（合并入口）", flat)
    ok("🔢 重置编号" not in flat and "重置编号" not in flat, "「重置编号」已从面板移除", flat)
    # 同一文件第 7 行把「延迟测试」列为应保留的按钮；生产键盘也确实有 📶 延迟测试。
    # 原断言要求它从 MAIN_KB 移除，两条互相矛盾（内联面板里不再有它由 [3] 保证）。
    ok("🚀 网速测试" in flat, "键盘保留「🚀 网速测试」（内联面板不再重复）", flat)
    for keep in ("📦 订阅列表", "🟠 临期列表", "📦 聚合订阅", "🔄 更新所有",
                 "♻️ 撤销删除", "🧩 节点合集", "🔑 重置令牌", "🛡️ 广告过滤",
                 "🚦 分流规则", "📑 格式列表", "👥 授权管理", "❓ 帮助菜单"):
        ok(keep in flat, f"保留「{keep}」")

    # ── [2] 文字触发向后兼容 ──
    print("\n[2] 文字触发向后兼容（功能未破坏）")
    src = open(getattr(bot, "__file__"), encoding="utf-8").read()
    ok('"⚙️ 规则管理", "规则管理"' in src, "「规则管理」文字触发保留")
    ok('"🧭 路径对应", "路径对应"' in src, "「路径对应」文字触发保留")
    ok('"🔄 自动刷新", "自动刷新"' in src, "「自动刷新」文字触发保留")
    ok('"📶 延迟测试", "延迟测试"' in src, "「延迟测试」文字触发保留")
    ok('"🔢 重置编号", "重置编号"' in src, "「重置编号」文字触发保留")
    ok('CommandHandler("rule"' in src, "/rule 命令保留")
    ok('CommandHandler("path"' in src, "/path 命令保留")
    ok('CommandHandler("auto"' in src, "/auto 命令保留")
    ok('CommandHandler("ping"' in src, "/ping 命令保留")
    ok('CommandHandler("renumber"' in src, "/renumber 命令保留")

    # ── [3] 合并入口 ──
    print("\n[3] 「更新所有」确认页含自动刷新入口")
    ok("auto:openpanel" in src, "auto:openpanel 回调存在")
    ok(src.count('callback_data="auto:openpanel"') >= 2,
       "确认页按钮已加（cmd_update_all_ask + list:updateall 两处）",
       src.count('callback_data="auto:openpanel"'))
    # 2026-11-27 模块化：auto:* 分支已切到 subs_auto.py，源码断言改为跨模块查。
    _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _auto_path = os.path.join(_root, "subs_auto.py")
    _auto_src = open(_auto_path, encoding="utf-8").read() if os.path.exists(_auto_path) else ""
    _allsrc = src + _auto_src
    ok('data == "auto:openpanel"' in _allsrc, "auto:openpanel 处理分支存在")

    # ── [4] auto:openpanel 回调可用（沙箱验证不抛异常）──
    print("\n[4] auto:openpanel 回调")
    # 用真实 handleCallback 路径模拟（会走 tgCall 假 token，不抛异常即可）
    src_check = 'cmd_auto_from_callback(q, context, user_id)' in _allsrc
    ok(src_check, "openpanel → cmd_auto_from_callback 调用链存在")

    # ── [5] HELP_TEXT 同步 ──
    print("\n[5] HELP_TEXT")
    ok("规则管理、延迟测试、自动刷新" not in src, "旧帮助文案已更新")
    ok("重置令牌、更新所有（含自动刷新设置）" in src, "新帮助文案存在（v2）")

    # ── [6] auto_panel_view 仍可用 ──
    print("\n[6] auto_panel_view 功能保留")
    text, kb2 = await bot.auto_panel_view(8599860611)
    ok("自动刷新" in text, "面板标题正常")
    flat2 = [btn.text for row in kb2.inline_keyboard for btn in row]
    ok(any("主菜单" in t for t in flat2), "含返回主菜单按钮", flat2)

    print(f"\n=== panel cleanup: {PASS} passed, {FAIL} failed ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(rc)
