"""订阅访问守卫：UA 白名单 / IP 绑定 / 访问日志（对齐 @haohan_subbot 的订阅安全面板）。

默认全关，开启后才生效：
- ``guard_ua``：只放行订阅客户端 UA，浏览器/爬虫一律 403 并给一页中文说明；
- ``guard_ip``：首次访问的 IP 被绑定，其它 IP 一律 403（换网络会被拦，面板可解绑）；
- 访问日志只存内存（环形 200 条），重启即清空，不写库。
"""

from __future__ import annotations

import os
import html
import time
from collections import deque
from typing import Any

from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

UA_KEY = "guard_ua"
IP_KEY = "guard_ip"
BIND_KEY = "guard_ip_bind"

ACCESS_LOG: deque[dict[str, Any]] = deque(maxlen=200)
STATS: dict[str, int] = {"total": 0, "blocked": 0}

_STORE: Any = None

# 客户端 UA 特征（与 bot.py 的 _SUB_CLIENT_UA_TOKENS 同源，避免循环导入故复制一份）
CLIENT_HINTS = (
    "clash", "mihomo", "flclash", "stash", "bettbox", "karing",
    "sing-box", "singbox", "sfa/", "sfi/", "sfm/", "core/",
    "hiddify", "shadowrocket", "surge", "loon", "quantumult",
    "surfboard", "egern", "nekobox", "v2rayng", "v2rayn", "v2ray",
    "sub-store", "substore", "sublink",
)
# 明确抓取/浏览器特征：开了 UA 白名单时这些一定拦
BROWSER_HINTS = (
    "mozilla", "applewebkit", "chrome/", "safari/", "firefox/", "gecko/",
    "edg/", "curl/", "wget", "python-requests", "okhttp", "go-http-client",
    "postmanruntime", "insomnia", "httpie", "libwww", "axios",
)

# 真浏览器特征：不含 curl / python-requests / okhttp 这类脚本 UA。
# 用于「页面类路由」（短链页、二维码页）放行判定——这些页面本就给人在浏览器里看，
# 但绝不能用 BROWSER_HINTS（它把 curl 也算浏览器）。
REAL_BROWSER_HINTS = (
    "mozilla", "applewebkit", "chrome/", "safari/", "firefox/", "gecko/", "edg/",
)


def configure(store: Any) -> None:
    global _STORE
    _STORE = store


def is_client_ua(ua: str) -> bool:
    u = (ua or "").lower()
    if not u:
        return False
    return any(tok in u for tok in CLIENT_HINTS)


def is_browser_ua(ua: str) -> bool:
    u = (ua or "").lower()
    return any(tok in u for tok in BROWSER_HINTS)


def is_real_browser(ua: str) -> bool:
    """真浏览器 UA（排除 curl / python-requests / okhttp 等脚本）。"""
    u = (ua or "").lower()
    return any(tok in u for tok in REAL_BROWSER_HINTS)


def is_browser_nav(request: Any) -> bool:
    """真浏览器点开链接时的导航请求：三个头齐备。扫描器/脚本默认不带。"""
    try:
        mode = (request.headers.get("Sec-Fetch-Mode") or "").lower()
        dest = (request.headers.get("Sec-Fetch-Dest") or "").lower()
        accept = (request.headers.get("Accept") or "").lower()
    except Exception:
        return False
    return mode == "navigate" and dest == "document" and "text/html" in accept


def client_ip(request: web.Request) -> str:
    """取真实客户端 IP：nginx 反代后 peer 恒为 127.0.0.1，必须读 XFF 首段。"""
    fwd = request.headers.get("X-Forwarded-For") or request.headers.get("X-Real-IP") or ""
    if fwd:
        # [2026-11-25] 取末段：nginx 用 $proxy_add_x_forwarded_for 时末段才是
        # 它追加的 $remote_addr（已被 real_ip_header CF-Connecting-IP 修正过），
        # 首段是客户端自己带的、可伪造。单段配置下 [-1] 与 [0] 等价，两种都安全。
        return fwd.split(",")[-1].strip()[:45]
    return (request.remote or "")[:45]


async def _get(user_id: int, key: str, default: str = "") -> str:
    try:
        return str(await _STORE.get_feature_setting(user_id, key, default) or default)
    except Exception:
        return default


async def _set(user_id: int, key: str, value: str) -> None:
    try:
        await _STORE.set_feature_setting(user_id, key, value)
    except Exception:
        pass


async def modes(user_id: int) -> tuple[bool, bool, str]:
    ua_on = (await _get(user_id, UA_KEY)) == "1"
    ip_on = (await _get(user_id, IP_KEY)) == "1"
    bound = await _get(user_id, BIND_KEY)
    return ua_on, ip_on, bound


def _block_page(why: str) -> web.Response:
    body = "".join([
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        "<title>访问被拒绝</title>",
        "<body style=\"font:15px/1.7 system-ui,-apple-system,'PingFang SC',sans-serif;",
        "max-width:520px;margin:12vh auto;padding:0 20px;color:#222\">",
        "<h2 style=\"font-size:19px;margin:0 0 12px\">🔐 访问被拒绝</h2>",
        f"<p style=\"color:#555\">{html.escape(why)}</p>",
        "<p style=\"color:#888;font-size:13px\">",
        "本链接仅限订阅客户端直接访问。请把链接粘贴到 Clash / Mihomo / Sing-box / ",
        "Shadowrocket 等客户端导入，用浏览器打开会被拦截。</p></body></html>",
    ])
    return web.Response(status=403, text=body, content_type="text/html", charset="utf-8")


async def gate(user_id: int, request: web.Request, *, what: str = "订阅", page_ok: bool = False) -> web.Response | None:
    """返回 403 响应表示拦截；返回 None 表示放行（放行也会记一条访问日志）。"""
    # [2026-11-26] 本机预热请求放行：_refresh_agg_cache 用 aiohttp 请求自己的
    # /agg/{token}/{kind}，UA 是 "Python/3.13 aiohttp"，开了 UA 白名单就会被 403
    # （journal 里每小时一条「聚合缓存预热失败 status=403」，聚合缓存永远热不起来）。
    # 只认 loopback + 预热头，正常客户端伪造这两个条件没有收益（本机请求才有意义）。
    # [2026-11-27 P0#1] 旧判定只看 loopback + 固定头，但 nginx proxy_pass 也是
    # loopback 且不剥该头，公网请求可伪造放行。改为要求 .env 的 AGG_WARM_TOKEN。
    _warm_token = os.environ.get("AGG_WARM_TOKEN", "")
    if (_warm_token and request.headers.get("X-Aggregate-Warm") == _warm_token
            and request.remote in ("127.0.0.1", "::1")):
        return None

    ua = request.headers.get("User-Agent", "")
    ip = client_ip(request)
    path = request.path
    ua_on, ip_on, bound = await modes(user_id)
    STATS["total"] += 1

    reason = ""
    # [2026-11-25 修复] 原写法是 if ... / elif ip_on：浏览器导航放行时走 if 的
    # pass 分支，elif 永不执行 -> IP 绑定被完全跳过。现在拆成两个独立判定。
    # [2026-11-26] page_ok=True 的页面类路由（短链页/二维码页）对真浏览器放行，
    # 不强制 Sec-Fetch 三头——TG / 微信 / QQ 内置 WebView 与部分旧浏览器不带。
    _page_pass = bool(page_ok) and is_real_browser(ua)
    if ua_on and not is_client_ua(ua) and not is_browser_nav(request) and not _page_pass:
        reason = ("UA 白名单：浏览器访问已禁止" if is_browser_ua(ua)
                  else "UA 白名单：当前客户端不是订阅客户端")
    if not reason and ip_on:
        if not bound:
            await _set(user_id, BIND_KEY, ip)
            bound = ip
        elif ip != bound:
            reason = f"IP 绑定：本链接只允许 {bound} 访问"

    # [2026-11-27 P0#2] 日志按 user 分桶：面板只显示本人 uid 的记录
    ACCESS_LOG.append({
        "ts": time.time(), "ip": ip, "ua": ua[:60], "path": path,
        "ok": not reason, "reason": reason, "uid": user_id,
    })
    if reason:
        STATS["blocked"] += 1
        return _block_page(reason)
    return None


async def reset_ip(user_id: int) -> None:
    await _set(user_id, BIND_KEY, "")


async def set_mode(user_id: int, key: str, on: bool) -> None:
    await _set(user_id, key, "1" if on else "0")
    if key == IP_KEY and not on:
        await _set(user_id, BIND_KEY, "")


def recent(n: int = 12, uid: int | None = None) -> list[dict[str, Any]]:
    rows = list(ACCESS_LOG)
    if uid is not None:
        rows = [r for r in rows if r.get("uid") == uid]
    return rows[-n:][::-1]


def reset_log() -> None:
    ACCESS_LOG.clear()
    STATS["total"] = 0
    STATS["blocked"] = 0


def ago(ts: float) -> str:
    d = int(time.time() - ts)
    if d < 60:
        return f"{d} 秒前"
    if d < 3600:
        return f"{d // 60} 分钟前"
    if d < 86400:
        return f"{d // 3600} 小时前"
    return f"{d // 86400} 天前"


NL = chr(10)


async def panel(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    ua_on, ip_on, bound = await modes(user_id)
    st = STATS
    bound_txt = html.escape(bound) if bound else "未绑定（下次访问自动绑定）"
    lines = [
        "🔐 <b>订阅访问守卫</b>",
        "<i>防止订阅链接被陌生人 / 爬虫扒走。默认全关。</i>",
        "",
        f"UA 白名单: {'🟢 开' if ua_on else '⚪ 关'}",
        "<blockquote>开启后只放行 Clash / Mihomo / Sing-box / Shadowrocket 等订阅客户端，"
        "浏览器和爬虫一律 403。</blockquote>",
        "",
        f"IP 绑定: {'🟢 开' if ip_on else '⚪ 关'}",
        f"<blockquote>当前绑定: <code>{bound_txt}</code> · 换网络后点「解绑」重新绑定。</blockquote>",
        "",
        f"📊 访问 {st['total']} 次 · 拦截 {st['blocked']} 次",
    ]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{'🟢' if ua_on else '⚪'} UA 白名单", callback_data="guard:toggle:ua"),
         InlineKeyboardButton(f"{'🟢' if ip_on else '⚪'} IP 绑定", callback_data="guard:toggle:ip")],
        [InlineKeyboardButton("♻️ 解绑当前 IP", callback_data="guard:resetip"),
         InlineKeyboardButton("📜 最近访问", callback_data="guard:log")],
        [InlineKeyboardButton("🏠 主菜单", callback_data="list:home")],
    ])
    return NL.join(lines), kb


async def log_panel(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    rows = recent(12, uid=user_id)
    if not rows:
        body = "<i>还没有访问记录。</i>"
    else:
        out = []
        for r in rows:
            mark = "✅" if r["ok"] else "⛔"
            ua_txt = html.escape(r["ua"] or "无 UA")
            extra = f" · {html.escape(r['reason'])}" if r["reason"] else ""
            out.append(f"{mark} <code>{html.escape(r['ip'])}</code> · {ago(r['ts'])}"
                       f"<blockquote>{ua_txt}{extra}</blockquote>")
        body = NL.join(out)
    text = f"📜 <b>最近访问</b>{NL}{NL}{body}"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ 返回守卫", callback_data="guard:panel")]])
    return text, kb
