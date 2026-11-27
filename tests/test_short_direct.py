#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""短链直出改造 —— 回归测试（PY-12）。

背景：PY-07（09-27）把取链改成「必须先开网页选择页」，且短链 /s/{code}
对任何 UA（含订阅客户端）都返回 HTML → 客户端无法把短链当订阅地址使用。
本次改造：
  1) http_short 增加 UA 感知：浏览器 → 网页选择页；订阅客户端/未知 UA → 302
  2) 四处取链输出（agg:fmt / sub:pick / sub:shortpick / collect:fmt）
     改为直接输出短链 + 「📋 复制订阅链接」按钮 + 一键导入深链
  3) format_label('smart') 修复：此前折叠成 Clash Meta

覆盖：
  1) wants_html_picker UA 判定矩阵
  2) http_short：浏览器 → HTML；clash/shadowrocket/空 UA → 302 到 target
  3) /s/{code}/{kind} → 302 到带格式后缀的地址
  4) short_result_text / short_result_markup 输出结构
  5) format_label smart 修复 + 常规格式回归
  6) 源码级：short_open_markup 已移除；copy_text 按钮存在；四处入口
     均调用 short_result_text；无「打开选择页」残留文案

隔离：临时库、假 token、不发网络。
用法: cd /opt/subs-bot && .venv/bin/python tests/test_short_direct.py
本地: BOT_MODULE_PATH=/path/to/bot.py python3 tests/test_short_direct.py
"""
import asyncio
import os
import shutil
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="short-direct-")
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

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

PASS = FAIL = 0


def ok(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", name)
    else:
        FAIL += 1
        print("  FAIL", name, "::", str(extra)[:200])


UID = 8599860611


async def main():
    print("module under test:", getattr(bot, "__file__", "?"))

    # ── [1] wants_html_picker UA 判定矩阵 ──
    print("\n[1] wants_html_picker")
    ok(bot.wants_html_picker("Mozilla/5.0 (Linux; Android 14) Chrome/120"), "Chrome → 网页")
    ok(bot.wants_html_picker("Mozilla/5.0 (iPhone) Safari/604"), "Safari → 网页")
    ok(bot.wants_html_picker("Mozilla/5.0 Firefox/121"), "Firefox → 网页")
    ok(bot.wants_html_picker("MicroMessenger/8.0"), "微信 → 网页")
    ok(not bot.wants_html_picker("clash-verge/v1.6.5"), "Clash Verge → 跳转")
    ok(not bot.wants_html_picker("mihomo/1.18"), "mihomo → 跳转")
    ok(not bot.wants_html_picker("Shadowrocket/2100"), "小火箭 → 跳转")
    ok(not bot.wants_html_picker("sing-box 1.8.0"), "sing-box → 跳转")
    ok(not bot.wants_html_picker(""), "空 UA → 跳转")
    ok(not bot.wants_html_picker("curl/8.5.0"), "curl → 跳转")
    ok(not bot.wants_html_picker("TelegramBot (like TwitterBot)"), "TG 预览 → 跳转")

    # ── [2] format_label ──
    print("\n[2] format_label（smart 修复）")
    ok(bot.format_label("smart") == "智能适配", "smart → 智能适配", bot.format_label("smart"))
    ok(bot.format_label("cmfa") == "Clash Meta 安卓", "cmfa 保留客户端身份")
    ok(bot.format_label("clash") == "Clash Meta", "clash 回归")
    ok(bot.format_label("shadowrocket") == "小火箭", "shadowrocket 回归")

    # ── [3] short_result_text / markup ──
    print("\n[3] short_result_text / short_result_markup")
    short = "https://haohannb.cc.cd/s/AbCdEf"
    text = bot.short_result_text(
        label="Clash Meta 安卓",
        scope="本条订阅",
        subtitle="测试订阅 · 10 个节点",
        short=short,
        client="cmfa",
        deeplink_name="测试订阅",
    )
    ok(short in text, "正文含短链")
    ok("本条订阅" in text, "正文含范围")
    ok("clashmeta://install-config" in text, "正文含 CMFA 深链")
    ok("📲" in text, "正文含一键导入入口")
    text_smart = bot.short_result_text(
        label="智能适配", scope="聚合订阅", subtitle="x", short=short, client="smart",
    )
    ok("📲" not in text_smart, "smart 无深链（预期）")
    kb = bot.short_result_markup(short=short, back_label="⬅️ 返回", back_callback="x:y")
    rows = kb.inline_keyboard
    ok(rows[0][0].copy_text is not None and rows[0][0].copy_text.text == short,
       "首行复制按钮携带短链")
    ok(rows[1][0].callback_data == "x:y", "次行返回按钮")
    kb2 = bot.short_result_markup(short=short, back_label="", back_callback="")
    ok(len(kb2.inline_keyboard) == 1, "无返回时仅复制按钮")

    # ── [4] http_short UA 感知 ──
    print("\n[4] http_short UA 感知")
    sub = await bot.store.add_sub(UID, "short-test", "")
    token = sub["token"]
    target = f"{bot.PUBLIC_BASE_URL}/sub/{token}/clash"
    code = await bot.store.create_short(UID, target)

    # 浏览器 → HTML 选择页
    req = make_mocked_request(
        "GET", f"/s/{code}",
        match_info={"code": code},
        headers={"User-Agent": "Mozilla/5.0 Chrome/120"},
    )
    resp = await bot.http_short(req)
    ok(resp.status == 200 and "text/html" in resp.content_type, "浏览器 → HTML 选择页")

    # 客户端 UA → 302 到 target
    for ua in ("clash-verge/v1.6.5", "Shadowrocket/2100", "", "curl/8.5.0"):
        req = make_mocked_request(
            "GET", f"/s/{code}",
            match_info={"code": code},
            headers={"User-Agent": ua} if ua else {},
        )
        try:
            await bot.http_short(req)
            ok(False, f"UA={ua!r} 应 302")
        except web.HTTPFound as found:
            ok(found.location == target, f"UA={ua!r} → 302 到订阅地址")

    # /s/{code}/{kind} → 302 到带格式后缀地址
    req = make_mocked_request(
        "GET", f"/s/{code}/singbox",
        match_info={"code": code, "kind": "singbox"},
        headers={"User-Agent": "clash-verge/v1.6.5"},
    )
    try:
        await bot.http_short(req)
        ok(False, "带 kind 应 302")
    except web.HTTPFound as found:
        ok(found.location.endswith(f"/sub/{token}/singbox"), "带 kind → 302 到对应格式", found.location)

    # 404 / 无效格式
    req = make_mocked_request("GET", "/s/NOPE00", match_info={"code": "NOPE00"})
    resp = await bot.http_short(req)
    ok(resp.status == 404, "未知短码 → 404")
    req = make_mocked_request(
        "GET", f"/s/{code}/notaformat",
        match_info={"code": code, "kind": "notaformat"},
        headers={"User-Agent": "clash-verge/v1.6.5"},
    )
    resp = await bot.http_short(req)
    ok(resp.status == 404, "未知格式 → 404")

    # ── [5] 源码级检查 ──
    print("\n[5] 源码级检查")
    src = open(getattr(bot, "__file__"), encoding="utf-8").read()
    ok("short_open_markup" not in src, "旧强制开网页函数已移除")
    ok("打开选择页" not in src, "无「打开选择页」残留文案")
    # 2026-11-27 模块化：short_result_text / short_result_markup 已切到
    # subs_short.py，函数定义不再在 bot.py。断言改为「跨模块计数」：
    # bot.py 的调用点 + 新模块里的定义都要算上，契约（四处入口都走这个函数）不变。
    _here = os.path.dirname(os.path.abspath(__file__))
    _sibs = ["subs_short.py", "subs_format.py", "subs_admin.py", "subs_route.py"]
    _all_src = src + "".join(
        open(os.path.join(os.path.dirname(_here), f), encoding="utf-8").read()
        for f in _sibs if os.path.exists(os.path.join(os.path.dirname(_here), f))
    )
    ok(_all_src.count("short_result_text(") >= 5, "四处取链入口均用 short_result_text",
       _all_src.count("short_result_text("))
    ok("copy_text=CopyTextButton" in _all_src, "复制按钮存在")
    ok("wants_html_picker" in src, "UA 感知函数存在")

    print(f"\n=== short direct: {PASS} passed, {FAIL} failed ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(rc)
