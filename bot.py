from __future__ import annotations
import asyncio
import base64
import hashlib
import html
import io
import json
import logging
import os
import re
import secrets
import signal
import sys
import time
import traceback
import zlib
from contextlib import asynccontextmanager, suppress
from typing import Any
from urllib.parse import quote, quote_plus, urlparse
import aiohttp
from aiohttp import web
from telegram import (
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    ReplyKeyboardMarkup,
    InputFile,
    Update,
)
from telegram.constants import ParseMode
from telegram import BotCommand
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChosenInlineResultHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
)
from config import (
    ADMIN_IDS,
    AUTO_FLOW_REFRESH,
    AUTO_FLOW_REFRESH_MINUTES,
    BOT_TOKEN,
    BOT_USERNAME,
    GITHUB_TOKEN,
    HTTP_HOST,
    HTTP_PORT,
    MAX_DOCUMENT_BYTES,
    MAX_IMPORTED_NODES,
    MAX_IMPORTED_SUBSCRIPTIONS,
    PUBLIC_BASE_URL,
    SUBSTORE_ENGINE_FMT,
    SUBSTORE_ENGINE_TIMEOUT,
    SUBSTORE_ENGINE_URL,
)
from convert import (
    MAX_NODES_PER_SUB,
    apply_path_maps,
    yaml_load,
    apply_rules_to_nodes,
    detect_target_format,
    diff_snapshots,
    extract_share_links,
    fetch_subscription,
    guard_url,
    format_expire,
    dedup_nodes,
    dedup_names,
    is_unlimited_total,
    node_identity,
    node_name_from_url,
    parse_json_meta,
    parse_nodes_from_text,
    parse_share_link,
    remain_text,
    sanitize_nodes,
    strip_placeholder_nodes,
    to_base64_sub,
    to_clash,
    to_egern,
    to_qx,
    to_share_links,
    to_singbox,
    to_surge,
)

# ── 2026-11-27 模块化：格式化/用量纯函数层切到 subs_format.py ──
# 这些函数原本就在本文件，切出后行为零改动；这里 star-import 保持所有
# 旧调用点（render_nodes / *_short_* / detail_text / http_* 等）一行都不用改。
# 2026-11-27：显式导入替代 star-import（按模块 __all__ 生成，行为等价）
from subs_format import (
    MANUAL_UNLIMITED,
    _hints_map,
    eff_expire,
    eff_expire_unlimited,
    eff_total,
    eff_unlimited,
    eff_used,
    flow_hint_text,
    format_key,
    hum_gb,
    normalize_format,
    remain_traffic_gb,
    wants_html_picker,
)
from subs_short import (
    _known_format_key,
    _short_format_rows,
    _short_pick_html,
    short_result_markup,
    short_result_text,
)
from subs_format import __all_check__ as _fmt_all_check  # noqa: F401
from subs_short import __all_check__ as _short_all_check  # noqa: F401
if (_fmt_all_check, _short_all_check) != ("subs_format/v1", "subs_short/v1"):
    raise RuntimeError(
        f"模块版本不匹配：subs_format={_fmt_all_check} subs_short={_short_all_check}"
    )
import subs_auto as SA  # 自动刷新组（2026-11-27 切出）
from subs_auto import auto_panel_view  # noqa: F401
import subs_share as SS  # 分享组（2026-11-27 切出）
from subs_share import format_split_share_content  # noqa: F401
import subs_route as SR  # 开关面板组（2026-11-27 切出）
from subs_route import anytls_panel_text  # noqa: F401
import subs_guard as SG  # 守卫/回收站组（2026-11-27 切出）
import subs_admin as SAD  # 规则/更新/聚合组（2026-11-27 切出）
import subs_unify as UNIFY  # 2026-12-18：节点名统一（🇭🇰 香港 DMIT 01）
from db import Store, nodes_of
import ai_probe as AI
import adblock_ext as AB
import routing_ext as RT
import auth_ext as AE
from pathlib import Path
import probe_ext as EP
import probe_image as PI
import probe_rich as PR
from convert import fetch_err_kind
import probe_page as PP
from probe_limiter import PROBE_LIMITER
import subs_features as _SF
from subs_features import (
    ProbeResult,
    format_probe_report,
    parse_rule_command,
    probe_nodes,
    latency_summary_line,
)
import guard_ext as guardx
import speed_real as SPR
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# httpx/httpcore 在 INFO 级别会打印完整请求 URL（形如 /bot<id>:<token>/getUpdates），
# journal 任何登录用户都能读到 → 压到 WARNING，只保留业务日志。
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("subs-bot")
store = Store()

import subs_list
from subs_list import (  # noqa: F401
    format_label, format_picker, format_platform_picker, aggregate_picker,
    sort_key_remain, parse_flow_input, parse_expire_input,
    parse_auto_interval, expire_line, _manual_flow_desc,
    sub_summary_line, detail_text, detail_keyboard, list_keyboard,
    pretty_host_name, looks_like_host_name,
)

async def __answer_cb(query, *args, **kwargs):
    """统一应答 CallbackQuery：QUERY_ID_INVALID / 超时都算正常现象。

    点了按钮十几秒后才轮到应答（面板渲染、探测、解析订阅），Telegram 早已作废这个
    query id —— 这不是故障，但异常会冒到 on_error，用户看到红色「操作失败」+ 错误码。
    这里吞掉：聊天里的编辑/发送结果不受任何影响。
    """
    try:
        return await query.answer(*args, **kwargs)
    except Exception:  # noqa: BLE001
        return None


# [2026-11-27 P0#3] update_sub 是所有订阅字段写路径（rename/setflow/setexp/url 等）
# 的唯一入口。原实现在这些路径上不失效 HTTP 缓存，用户改完名字/流量后客户端
# 拉到的还是 sub_meta_headers 里的旧 title/expire。包一层统一失效。
_orig_update_sub = store.update_sub
async def _update_sub_and_invalidate(user_id: int, sub_id: int, **fields: Any):
    row = await _orig_update_sub(user_id, sub_id, **fields)
    if row is not None and fields:
        invalidate_sub_cache("update_sub:" + ",".join(sorted(fields)))
    return row
store.update_sub = _update_sub_and_invalidate
guardx.configure(store)
# 已授权用户的内存镜像（auth_users 表里 status='approved' 的 user_id）。
# allowed() 是同步函数且被几十处调用，所以这里用镜像而不是每次查库；
# 启动时 reload_approved() 加载，审批/收回后同步刷新。
APPROVED_IDS: set[int] = set()
CURRENT_BOT_USERNAME = str(BOT_USERNAME or "").lstrip("@")
# Aggregate rendering is expensive (YAML/JSON serialization for every node).
# Cache the rendered response per user and kind, and let a background task keep
# the cache warm so clients get an immediate response on subscription updates.
_AGG_CACHE: dict[tuple[int, str], tuple[float, str, str, dict[str, str]]] = {}
_AGG_REFRESHING: set[tuple[int, str]] = set()
_AGG_CACHE_TTL = 5 * 60
_AGG_CACHE_STALE = 30 * 60

# ── 单订阅渲染缓存 + ETag 协商 + 全局连接池（2026-11-27）──────────────────
# 背景：/sub/{token}/{kind} 是客户端每次「更新订阅」必打的入口，原实现每次都
# 走 4~6 次 SQLite 查询 + Sub-Store 临时注册/渲染/删除 + 两轮规则注入；
# 多设备并发刷新时 CPU 与 fd 双高。这里加两层：
#   ① 渲染结果微缓存 + ETag：客户端带 If-None-Match 命中时直接 304，正文都不传；
#   ② 全局 aiohttp 会话复用连接池，省掉每次 TCP/TLS 握手。
# 失效策略：写操作（刷新/改规则/去广告/分流/anytls）后整表清空 —— 条目量级
# 只有「订阅数 × 格式数」，整表清空比重建索引更省事、也不会漏删。
# 注意：缓存命中发生在 store.get_sub_by_token() 与授权/防盗用校验**之后**，
# 因此删订阅、收回授权、被限流时仍然即时生效，不会命中旧内容。
_SUB_CACHE: dict[tuple[str, str], tuple[float, str, str, dict[str, str], str]] = {}
_SUB_CACHE_TTL = 180      # 秒；0 = 关闭缓存（回退旧行为）
_SUB_CACHE_MAX = 512      # 条目上限，超出淘汰最旧一条


_CACHE_GEN = 0

def invalidate_sub_cache(reason: str = "") -> None:
    """清空单订阅渲染缓存；写操作后调用，保证下次拉取重建。

    [2026-11-27 P0#3] 递增代次：in-flight 渲染完成时若发现代次已变，
    旧渲染结果作废不写回，避免把失效前的旧内容盖回新缓存。"""
    global _CACHE_GEN
    _CACHE_GEN += 1
    if _SUB_CACHE:
        _SUB_CACHE.clear()
    # [2026-11-27 P0#3] 聚合缓存同样整表清空：rename/流量/分流等都会改变聚合
    # 头与内容，旧逻辑只清 _SUB_CACHE，聚合 5min TTL 内命中旧 title/节点。
    if _AGG_CACHE:
        _AGG_CACHE.clear()
    if reason:
        log.debug("sub-cache invalidated: %s", reason)


def _etag_of(body: str) -> str:
    """正文指纹做 ETag；同内容必得同值，内容变则必变。"""
    return '"' + hashlib.md5(body.encode("utf-8", "replace")).hexdigest() + '"'


_HTTP_SESSION: aiohttp.ClientSession | None = None
_HTTP_SESSION_LOCK: asyncio.Lock | None = None
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=30)


async def shared_http() -> aiohttp.ClientSession:
    """全局复用的 aiohttp 会话（keep-alive 连接池）。"""
    global _HTTP_SESSION, _HTTP_SESSION_LOCK
    if _HTTP_SESSION is not None and not _HTTP_SESSION.closed:
        return _HTTP_SESSION
    if _HTTP_SESSION_LOCK is None:
        _HTTP_SESSION_LOCK = asyncio.Lock()
    async with _HTTP_SESSION_LOCK:
        if _HTTP_SESSION is None or _HTTP_SESSION.closed:
            _HTTP_SESSION = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=100, ttl_dns_cache=300),
                timeout=_HTTP_TIMEOUT,
            )
        return _HTTP_SESSION


async def close_shared_http() -> None:
    """进程退出时关闭连接池（在 finally 里调用，避免 unclosed session 告警）。"""
    global _HTTP_SESSION
    sess, _HTTP_SESSION = _HTTP_SESSION, None
    if sess is not None and not sess.closed:
        with suppress(Exception):
            await sess.close()


@asynccontextmanager
async def shared_session_ctx():
    """`async with shared_session_ctx() as sess:` —— 复用池化会话，不负责关闭。"""
    yield await shared_http()

# 2026-10-25：原来只预热 clash/singbox/base64，其余 7 种首次访问回 202
# （客户端把 "warming up" 当配置导入 → 0 节点）。现在 http_agg 改为同步构建，
# 预热只为「客户端导入时不排队」，所以把全部可渲染格式都列上。
# 实测 1295 节点全量渲染 ~220ms/种，全部预热约 2-3s，可接受。
_AGG_WARM_KINDS = (
    "clash", "singbox", "base64", "shadowrocket",
    "surge", "surfboard", "loon", "qx", "egern", "uri",
)
def get_bot_username(bot: Any = None) -> str:
    global CURRENT_BOT_USERNAME
    if bot and getattr(bot, "username", None):
        CURRENT_BOT_USERNAME = str(bot.username).lstrip("@")
    return CURRENT_BOT_USERNAME or "bot"
ALLOWED_DOCUMENT_SUFFIXES = frozenset({".txt", ".log", ".yaml", ".yml", ".json"})
def _document_suffix(filename: str) -> str:
    name = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    return ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
def _decode_document(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")
def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))
MAIN_KB = ReplyKeyboardMarkup(
    [
        ["📦 订阅列表", "🟠 临期列表"],
        ["📦 聚合订阅", "🔄 更新所有"],
        # 2026-11-28：每格统一「emoji + 空格 + 4 个汉字」，两列等宽（见 kbd.py）。
        # 宽度不齐时 Telegram 会按各自文字宽度排，右列看着像锯齿。
        ["📥 撤销删除", "🧩 节点合集"],
        ["🔑 重置令牌", "🚫 广告过滤"],
        ["🚦 分流规则", "📑 格式列表"],
        ["📶 延迟测试", "🔐 订阅安全"],
        ["👥 授权管理", "📖 帮助菜单"],
    ],
    resize_keyboard=True,
)
def keyboard_menu_texts() -> set[str]:
    """把 ReplyKeyboardMarkup 的按钮文案（含去掉 emoji 前缀的变体）摊平成集合。

    2026-11-27：以前 handle_text 里是手抄的一份字面量，按钮改名就漂移。
    """
    out: set[str] = set()
    for row in getattr(MAIN_KB, "keyboard", None) or []:
        for btn in row:
            text = str(getattr(btn, "text", "") or "").strip()
            if not text:
                continue
            out.add(text)
            head, _, tail = text.partition(" ")
            if tail and not any("\u4e00" <= ch <= "\u9fff" for ch in head):
                out.add(tail.strip())
    return out


# 非按钮入口的别名（导出、合集、订阅锁等由其它键盘或命令行触发）
MENU_TEXT_EXTRA = frozenset({
    "📋 订阅列表", "⏳ 临期列表", "🔗 短链", "📦 导出", "📤 导出链接",
    "帮助", "合集", "分流", "格式", "授权", "订阅锁", "lock",
    # 2026-11-28 底部键盘改名后，旧叫法必须继续可点：
    # 老用户在聊天记录里点旧按钮、或用旧快捷语打字，都不该变成「没反应」。
    "🧩 单节点合集", "单节点合集", "🛡 去广告", "去广告",
    "📶 延迟测试", "延迟测试", "🧩 格式列表", "📑 格式列表",
    "🚀 网速测试", "网速测试", "🛡️ 广告过滤", "广告过滤",
})


# 底部键盘改过名（单节点合集→节点合集、去广告→广告过滤），历史版本里还出现过
# 📶/🚀、🧩/📑 两套写法。分派链比的是旧字面量，用户点新按钮就落到「未识别内容」兜底
# ——2026-11-28 实测：🧩 节点合集 / 🛡️ 广告过滤 / 📑 格式列表 三个按钮全部失效。
# 这里把新旧写法统一收敛到分派链认识的键，分派链本身不动。
_MENU_CANON: dict[str, str] = {
    # 单节点合集
    "🧩 节点合集": "🧩 单节点合集",
    "节点合集": "单节点合集",
    "合集": "单节点合集",
    "🧩 单节点合集": "🧩 单节点合集",
    # 广告过滤
    "🚫 广告过滤": "🛡 去广告",
    "🛡 广告过滤": "🛡 去广告",
    "🛡️ 广告过滤": "🛡 去广告",
    "广告过滤": "去广告",
    "去广告": "去广告",
    # 格式列表
    "📑 格式列表": "🧩 格式列表",
    "🧩 格式列表": "🧩 格式列表",
    "格式列表": "🧩 格式列表",
    # 延迟测试（历史叫法「网速测试」也收）
    "📶 延迟测试": "📶 延迟测试",
    "🚀 网速测试": "📶 延迟测试",
    "网速测试": "📶 延迟测试",
    "延迟测试": "📶 延迟测试",
    # 回收站 / 帮助 / AI（底部按钮保持「📖 帮助菜单」；AI 入口在 ☰ 菜单栏 /ai，文本别名同样可用）
    "📥 撤销删除": "撤销删除",
    "♻️ 撤销删除": "撤销删除",
    "📖 帮助菜单": "帮助菜单",
    "❓ 帮助菜单": "帮助菜单",
    # AI API 识别（与 /ai 同一入口）
    "🤖 人工智能": "人工智能",
    "人工智能": "人工智能",
    "AI测试": "人工智能",
    "AI 测试": "人工智能",
    "ai测试": "人工智能",
}
MENU_TEXT_EXTRA = MENU_TEXT_EXTRA | frozenset(_MENU_CANON)


def menu_texts_missing() -> list[str]:
    """MAIN_KB 里有、但 handle_text 菜单集合里没有的按钮（启动时校验用）。"""
    return sorted(keyboard_menu_texts() - MENU_TEXTS)


HELP_TEXT = (
    "📌 支持直接发送任意数量的订阅链接\n"
    "📄 支持上传 <code>.txt</code> / <code>.log</code> / <code>.yaml</code> / <code>.yml</code> 文本文档自动识别订阅链接和节点\n"
    "♻️ 支持在回收站中恢复最近 30 天删除的订阅\n"
    "🤖 支持直接发送 <code>API 地址 + KEY</code>（地址|Key、.env、JSON、curl 均可）自动识别并测试可用性；只发地址或 Key 也会提示\n\n"
    "/s &lt;关键词&gt; 搜索订阅\n"
    "/g &lt;关键词或链接&gt; 搜索 GitHub 公开代码\n"
    "/o &lt;关键词&gt; 导出搜索结果\n"
    "/d &lt;关键词或链接&gt; 删除名称或链接匹配的订阅\n"
    "/i &lt;排序方式&gt; 切换内联排序\n"
    "/ai 批量测试 AI API 地址和 Key（支持一次多组）\n\n"
    "/rule - 管理订阅处理规则\n"
    "/ping - 测试订阅节点延迟\n"
    "/auto - 配置自动刷新和变化提醒\n"
    "/nodes [关键词] - 查询订阅节点（不填则显示全部）\n"
    "/token - 重新生成订阅访问令牌\n"
    "/ad - 去广告开关（lite 精简 / full 全量 / off 关闭）\n"
    "/route - 分流规则开关（on 开启 / off 关闭）\n"
    "/anytls - anytls 兼容开关（keep 保留 / hide 隐藏，旧内核用 hide）\n"
    "/formats - 查看全部可用格式（按系统分类）\n"
    "/auth - 授权管理：谁能使用本机器人（管理员）\n\n"
    "主菜单可直接使用：重置令牌、更新所有（含自动刷新设置）；AI 识别与测试在菜单栏 /ai。\n\n"
    f"内联发送订阅：输入 @{BOT_USERNAME} 或 @{BOT_USERNAME} 订阅名或链接内容\n"
    f"内联私密分享：输入 @{BOT_USERNAME} Share [x份数] [id用户ID] [s分钟] 分享内容\n\n"
    "<b>添加订阅</b>\n"
    "直接发送订阅链接（http/https）\n"
    "名称优先使用订阅返回的配置名称\n\n"
    "<b>临时节点</b>\n"
    "发送 ss/vmess/vless/... 链接加入临时列表\n"
    "/temp - 查看临时节点\n"
    "/temp clear - 清空临时节点\n\n"
    "<b>路径对应</b>\n"
    "格式：路径关键词 空格 配置名称\n"
    "例如：liangxinyun 良心云\n"
    "/path clear - 清空全部\n\n"
    "发送数字编号可查看订阅详情。"
)
# 2026-11-27：交互状态机统一入口。原来 11 处直接写 user_data["await"]，
# 既没有 TTL，也不在导航时清理 —— 用户点「返回」后再随手发句话就被当成输入值。
AWAIT_TTL = 300  # 秒


def set_await(ud, kind: str) -> None:
    if ud is None:
        return
    ud["await"] = kind
    ud["await_at"] = int(time.time())


def clear_await(ud) -> None:
    if not ud:
        return
    ud.pop("await", None)
    ud.pop("await_at", None)


def take_await(ud):
    """取等待中的输入类型；超过 AWAIT_TTL 视为过期并清掉。"""
    if not ud:
        return None
    kind = ud.get("await")
    if not kind:
        return None
    at = int(ud.get("await_at") or 0)
    if not at:
        ud["await_at"] = int(time.time())  # 兼容没有时间戳的旧状态
        return kind
    if time.time() - at > AWAIT_TTL:
        clear_await(ud)
        return None
    return kind


def allowed(user_id: int | None) -> bool:
    # 2026-11-27 fail-closed：原来「ALLOWED_USER_IDS 为空 → 返回 True」，
    # 漏配一次环境变量就等于把 bot 开放给全网（还能自助审批）。
    # 现在只认两类人：管理员（ADMIN_IDS）与库里已审批的（APPROVED_IDS）。
    # APPROVED_IDS 是 auth_users 表的内存镜像，启动时加载、审批时同步更新，
    # 这样 allowed() 保持同步调用（它被几十处业务代码依赖），无需改成 async。
    if not user_id:
        return False
    uid = int(user_id)
    return uid in ADMIN_IDS or uid in APPROVED_IDS


def is_admin(user_id: int | None) -> bool:
    """只有环境变量里指定的管理员能审批授权。"""
    return bool(user_id) and int(user_id) in ADMIN_IDS
async def reload_approved() -> None:
    """把数据库里已授权的用户同步到内存镜像（启动时 + 每次审批后调用）。"""
    try:
        ids = await store.auth_approved_ids()
    except Exception as exc:  # noqa: BLE001
        log.warning("加载授权名单失败: %s", exc)
        return
    APPROVED_IDS.clear()
    APPROVED_IDS.update(ids)
async def deny(update: Update) -> bool:
    """未授权拦截。不再只是冷冰冰拒绝，而是给出自助申请入口。"""
    user = update.effective_user
    if user and allowed(user.id):
        return False
    user_id = user.id if user else 0
    try:
        rec = await store.auth_get(user_id) if user_id else None
    except Exception:  # noqa: BLE001
        rec = None
    text = AE.gate_text(user_id, rec)
    kb = AE.gate_markup(rec)
    if update.callback_query:
        # 尽量把当前消息改写成申请页；改不动（无消息体/超时）就退回弹窗
        try:
            await update.callback_query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
            )
            return True
        except Exception:  # noqa: BLE001
            pass
        with suppress(Exception):
            await __answer_cb(update.callback_query, "此 Bot 需要授权使用", show_alert=True)
        return True
    if update.effective_message:
        await update.effective_message.reply_html(text, reply_markup=kb, disable_web_page_preview=True)
    return True
def sub_token_url(token: str, kind: str = "clash") -> str:
    return f"{PUBLIC_BASE_URL}/sub/{token}/{kind}"
def sub_smart_url(token: str) -> str:
    """按客户端 UA 自动选择格式的单订阅地址。"""
    return f"{PUBLIC_BASE_URL}/sub/{token}"


async def detail_text_async(
    sub: dict[str, Any],
    idx: int,
    nodes: list[dict[str, Any]] | None = None,
    extra: str = "",
) -> str:
    """详情卡（带「短链:」行）—— 2026-12-27 对齐 @haohan_subbot 的订阅详情卡。

    Node bot 的详情卡在「订阅链接」下面有一行 ``短链: <code>…/s/<code></code>``。
    这里用同一条订阅的智能地址 (/sub/<token>) 取短码：db.create_short 对
    「同用户 + 同目标地址」复用同一个 code，所以反复刷新不会换码；取码失败就
    退回旧版卡片（无短链行），不影响详情页其它内容。
    """
    short_url = ""
    try:
        _tok = str(sub.get("token") or "")
        _uid = int(sub.get("user_id") or 0)
        if _tok and _uid:
            _code = await store.create_short(_uid, sub_smart_url(_tok))
            short_url = f"{PUBLIC_BASE_URL}/s/{_code}"
    except Exception:
        short_url = ""
    return detail_text(sub, idx, nodes, extra=extra, short_url=short_url)
def agg_url(token: str, kind: str = "clash") -> str:
    """聚合订阅地址：该用户全部订阅的节点合集，格式与单条订阅一致。
    SEC-02：路径携带 per-user 访问令牌（auth_users.agg_token）而非 TG 数字 ID，
    防止知道 URL 模式者改 ID 横向拉取他人全部订阅。
    """
    return f"{PUBLIC_BASE_URL}/agg/{token}/{kind}"
def agg_smart_url(token: str) -> str:
    """按客户端 UA 自动选择格式的聚合订阅地址（SEC-02：token 化）。"""
    return f"{PUBLIC_BASE_URL}/agg/{token}"
def collect_url(token: str, kind: str = "clash") -> str:
    """单节点合集下载地址（SEC-02：token 化）。"""
    return f"{PUBLIC_BASE_URL}/collect/{token}/{kind}"
def collect_smart_url(token: str) -> str:
    """按客户端 UA 自动选择格式的单节点合集地址（SEC-02：token 化）。"""
    return f"{PUBLIC_BASE_URL}/collect/{token}"
# 客户端格式别名：按钮、URL 和用户输入可能写 ClashMeta、sing-box、
# Quantumult X 等。后端渲染只认一组稳定的 kind；不归一化就会落进
# Clash 兜底，客户端导入后出现 0 节点或格式错误。
FORMAT_LABELS: dict[str, str] = {
    "smart": "智能适配",
    "clash": "Clash Meta",
    "singbox": "Sing-box",
    "base64": "Base64",
    "shadowrocket": "小火箭",
    "surge": "Surge",
    "surfboard": "Surfboard",
    "loon": "Loon",
    "qx": "Quantumult X",
    "egern": "Egern",
}
# ── 手动输入解析 ────────────────────────────────
_SIZE_UNITS = {
    "K": 1 / (1024 * 1024), "KB": 1 / (1024 * 1024),
    "M": 1 / 1024, "MB": 1 / 1024,
    "G": 1.0, "GB": 1.0, "GIB": 1.0,
    "T": 1024.0, "TB": 1024.0, "TIB": 1024.0,
    "P": 1024.0 * 1024, "PB": 1024.0 * 1024,
}
async def next_pls_name(user_id: int) -> str:
    """SEC-02f: 导入订阅时源站未给配置名的兜底名——PLS-xx 顺序号。
    refresh_sub(rename=True) 时源站 profile_name 会自动覆盖为机场名；
    PLS 名不是 host 形态，looks_like_host_name 为 False，不会被域名美化冲掉。
    """
    mx = 0
    for s in await store.list_subs(user_id, with_nodes=False):
        m = re.match(r"^PLS-(\d+)$", str(s.get("name") or "").strip())
        if m:
            mx = max(mx, int(m.group(1)))
    return f"PLS-{mx + 1:02d}"
HINT_KEYS = ("remain_hint", "used_hint", "total_hint", "expire_hint", "reset_days")
# 2026-11-09 源站拒绝证据：convert 抓取失败时用正文判定，只存结论标签，不存原始正文。
# 展示层把它们翻译成人话；last_error 本身保持 "HTTP 403" 等格式不变（健康判定正则依赖）。
ERROR_EVIDENCE_LABELS = {
    "token_error": "源站明确返回：订阅令牌已失效（请重置令牌或重取订阅链接）",
    "account_disabled": "源站明确返回：账号已被停用",
    "cf_challenge": "源站返回 Cloudflare 人机验证（换 UA 或稍后可恢复）",
    "waf_blocked": "源站 WAF 拒绝访问（IP 或地区限制，可能临时）",
    "rate_limited": "源站限流：订阅拉取已暂停（到点自动恢复）",
    "dc_blocked": "源站禁止云服务器 IP 拉取订阅（当前网络不允许拉取订阅，需换出口）",
}
def error_evidence_label(kind: str) -> str:
    """证据标签 → 中文结论；未知标签返回空串，绝不把原始标签拼进消息。"""
    return ERROR_EVIDENCE_LABELS.get(str(kind or ""), "")
def error_evidence_of(sub: dict[str, Any]) -> str:
    """从 hints_json 取最近一次抓取失败的源站结论；没有则返回空串。"""
    return str(_hints_map(sub).get("error_evidence") or "")
def error_evidence_line(sub: dict[str, Any]) -> str:
    """详情页/回执用的证据行（已 HTML 转义）；无证据时返回空串。"""
    label = error_evidence_label(error_evidence_of(sub))
    return f"🔎 {html.escape(label)}" if label else ""
def _hints_of(meta: dict[str, Any], old: str = "") -> str:
    """把正文线索序列化后存进 DB（刷新失败时也能保留上次的线索）。
    2026-11-09：抓取失败时 convert 会在 meta 里放 _error_evidence 标签；
    证据语义是「最近一次抓取的源站结论」，本次没有就清掉旧证据，避免超时后
    还挂着上次的「令牌已失效」。其它正文线索按原规则保留。
    """
    picked = {k: meta.get(k) for k in HINT_KEYS if meta.get(k) not in (None, "")}
    base = {}
    if old:
        try:
            parsed = json.loads(old) if isinstance(old, str) else dict(old)
            if isinstance(parsed, dict):
                base = parsed
        except Exception:
            base = {}
    base.pop("error_evidence", None)
    base.pop("error_evidence_at", None)
    if str(meta.get("_error_evidence") or ""):
        base["error_evidence"] = str(meta["_error_evidence"])
        base["error_evidence_at"] = int(meta.get("_error_evidence_at") or time.time())
    # 2026-12-24：限流解锁时刻（unix 秒）——健康文案据此显示「HH:MM:SS 后恢复」。
    # 本次没带解锁时刻（已成功/非 429 失败）就清掉旧值，避免一直挂着过期的恢复时间。
    _rl_until = int(meta.get("_rate_limit_until") or 0)
    if _rl_until > 0:
        base["rate_limit_until"] = _rl_until
    else:
        base.pop("rate_limit_until", None)
    base.update(picked)
    return json.dumps(base, ensure_ascii=False) if base else ""
# 2026-10-30 详情页「直接读」限流：同一订阅 60 秒内只现场重读一次
DETAIL_AUTOREAD_GAP = 60
_DETAIL_AUTOREAD_AT: dict[int, float] = {}
def _detail_autoread_allowed(sub_id: int) -> bool:
    now = time.time()
    if now - _DETAIL_AUTOREAD_AT.get(int(sub_id), 0) < DETAIL_AUTOREAD_GAP:
        return False
    _DETAIL_AUTOREAD_AT[int(sub_id)] = now
    return True
async def _refresh_sub_impl(user_id: int, sub: dict[str, Any], rename: bool = False, *, fetch_result: tuple | None = None) -> dict[str, Any]:
    # 本地上传与合集没有远程源站，保留已入库数据。
    source_url = str(sub.get("url") or "")
    if source_url.startswith(("uploaded://", "collect://")):
        stored = await store.get_sub(user_id, int(sub["id"])) or sub
        if str(stored.get("last_error") or "").startswith(("unsupported scheme: uploaded", "unsupported scheme: collect")):
            return await store.update_sub(user_id, int(sub["id"]), last_error=None, fail_streak=0, err_kind=None) or stored
        return stored
    nodes, meta, err = fetch_result if fetch_result is not None else await fetch_subscription(sub["url"])
    fields: dict[str, Any] = {"last_error": err}
    if not err:
        fields["nodes_json"] = json.dumps(nodes, ensure_ascii=False)
    # 手动设定过流量/到期的订阅：源站值不再覆盖（用户明确知道自己套餐）
    # 注意：仍要更新 traffic_* 作为「源站原始值」保留，展示层用 eff_* 优先取手动值，
    # 这样清除手动值时能立刻回退到源站数据，不需要再刷新一次。
    #
    # 失败时保留上次已知值：403/429/超时/500 只代表本次抓取失败，不能把
    # 客户端里的流量和到期时间清空。成功但源站确实没给字段时仍写入 None，
    # 允许元数据从「有」变成「无」，不会永久锁住旧套餐。
    if not err:
        fields["traffic_used"] = meta.get("traffic_used")
        fields["traffic_total"] = meta.get("traffic_total")
        fields["expire_at"] = meta.get("expire_at")
        fields["hints_json"] = _hints_of(meta)
    # 2026-11-09：失败时把源站正文结论并进 hints_json；成功时清掉旧证据。
    # 不覆盖 last_error 文本格式（健康判定依赖 "HTTP 403" 正则）。
    if err:
        fields["hints_json"] = _hints_of(meta, str(sub.get("hints_json") or ""))
    # 名称规则：
    #  1) 用户手动改名后锁定(name_locked)，任何来源都不再覆盖；
    #  2) 源站给了配置名 → 用于「刚添加」或「当前是域名兜底名」的情况；
    #  3) 源站没给配置名 → 把当前的域名兜底名美化成短名（cool.xxx.workers.dev → xxx）。
    profile_name = (meta.get("profile_name") or "").strip()
    cur_name = str(sub.get("name") or "").strip()
    if not err and not sub.get("name_locked"):
        if profile_name and (rename or looks_like_host_name(cur_name)):
            fields["name"] = profile_name
        elif not profile_name and looks_like_host_name(cur_name):
            pretty = pretty_host_name(sub.get("url") or "")
            if pretty and pretty != cur_name:
                fields["name"] = pretty
    # SB-28：连续失败次数 / 上次成功时间 / 错误类型统一在这里维护（手动、批量、自动刷新都计入）
    if err:
        fields["fail_streak"] = int(sub.get("fail_streak") or 0) + 1
        fields["err_kind"] = fetch_err_kind(err)
    else:
        fields["fail_streak"] = 0
        fields["last_ok_at"] = int(time.time())
        fields["err_kind"] = None
    updated = await store.update_sub(user_id, int(sub["id"]), **fields)
    invalidate_sub_cache("refresh")
    return updated or sub
# 2026-11-27 单飞（single-flight）：同一订阅的并发刷新只允许一次源站请求。
# 背景：后台自动刷新（auto_refresh_loop）与用户点「🔄 刷新」/ 详情页自动重读
# 可能同时打到同一条订阅 -> 两次抓取、两次写库，机场侧限速更容易被触发，
# fail_streak 也会被重复累加。这里按 (user_id, sub_id, rename) 共享同一个 Task，
# 后到的调用直接复用前一次的结果。
# 注意：带 fetch_result 的调用（add_verified_subscription 已提前抓过）不参与单飞，
# 否则会拿到别人的抓取结果。
_REFRESH_INFLIGHT: dict[tuple[int, int, bool], asyncio.Task] = {}

# 2026-12-07：自动刷新撞到限流/WAF（429 等）时不再白等一整个间隔。
# 记下 sub_id -> 允许重试的时间戳；到点把 last_checked_at 拉回过去，
# 让 list_due_subscriptions 立刻重新捞它（不缩短正常间隔，只补失败重试）。
_REFRESH_RETRY_AT: dict[int, float] = {}
REFRESH_RETRY_DELAY = 600        # 失败后 10 分钟重试
REFRESH_RETRY_MAX_STREAK = 3     # 连续失败 3 次就放弃，等下一个正常间隔



async def refresh_sub(user_id: int, sub: dict[str, Any], rename: bool = False,
                      *, fetch_result: tuple | None = None) -> dict[str, Any]:
    if fetch_result is not None:
        return await _refresh_sub_impl(user_id, sub, rename, fetch_result=fetch_result)
    key = (int(user_id), int(sub["id"]), bool(rename))
    running = _REFRESH_INFLIGHT.get(key)
    if running is not None and not running.done():
        return await asyncio.shield(running)
    task = asyncio.ensure_future(_refresh_sub_impl(user_id, sub, rename))
    _REFRESH_INFLIGHT[key] = task

    def _settle(t: "asyncio.Task", _key: tuple[int, int, bool] = key) -> None:
        # 先摘除再取异常：所有调用方都被取消时也要把异常取走，
        # 避免 "Task exception was never retrieved" 噪声日志。
        if _REFRESH_INFLIGHT.get(_key) is t:
            _REFRESH_INFLIGHT.pop(_key, None)
        if not t.cancelled():
            t.exception()

    task.add_done_callback(_settle)
    return await asyncio.shield(task)


def _bj_hms(ts: int) -> str:
    """unix 秒 → 北京时间 HH:MM:SS（VPS 时区是 UTC，不能直接用 localtime）。"""
    return time.strftime('%H:%M:%S', time.gmtime(int(ts) + 8 * 3600))

def _add_err_text(error: str | None, meta: dict[str, Any] | None) -> str:
    """添加失败时给用户看的错误文案：429 + Retry-After 就把解锁时刻写出来。"""
    msg = str(error or "未解析到可用节点")
    until = int((meta or {}).get("_rate_limit_until") or 0)
    if until > time.time():
        left = int(until - time.time())
        at = _bj_hms(until)
        return (f"HTTP 429 源站限流，拉取已暂停：北京时间 {at} 后可重试"
                f"（还有 {(left + 59) // 60} 分钟）；已导入的节点配置仍可用")
    return msg

async def add_verified_subscription(user_id: int, name: str, url: str, *, name_locked: bool = False) -> tuple[dict[str, Any] | None, str | None]:
    result = await fetch_subscription(url)
    nodes, _meta, error = result
    if error or not nodes:
        return None, _add_err_text(error, _meta)
    # 2026-12-18：统一命名要带服务商 → 入库前查一遍 ASN（失败不影响添加）
    try:
        await UNIFY.warm_providers(nodes)
    except Exception:
        pass
    sub = await store.add_sub(user_id, name, url)
    if name_locked:
        sub = await store.update_sub(user_id, int(sub["id"]), name_locked=1) or sub
    sub = await refresh_sub(user_id, sub, rename=not name_locked, fetch_result=result)
    return sub, None
async def nodes_with_rules(user_id: int, sub: dict[str, Any]) -> list[dict[str, Any]]:
    """Return stored nodes after this subscription's ordered rule pipeline."""
    stored = nodes_of(sub)
    if not stored:
        stored = await _rescue_nodes(user_id, sub)
    rules = await store.list_subscription_rules(user_id, int(sub["id"]))
    nodes = apply_rules_to_nodes(stored, rules)
    # 2026-12-18：节点名统一（🇭🇰 香港 DMIT 01）—— 详情 / 导出 / 延迟测试同一套名字
    try:
        nodes = UNIFY.unify_node_names(nodes)
    except Exception:
        pass
    return nodes
async def _rescue_nodes(user_id: int, sub: dict[str, Any]) -> list[dict[str, Any]]:
    """nodes_json 为空时的救援：拉一次自己的配置再解析。拿不到就返回空列表，不抛错。"""
    sub_id = int(sub["id"])
    url = str(sub.get("url") or "")
    if url.startswith("uploaded://"):
        # 本地导入的正文只存在 nodes_json 里，空了就没有可重解析的来源
        return []
    hints: dict[str, Any] = {}
    try:
        hints = json.loads(sub.get("hints_json") or "{}")
    except Exception:
        hints = {}
    if not isinstance(hints, dict):
        hints = {}
    bodies: list[tuple[str, str]] = []
    text = await _fetch_sub_text(sub)
    if text:
        bodies.append(("fetch", text))
    last_error = str(sub.get("last_error") or "").lower()
    cached = hints.get("raw") or hints.get("cache_body") or ""
    if cached and ("次数" in last_error or "too many" in last_error or "limit" in last_error):
        bodies.append(("cache", str(cached)))
    for kind, body in bodies:
        nodes = parse_nodes_from_text(body)
        if not nodes:
            continue
        if kind == "fetch":
            hints = dict(hints)
            hints["raw"] = body[:400000]
        try:
            await store.update_sub(user_id, sub_id,
                                   nodes_json=json.dumps(nodes, ensure_ascii=False),
                                   hints_json=json.dumps(hints, ensure_ascii=False),
                                   last_error=None, fail_streak=0, err_kind=None)
        except Exception as exc:
            log.warning("rescue persist failed sub=%s: %s", sub_id, exc)
        log.info("rescue nodes: sub=%s got=%d via=%s", sub_id, len(nodes), kind)
        return nodes
    return []
async def _fetch_sub_text(sub: dict[str, Any]) -> str:
    """用订阅自己的 token 拉一份配置正文（与客户端/导出看到的一致）。"""
    if os.environ.get("PROBE_OFFLINE") == "1":
        return ""
    token = str(sub.get("token") or "")
    if not token:
        return ""
    for base in (PUBLIC_BASE_URL, "http://127.0.0.1:%d" % int(HTTP_PORT)):
        link = f"{str(base).rstrip('/')}/sub/{token}/clash"
        try:
            timeout = aiohttp.ClientTimeout(total=20)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(link, headers={"User-Agent": "clash.meta"}) as resp:
                    if resp.status >= 400:
                        continue
                    return await resp.text(errors="replace")
        except Exception:
            continue
    return ""
async def sub_by_display_index(user_id: int, index: int) -> dict[str, Any] | None:
    """Resolve the numbered list position shown in Telegram to its DB row."""
    subs = await store.list_subs(user_id, with_nodes=False)
    if index < 1 or index > len(subs):
        return None
    return subs[index - 1]
def _rule_help() -> str:
    return (
        "⚙️ <b>订阅处理规则</b>\n\n"
        "规则按添加顺序执行，只影响导出和预览，不修改源订阅：\n"
        "• <code>include 香港</code> 只保留匹配节点\n"
        "• <code>exclude 过期|剩余</code> 排除匹配节点\n"
        "• <code>rename (HK|Hong Kong) 香港</code> 正则重命名\n"
        "• <code>type vless</code> 只保留协议\n"
        "• <code>sort name</code> 按名称排序\n"
        "• <code>dedup</code> 按连接信息去重\n\n"
        "发送 <code>规则清单</code> 查看，发送 <code>规则清空</code> 清空。"
    )
def _rule_keyboard(rules: list[dict[str, Any]], sub_id: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for rule in rules[:12]:
        action = str(rule.get("action") or "")
        value = str(rule.get("value") or "")
        replacement = str(rule.get("replacement") or "")
        label = f"🗑 {action}"
        if value:
            label += f" {value}"
        if replacement:
            label += f" → {replacement}"
        rows.append(
            [
                InlineKeyboardButton(
                    label[:60],
                    callback_data=f"rule:del:{sub_id}:{int(rule['id'])}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("🧪 预览结果", callback_data=f"rule:preview:{sub_id}"),
            InlineKeyboardButton("🗑 清空规则", callback_data=f"rule:clear:{sub_id}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("⬅️ 返回订阅", callback_data=f"sub:open:{sub_id}:0"),
            InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
        ]
    )
    return InlineKeyboardMarkup(rows)
async def render_rules(user_id: int, sub_id: int) -> tuple[str, InlineKeyboardMarkup]:
    sub = await store.get_sub(user_id, sub_id)
    if not sub:
        return "订阅不存在。", InlineKeyboardMarkup(
            [[InlineKeyboardButton("🏠 主菜单", callback_data="list:home")]]
        )
    rules = await store.list_subscription_rules(user_id, sub_id)
    lines = [
        f"⚙️ <b>{html.escape(str(sub['name']))}</b>",
        f"已配置规则：{len(rules)} 条",
        "",
    ]
    if rules:
        for index, rule in enumerate(rules, start=1):
            action = str(rule.get("action") or "")
            value = str(rule.get("value") or "")
            replacement = str(rule.get("replacement") or "")
            detail = f"{action} {value}".strip()
            if replacement:
                detail += f" → {replacement}"
            lines.append(f"{index}. <code>{html.escape(detail)}</code>")
    else:
        lines.append("暂无规则。发送下面的示例即可添加：")
        lines.append("<code>include 香港</code>")
    lines.append("")
    lines.append("<i>规则只影响输出，不会删除原订阅节点。</i>")
    return "\n".join(lines), _rule_keyboard(rules, sub_id)
# 真实延迟是否生效（旧字段：其它模块/报告还在读它，判定统一走 probe_mode()）
REAL_MODE: dict[str, Any] = {"on": False, "source": "tcp"}

# 刷新单条订阅时抽几个节点测延迟；批量更新后最多抽多少个节点做「延迟抽样」
LAT_REFRESH_SAMPLE = int(os.getenv("LAT_REFRESH_SAMPLE", "6") or 6)
LAT_OVERVIEW_MAX = int(os.getenv("LAT_OVERVIEW_MAX", "12") or 12)
# 兼容旧环境变量名（部署脚本里可能还写着 SPEED_*）
SPEED_REFRESH_SAMPLE = LAT_REFRESH_SAMPLE
SPEED_OVERVIEW_MAX = LAT_OVERVIEW_MAX


def probe_mode() -> str:
    """报告用模式：内核可用就是 real（经代理访问国内目标量真实延迟），否则 tcp。

    2026-11-28：以前看 REAL_MODE["on"]（上一次是否成功过），一次失败就把后面
    所有报告降级成 TCP 延迟，用户以为节点只能握手。现在只看内核可用性，
    测不通就照实显示红灯，不用 TCP 数字冒充真实延迟。
    """
    try:
        return "real" if SPR.available() else "tcp"
    except Exception:  # noqa: BLE001
        return "tcp"


def _apply_phone_exit() -> None:
    """把报告里的「出口」换成执行器实测的真实位置。

    2026-12-02：设备挂着代理时（fake-ip + 境外出口），「你的手机移动网络」
    这句话会误导用户 —— 他看到的 400~800ms 是绕路绕的，不是国内直连。
    """
    try:
        import cnretest_ext as _CNMOD
        info = dict(getattr(_CNMOD, "LAST_EXIT", {}) or {})
        country = str(info.get("country") or "").strip()
        city = str(info.get("city") or "").strip()
        isp = str(info.get("isp") or "").strip()
        ip = str(info.get("ip") or "").strip()
        if not (country or ip):
            return
        place = " ".join(x for x in (country, city) if x)
        detail = " · ".join(x for x in (place, isp, ip) if x)
        _SF.SOURCE_LINE["phone"] = f"✅ <i>出口：{html.escape(detail)}（执行器实测）</i>"
    except Exception:  # noqa: BLE001
        pass


async def run_latency_test(
    nodes: list[dict[str, Any]],
    timeout: float | None = None,
    batch: int | None = None,
) -> list[ProbeResult]:
    """延迟测试（2026-11-29 爸爸要求：必须本机真实网络出发）。

    优先级：
      ① 手机侧执行器在线 → 投队列，用手机自己的网络逐节点实测（cnretest_ext）
      ② 手机离线 → VPS 本地 mihomo 内核（报告明示「VPS 出口」，不冒充国内实测）
      ③ 内核也没有 → TCP 握手探测（报告明示「未做真实出网验证」）
    """
    # ── ① 手机真实网络 ──
    try:
        import cnretest_ext as _CN
        _phone = _CN.available() and await _CN.consumer_online()
        if _phone:
            res = await _CN.latency_probe(nodes, timeout=timeout or 20.0)
            if res:
                REAL_MODE["on"] = any(getattr(r, "ok", False) for r in res)
                REAL_MODE["source"] = "phone"
                _SF.REAL_SOURCE = "phone"
                _apply_phone_exit()
                return res
    except Exception as exc:  # noqa: BLE001
        log.warning("手机侧延迟测试不可用，继续回退: %s", exc)

    # ── ② VPS 本地内核 ──
    if SPR.available():
        try:
            results = await SPR.latency_probe(
                nodes,
                timeout=timeout or SPR.LAT_MAX_TIME,
                batch=batch,
            )
            REAL_MODE["on"] = any(r.ok for r in results)
            REAL_MODE["source"] = "vps"
            _SF.REAL_SOURCE = "vps"
            return results
        except Exception as exc:  # noqa: BLE001
            log.warning("真实延迟测试异常，回退 TCP: %s", exc)

    # ── ③ TCP 握手 ──
    REAL_MODE["on"] = False
    REAL_MODE["source"] = "tcp"
    _SF.REAL_SOURCE = "tcp"
    return await probe_nodes(nodes, timeout=timeout or 2.5)


async def latency_overview(
    plan: list[tuple[str, list[dict[str, Any]]]],
    *,
    per_sub: int = 1,
    limit: int | None = None,
    batch: int | None = None,
) -> str:
    """按订阅抽样跑一次国内真实延迟测试，返回「每条订阅最低延迟节点」的小结。

    plan 是 [(订阅名, 节点列表)]。抽样规则：每条订阅取前 per_sub 个节点，总数
    不超过 limit —— 真实出网要起 mihomo、逐个探测，抽样只为回答「哪条订阅现在
    反应更快」。任何异常都被吃掉：更新订阅的主体结论不能因为探测失败而丢失。
    """
    try:
        if not SPR.available():
            return ""
    except Exception:  # noqa: BLE001
        return ""
    cap = int(limit or LAT_OVERVIEW_MAX)
    sampled: list[dict[str, Any]] = []
    owner: dict[str, str] = {}
    for sub_name, nodes in plan:
        taken = 0
        for node in nodes or []:
            name = str(node.get("name") or "")
            # 同名节点在探测结果里会互相覆盖，重复的直接跳过（先来先得）
            if not name or name in owner:
                continue
            if len(sampled) >= cap:
                break
            owner[name] = str(sub_name)
            sampled.append(node)
            taken += 1
            if taken >= per_sub:
                break
        if len(sampled) >= cap:
            break
    if not sampled:
        return ""
    try:
        results = await run_latency_test(sampled, batch=batch)
    except Exception as exc:  # noqa: BLE001
        log.warning("延迟抽样失败（不影响更新结果）: %s", exc)
        return ""
    best: dict[str, ProbeResult] = {}
    for result in results:
        if not result.ok or not result.latency_ms:
            continue
        name = owner.get(result.node_name)
        if not name:
            continue
        current = best.get(name)
        if current is None or float(result.latency_ms) < float(current.latency_ms or 1e9):
            best[name] = result
    if not best:
        return f"📶 <i>延迟抽样：{len(sampled)} 个节点都没测通（节点或线路问题，可点单条详情看原因）。</i>"
    ranked = sorted(best.items(), key=lambda kv: float(kv[1].latency_ms or 1e9))
    lines = [f"📶 <b>延迟抽样（国内目标 · {len(sampled)} 个节点）</b>"]
    for sub_name, result in ranked[:8]:
        lines.append(
            f"· {html.escape(sub_name[:18])} — {result.latency_ms:.0f} ms"
            f" · <i>{html.escape(result.node_name[:18])}</i>"
        )
    if len(ranked) > 8:
        lines.append(f"<i>另有 {len(ranked) - 8} 条订阅未展开，可在订阅详情里单条测试</i>")
    return "\n".join(lines)


# 兼容旧调用名（历史脚本 / 测试仍按 speed_overview 调）
speed_overview = latency_overview
def _snapshot(nodes: list[dict[str, Any]]) -> dict[str, str]:
    return {
        "|".join(
            str(node.get(field) or "")
            for field in ("type", "server", "port", "uuid", "password")
        ): str(node.get("name") or "")
        for node in nodes
    }
async def auto_refresh_summary(
    sub: dict[str, Any],
    previous_snapshot: dict[str, str] | None = None,
) -> tuple[str, bool]:
    """Refresh one subscription and return a Telegram-ready summary."""
    user_id = int(sub["user_id"])
    # 2026-12-07：全程用 strip_placeholder_nodes —— 吹雪云把「剩余流量：987.11 GB」
    # 伪装成普通节点，名字随流量实时变化，会天天被判成「改名」而反复推送。
    old_snapshot = (
        previous_snapshot
        if previous_snapshot is not None
        else _snapshot(strip_placeholder_nodes(await nodes_for_probe(user_id, sub)))
    )
    refreshed = await refresh_sub(user_id, sub)
    new_nodes = strip_placeholder_nodes(await nodes_for_probe(user_id, refreshed))
    added, removed, renamed = diff_snapshots(old_snapshot, _snapshot(new_nodes))
    changed = bool(added or removed or renamed)
    lines = [f"🔄 <b>{html.escape(str(refreshed['name']))}</b> 已自动刷新"]
    if refreshed.get("last_error"):
        lines.append(f"⚠️ 错误：{html.escape(str(refreshed['last_error'])[:120])}")
    else:
        lines.append(f"节点数：{len(new_nodes)}")
    if changed:
        if added:
            lines.append(f"＋ 新增：{html.escape(', '.join(added[:8]))}")
        if removed:
            lines.append(f"－ 删除：{html.escape(', '.join(removed[:8]))}")
        if renamed:
            lines.append(f"✏️ 改名：{html.escape(', '.join(renamed[:8]))}")
    else:
        lines.append("节点没有变化。")
    return "\n".join(lines), changed
async def render_list(user_id: int, page: int = 0, sort_mode: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    subs = await store.list_subs(user_id, with_nodes=False)
    # 合集是虚拟指针（节点在 temp_nodes），列表不再给它留一行；入口只有「🧩 节点合集」
    subs = [s for s in subs if not str(s.get("url") or "").startswith("collect://")]
    if sort_mode is None:
        try:
            saved = await store.get_feature_setting(int(user_id), "sort_mode", "默认")
        except Exception:
            saved = "默认"
        sort_mode = saved if saved in ("默认", "流量", "到期", "名称") else "默认"
    if sort_mode == "流量":
        subs.sort(key=sort_key_remain, reverse=True)
    elif sort_mode == "到期":
        subs.sort(key=lambda s: s.get("expire_at") or 99999999999)
    elif sort_mode == "名称":
        subs.sort(key=lambda s: str(s.get("name") or ""))
    page_size = 8
    now = int(time.time())
    soon_count = sum(
        1 for s in subs
        if s.get("expire_at") and 0 <= s["expire_at"] - now <= 14 * 86400
    )
    if not subs:
        return "📁 <b>订阅列表为空</b>\n\n直接发送订阅链接即可添加。", InlineKeyboardMarkup(
            [[InlineKeyboardButton("🏠 主菜单", callback_data="list:home")]]
        )
    total_pages = max(1, (len(subs) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    chunk = subs[start : start + page_size]
    items = [(start + i, sub) for i, sub in enumerate(chunk, start=1)]
    text = f"📁 <b>订阅列表 共{len(subs)}个 | 🟠{soon_count}个临期 | 第{page + 1}/{total_pages}页</b>"
    return text, list_keyboard(page, len(subs), page_size, items)
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # ── 检查是否有私密分享单次临时授权参数 (claim_{code}) ────────────────────────────
    args = context.args or []
    if args and args[0].startswith("claim_"):
        code = args[0][6:]
        user_id = update.effective_user.id if update.effective_user else 0
        ok, msg, share = await store.claim_share(code, user_id)
        if not ok:
            await update.effective_message.reply_html(
                f"🔒 <b>私密分享领取失败</b>\n\n原因: <code>{html.escape(msg)}</code>\n\n"
                "<i>此分享可能已被领完、已过期或限制了指定接收人。</i>"
            )
            return
        sender = html.escape(share.get("sender_name") or "用户")
        claimed = share.get("claimed_count", 1)
        max_v = share.get("max_views", 1)
        split_body = format_split_share_content(share["content"])
        resp_text = (
            "🎁 <b>您已成功领取私密分享：</b>\n\n"
            f"👤 来自: {sender}\n"
            f"📦 领取进度: <code>{claimed}/{max_v}</code>\n\n"
            f"{split_body}\n\n"
            "💡 <b>轻触上方灰底内容即可直接复制。</b>\n"
            "<i>（本次为单次私密提取临时授权，不包含 Bot 管理员权限）</i>"
        )
        await update.effective_message.reply_html(
            resp_text,
            disable_web_page_preview=True,
        )
        # ── 同步更新群聊里的原卡片消息 (若已捕获 inline_message_id) ───────────────────
        imid = share.get("inline_message_id")
        if imid:
            bot_username = get_bot_username(context.bot)
            target_uid = share.get("target_user_id")
            if claimed >= max_v:
                new_card_text = (
                    "🔒 <b>私密分享 (已领完)</b>\n\n"
                    f"👤 来自: {sender}\n"
                    f"📦 份数: <code>{claimed}/{max_v}</code> (已满)\n"
                    "<i>此分享已全部被领取。</i>"
                )
                with suppress(Exception):
                    await context.bot.edit_message_text(
                        inline_message_id=imid,
                        text=new_card_text,
                        parse_mode=ParseMode.HTML,
                    )
            else:
                new_card_text = (
                    "🔒 <b>私密分享</b>\n\n"
                    f"👤 来自: {sender}\n"
                    f"📦 份数: <code>{claimed}/{max_v}</code>\n"
                )
                if target_uid:
                    new_card_text += f"🎯 指定接收人: <code>{target_uid}</code>\n"
                new_card_text += "\n<i>点击下方按钮即可进入 Bot 领取内容并一键复制。</i>"
                btn_lbl = f"🎁 领取 ({claimed}/{max_v})" if max_v > 1 else "🎁 领取"
                with suppress(Exception):
                    await context.bot.edit_message_text(
                        inline_message_id=imid,
                        text=new_card_text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton(btn_lbl, url=f"https://t.me/{bot_username}?start=claim_{code}")]
                        ]),
                    )
        return
    # 无单次授权参数时，严格执行管理员白名单检查
    if await deny(update):
        return
    name = update.effective_user.first_name or "用户"
    await update.effective_message.reply_text(
        f"👋 你好，{name}！\n\n"
        "🤖 订阅管理机器人\n"
        "发送订阅链接，或发送文本 / 上传 .txt、.log、.yaml、.yml 文件，"
        "可进行订阅查询、节点解析、导出节点和短链生成。\n"
        "更多内容请查看帮助菜单。",
        reply_markup=MAIN_KB,
    )
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    await update.effective_message.reply_html(HELP_TEXT, reply_markup=MAIN_KB, disable_web_page_preview=True)
AD_MODES = ("off", "lite", "full")
async def cmd_ad(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """去广告开关：/ad [lite|full|off]"""
    if await deny(update):
        return
    user_id = update.effective_user.id
    args = context.args or []
    cur = await ad_mode_of(user_id)
    if not args:
        # 加一个按钮直接切换开关 —— 面板本身是只读说明，用户常找不到怎么开
        if cur == "off":
            label = "🛡 一键开启去广告（精简版）"
            nxt = "lite"
        else:
            label = "🚫 关闭去广告"
            nxt = "off"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(label, callback_data=f"ad:toggle:{nxt}"),
        ]])
        await update.effective_message.reply_html(
            AB.ad_panel_text(cur), reply_markup=kb, disable_web_page_preview=True
        )
        return
    arg = args[0].strip().lower()
    mapping = {
        "lite": "lite", "精简": "lite", "国内": "lite", "on": "lite", "开": "lite", "开启": "lite",
        "full": "full", "全量": "full",
        "off": "off", "关": "off", "关闭": "off", "close": "off",
    }
    mode = mapping.get(arg)
    if mode is None:
        await update.effective_message.reply_html(
            "用法：<code>/ad lite</code> · <code>/ad full</code> · <code>/ad off</code>"
        )
        return
    await store.set_feature_setting(user_id, "adblock", mode)
    invalidate_sub_cache("adblock")
    if mode == "off":
        msg = "\U0001F6AB <b>去广告已关闭</b>"
    else:
        label = "全量" if mode == "full" else "精简（仅国内）"
        msg = (
            f"\U0001F6E1 <b>去广告已开启 · {label}</b>\n\n"
            "生效格式：\n"
            "<blockquote>Clash Meta · Surge · Loon · 圈X · Sing-box</blockquote>\n"
            "<i>到客户端里「更新」一下订阅即可生效</i>\n\n"
            "小火箭需单独装模块，见 <code>/ad</code> 面板。"
        )
    await update.effective_message.reply_html(msg, reply_markup=MAIN_KB, disable_web_page_preview=True)
async def cmd_anytls(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """anytls 兼容开关：/anytls [keep|hide]
    anytls 需要 sing-box 1.12+ / 较新 mihomo；旧内核见到该类型会拒绝加载
    整份配置，所以给老客户端用户一个「隐藏 anytls」的选项。
    """
    if await deny(update):
        return
    user_id = update.effective_user.id
    args = context.args or []
    cur = await anytls_mode_of(user_id)
    if not args:
        nxt = "hide" if cur == "keep" else "keep"
        label = "🧬 隐藏 anytls（兼容旧内核）" if cur == "keep" else "🔬 保留 anytls（恢复默认）"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(label, callback_data=f"anytls:toggle:{nxt}"),
        ]])
        await update.effective_message.reply_html(
            anytls_panel_text(cur), reply_markup=kb, disable_web_page_preview=True
        )
        return
    arg = args[0].strip().lower()
    mode = {
        "keep": "keep", "on": "keep", "保留": "keep", "开": "keep",
        "hide": "hide", "off": "hide", "隐藏": "hide", "关": "hide",
    }.get(arg)
    if mode is None:
        await update.effective_message.reply_html(
            "用法：<code>/anytls keep</code>（保留）· <code>/anytls hide</code>（隐藏）"
        )
        return
    await store.set_feature_setting(user_id, "anytls", mode)
    invalidate_sub_cache("anytls")
    if mode == "hide":
        msg = (
            "🧬 <b>已隐藏 anytls 节点</b>\n\n"
            "<i>订阅里不再包含 anytls。旧内核（sing-box 1.11 及更早）"
            "现在可以正常导入整份配置。</i>"
        )
    else:
        msg = "🔬 <b>已恢复保留 anytls 节点</b>\n\n<i>需要 sing-box 1.12+ 或较新的 mihomo。</i>"
    await update.effective_message.reply_html(msg, reply_markup=MAIN_KB, disable_web_page_preview=True)
async def cmd_nf(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """订阅节点过滤：/nf [订阅] add|del|clear <关键词...>（与 @haohan_subbot 的 /nf 同款 UX）。
    底层复用订阅规则引擎（exclude 动作），聚合与单订阅导出都生效。
    """
    if await deny(update):
        return
    user_id = update.effective_user.id
    args = list(context.args or [])
    subs = await store.list_subs(user_id, with_nodes=False)
    if not args:
        lines = []
        for s in subs:
            rules = await store.list_subscription_rules(user_id, int(s["id"]))
            if rules:
                desc = "、".join(f"{r['action']}:{r['value']}" for r in rules[:6])
                lines.append(f"· {html.escape(str(s['name']))} — <code>{html.escape(desc)}</code>")
        text = ["🧷 <b>节点过滤</b>（与 @haohan_subbot 同款）"]
        if lines:
            text.append("<blockquote>" + "\n".join(lines) + "</blockquote>")
        else:
            text.append("<i>（还没有任何过滤规则）</i>")
        text += [
            "",
            "<b>用法</b>",
            "<code>/nf 自用 add 辣子鸡</code> — 给订阅加剔除关键词",
            "<code>/nf 自用 del 辣子鸡</code> — 删除关键词",
            "<code>/nf 自用 clear</code> — 清空该订阅规则",
            "<code>/nf 3 add 关键词</code> — 用 /list 编号也行",
            "<i>命中关键词的节点渲染时剔除（匹配名称/服务器，不分大小写）；聚合与单订阅导出都生效。</i>",
            "<i>高级玩法（rename/type/sort/dedup）：发「规则管理」。</i>",
        ]
        await update.effective_message.reply_html("\n".join(text))
        return
    ref = args[0]
    kws = [k.strip() for k in args[1:] if k.strip()]
    op = "add"
    if kws and kws[0].casefold() in ("add", "exclude", "del", "remove", "rm", "clear", "清空"):
        op = kws.pop(0).casefold()
        if op == "exclude":
            op = "add"
    # 解析订阅：/list 编号 → 名称/标题包含匹配（唯一命中才认）
    sub: dict[str, Any] | None = None
    if ref.isdigit():
        sub = await sub_by_display_index(user_id, int(ref))
    if sub is None:
        cands = [s for s in subs if ref.casefold() in str(s["name"]).casefold()]
        if len(cands) == 1:
            sub = cands[0]
    if sub is None:
        await update.effective_message.reply_html(
            f"⚠️ 找不到订阅「{html.escape(ref)}」。发 /list 看编号和名称。"
        )
        return
    sub_id = int(sub["id"])
    action_msg = ""
    if op in ("del", "remove", "rm"):
        if not kws:
            await update.effective_message.reply_html(
                f"用法：<code>/nf {html.escape(ref)} del 关键词</code>"
            )
            return
        removed = 0
        for r in await store.list_subscription_rules(user_id, sub_id):
            if str(r["action"]).casefold() == "exclude" and any(
                str(r["value"]).casefold() == k.casefold() for k in kws
            ):
                if await store.delete_subscription_rule(user_id, sub_id, int(r["id"])):
                    removed += 1
        action_msg = f"🗑 已删除 {removed} 条剔除规则" if removed else "ℹ️ 没有匹配的剔除规则"
    elif op == "clear":
        n = await store.clear_subscription_rules(user_id, sub_id)
        action_msg = f"🗑 已清空 {n} 条规则"
    else:
        if not kws:
            await update.effective_message.reply_html(
                f"用法：<code>/nf {html.escape(ref)} add 关键词...</code>"
            )
            return
        for k in kws:
            await store.add_subscription_rule(user_id, sub_id, "exclude", k)
        action_msg = f"✅ 已添加 {len(kws)} 条剔除关键词：<code>{html.escape('、'.join(kws))}</code>"
    # 聚合缓存失效：下一次 /agg 拉取即按新规则重建
    for key in [k for k in list(_AGG_CACHE.keys()) if k[0] == user_id]:
        _AGG_CACHE.pop(key, None)
    # 单订阅渲染缓存同步失效（否则规则变了还回旧正文）
    invalidate_sub_cache("rule")
    rules_now = await store.list_subscription_rules(user_id, sub_id)
    now_desc = (
        "、".join(f"{r['action']}:{r['value']}" for r in rules_now[:8]) if rules_now else "（无）"
    )
    await update.effective_message.reply_html(
        f"🧷 <b>节点过滤已更新</b> — {html.escape(str(sub['name']))}\n"
        f"<blockquote>当前规则：<code>{html.escape(now_desc)}</code></blockquote>\n"
        f"{html.escape(action_msg)}\n"
        "<i>聚合缓存已失效，到客户端「更新」即拿过滤版。</i>"
    )
async def cmd_route(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """分流规则开关：/route [on|off]"""
    if await deny(update):
        return
    user_id = update.effective_user.id
    args = context.args or []
    cur = await route_mode_of(user_id)
    if not args:
        # 加一个按钮直接切换开关 —— 面板本身是只读说明，用户常找不到怎么开
        nxt = "off" if cur == "on" else "on"
        label = "🔴 关闭分流规则" if cur == "on" else "🟢 一键开启分流规则"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(label, callback_data=f"route:toggle:{nxt}"),
        ]])
        await update.effective_message.reply_html(
            RT.route_panel_text(cur), reply_markup=kb, disable_web_page_preview=True
        )
        return
    arg = args[0].strip().lower()
    mapping = {
        "on": "on", "开": "on", "开启": "on", "分流": "on", "enable": "on",
        "off": "off", "关": "off", "关闭": "off", "close": "off", "disable": "off",
    }
    mode = mapping.get(arg)
    if mode is None:
        await update.effective_message.reply_html(
            "用法：<code>/route on</code> · <code>/route off</code>"
        )
        return
    await store.set_feature_setting(user_id, "routing", mode)
    invalidate_sub_cache("routing")
    if mode == "off":
        msg = "\U0001F6A6 <b>分流规则已关闭</b>\n\n<i>已有配置会在下次更新时移除分流规则</i>"
    else:
        msg = (
            "\U0001F6A6 <b>分流规则已开启</b>\n\n"
            "生效格式：\n"
            "<blockquote>Clash Meta · Surge · Loon · 圈X · Sing-box</blockquote>\n"
            "<i>到客户端里「更新」一下订阅即可生效</i>"
        )
    await update.effective_message.reply_html(msg, reply_markup=MAIN_KB, disable_web_page_preview=True)
async def _collect_token(user_id: int) -> str:
    """合集短链用的 per-user 访问令牌（SEC-02）。"""
    return await store.get_or_create_agg_token(user_id)


async def _send_collect_link(
    q,
    user_id: int,
    client: str,
    *,
    back_label: str,
    back_callback: str,
) -> bool:
    """给「合集」生成指定格式的短链并回到会话里。返回 False 表示合集为空/该格式无节点。"""
    nodes = await collect_nodes(user_id)
    if not nodes:
        await __answer_cb(q, "合集为空", show_alert=True)
        return False
    kind = normalize_format(client)
    size = len(render_nodes(nodes, kind)) if client != "smart" else 1
    title = format_label(client)
    if not size:
        await __answer_cb(q, f"{title} 无可用节点", show_alert=True)
        return False
    token = await _collect_token(user_id)
    target = collect_smart_url(token) if client == "smart" else collect_url(token, kind)
    code = await store.create_short(user_id, target)
    short = f"{PUBLIC_BASE_URL}/s/{code}"
    text = short_result_text(
        label=title,
        scope=COLLECT_NAME,
        subtitle=f"共 {len(nodes)} 个节点，新增节点后链接不变。",
        short=short,
        client=client,
        deeplink_name=COLLECT_NAME,
    )
    with suppress(Exception):
        await q.message.reply_html(
            text,
            reply_markup=short_result_markup(
                short=short, short_code=code,
                back_label=back_label, back_callback=back_callback,
            ),
            disable_web_page_preview=True,
        )
    return True


def formats_catalog() -> tuple[str, InlineKeyboardMarkup]:
    """格式目录：说明有哪些格式、代码是什么，以及去哪里按对象取链接。

    与 @haohan_subbot 的 formatsText() 同构 —— 全局入口只做「目录」。取链接的对象
    是某一条订阅 / 聚合 / 合集，所以这里给的是入口指路 + 一个合集批量导出。

    2026-11-28：旧实现直接产出「合集」的链接，对象错位（用户点了格式列表想拿的
    是当前订阅的格式），已纠正为目录 + 三处入口指路。
    """
    total = sum(len(items) for _name, items in AB.FORMAT_PLATFORMS.values())
    lines = [
        f"📦 <b>可用格式 · {total} 种</b>",
        "<i>取链接先选对象：订阅详情点「🧩 格式」· 聚合点「📦 聚合订阅」· "
        "合集点「🎯 选择客户端格式」</i>",
    ]
    for group_name, items in AB.FORMAT_PLATFORMS.values():
        lines.append("")
        lines.append(f"<b>{html.escape(group_name)}</b>")
        for key, label, desc in items:
            lines.append(
                f"· <b>{html.escape(label)}</b> <i>{html.escape(desc)}</i>  "
                f"<code>{html.escape(key)}</code>"
            )
    lines.append("")
    lines.append("<i>同一格式在不同客户端共用一份渲染；每条链接只代理它自己的对象。</i>")
    kb = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("📋 合集全格式（txt）", callback_data="fmt:all"),
            InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
        ]]
    )
    return "\n".join(lines), kb


async def build_format_bundle(user_id: int) -> tuple[str, str]:
    """全部格式的短链打包成 txt（filename, content）。合集为空时返回空 content。"""
    nodes = await collect_nodes(user_id)
    if not nodes:
        return "", ""
    token = await _collect_token(user_id)
    stamp = time.strftime("%Y%m%d-%H%M")
    see: set[str] = set()
    lines = [
        "# 单节点合集 · 全部格式链接",
        f"# 生成于 {time.strftime('%Y-%m-%d %H:%M')} · 合集 {len(nodes)} 个有效节点",
        "# 合集加节点不用换链，链接固定；贴进客户端即可导入",
        "",
        "格式\t键\t链接",
    ]
    for platform_items in (AB.FORMAT_PLATFORMS[k][1] for k in AB.FORMAT_PLATFORMS):
        for key, label, _desc in platform_items:
            kind = normalize_format(format_key(key))
            if kind in see:
                continue
            see.add(kind)
            target = collect_smart_url(token) if kind == "smart" else collect_url(token, kind)
            code = await store.create_short(user_id, target)
            lines.append(f"{label}\t{kind}\t{PUBLIC_BASE_URL}/s/{code}")
    return f"合集-全部格式-{stamp}.txt", "\n".join(lines) + "\n"


async def cmd_formats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """格式目录：/formats —— 列出全部格式与代码，取链接到具体对象里点「格式」。"""
    if await deny(update):
        return
    text, kb = formats_catalog()
    await update.effective_message.reply_html(
        text, reply_markup=kb, disable_web_page_preview=True
    )


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    text, kb = await render_list(update.effective_user.id, 0)
    await update.effective_message.reply_html(text, reply_markup=kb, disable_web_page_preview=True)
async def cmd_expire(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    subs = await store.list_subs(update.effective_user.id)
    now = int(time.time())
    soon = []
    for i, sub in enumerate(subs, start=1):
        exp = eff_expire(sub)
        if not exp:
            continue
        days = (exp - now + 86399) // 86400
        if days <= 14:
            soon.append((days, i, sub))
    if not soon:
        future = [
            ((eff_expire(sub) - now + 86399) // 86400, i, sub)
            for i, sub in enumerate(subs, start=1)
            if eff_expire(sub) and not eff_expire_unlimited(sub)
        ]
        nearest = min((d for d, _i, _s in future), default=None)
        text = "⏰ <b>订阅到期</b>\n\n✅ 14 天内没有订阅到期"
        if nearest is not None:
            text += f"\n🟢 最近一个还有 <b>{nearest}</b> 天"
        await update.effective_message.reply_html(
            text,
            reply_markup=MAIN_KB,
            disable_web_page_preview=True,
        )
        return
    soon.sort(key=lambda item: item[0])
    lines = [f"⏰ <b>订阅到期</b> · {len(soon)} 个", ""]
    for days, idx, sub in soon:
        if days < 0:
            when, icon = f"已过期 {-days} 天", "❌"
        elif days == 0:
            when, icon = "今天到期", "🔴"
        elif days <= 3:
            when, icon = f"剩 {days} 天", "🔴"
        else:
            when, icon = f"剩 {days} 天", "🟡"
        lines.append(
            f"{icon} <b>#{idx} {html.escape(str(sub['name']))}</b>\n"
            f"     {when} · {html.escape(format_expire(eff_expire(sub)))}"
        )
    await update.effective_message.reply_html(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 刷新状态", callback_data="list:updateall")],
            [InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0")],
        ]),
        disable_web_page_preview=True,
    )
async def cmd_nodes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """节点查询：/nodes [关键词]，搜索全部订阅节点。"""
    if await deny(update):
        return
    user_id = update.effective_user.id
    query = " ".join(context.args or []).strip().casefold()
    # 2026-11-22 修复（第三次落盘）：直接读库内 nodes_json / 合集缓存，
    # 不再走 nodes_with_rules —— 它触发的 _rescue_nodes 会逐条串行拉公网，
    # 49 条订阅下 /nodes 要 60s+，用户侧表现为卡死。
    subs = await store.list_subs(user_id, with_nodes=True)
    if not subs:
        await update.effective_message.reply_text("暂无订阅。", reply_markup=MAIN_KB)
        return
    matches: list[tuple[str, str, dict[str, Any]]] = []
    coll_nodes: list[dict[str, Any]] | None = None
    for sub in subs:
        try:
            if is_collect_sub(sub):
                if coll_nodes is None:
                    coll_nodes = await collect_nodes(user_id)
                node_list = coll_nodes
            else:
                node_list = json.loads(sub.get("nodes_json") or "[]")
        except Exception:
            node_list = []
        for node in node_list:
            name = str(node.get("name") or "未命名")
            node_type = str(node.get("type") or "?")
            server = str(node.get("server") or "")
            if query and query not in f"{name} {node_type} {server}".casefold():
                continue
            matches.append((str(sub.get("name") or "订阅"), name, node))
    if not matches:
        await update.effective_message.reply_text(
            f"没有找到匹配节点：{query}" if query else "没有可查询的节点。",
            reply_markup=MAIN_KB,
        )
        return
    lines = [f"📡 <b>节点查询</b> · 命中 {len(matches)} 个"]
    if query:
        lines.append(f"<i>关键词：{html.escape(query)}</i>")
    lines.append("")
    for idx, (sub_name, node_name, node) in enumerate(matches[:60], start=1):
        node_type = html.escape(str(node.get("type") or "?").upper())
        lines.append(
            f"<code>{idx:02d}</code> [{node_type}] <b>{html.escape(node_name[:32])}</b>\n"
            f"     <i>{html.escape(sub_name[:24])}</i>"
        )
    if len(matches) > 60:
        lines.append(f"\n<i>… 其余 {len(matches) - 60} 个已省略，可用 /nodes 关键词 缩小范围。</i>")
    await update.effective_message.reply_html(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0")],
            [InlineKeyboardButton("🏠 主菜单", callback_data="list:home")],
        ]),
        disable_web_page_preview=True,
    )
async def cmd_update_all_ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    user_id = update.effective_user.id
    subs = await store.list_subs(user_id)
    if not subs:
        await update.effective_message.reply_text("暂无订阅可更新。", reply_markup=MAIN_KB)
        return
    n = len(subs)
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ 立即更新", callback_data="upd:run"),
            InlineKeyboardButton("❌ 取消", callback_data="upd:cancel"),
        ],
        [InlineKeyboardButton("⏰ 自动刷新设置", callback_data="auto:openpanel")],
    ])
    await update.effective_message.reply_text(
        f"您是否要更新 {n} 条订阅？\n"
        "<i>也可配置定时自动刷新（下方按钮）</i>",
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )
def failed_detail_lines(
    subs: list[dict[str, Any]],
    failed: list[dict[str, Any]],
    max_show: int = 15,
    order: list[dict[str, Any]] | None = None,
) -> str:
    """疑似失效订阅明细：列出具体是哪几条（列表编号 + 名称 + 原因）。
    编号取自 order（刷新前的订阅顺序，即列表页顺序）1..N，方便用户对照后处理。
    注意：refresh_sub 返回的是 store.update_sub 产出的**新 dict**，
    不能按对象身份匹配，必须用订阅 id 关联。
    """
    if not failed:
        return ""
    base = order if order is not None else subs
    pos = {int(x.get("id") or 0): i for i, x in enumerate(base, start=1)}
    lines = []
    for sub in failed[:max_show]:
        n = pos.get(int(sub.get("id") or 0), 0)
        mark = f"<code>{n:02d}</code> " if n else ""
        why = html.escape(subscription_health(sub)[1][:100])
        name = html.escape(str(sub.get("name") or "未命名")[:30])
        lines.append(f"{mark}{name} · <i>{why}</i>")
    more = ""
    if len(failed) > max_show:
        more = f"\n<i>… 其余 {len(failed) - max_show} 条见 failed_subs.txt</i>"
    return f"❌ <b>疑似失效订阅 {len(failed)} 条</b>\n" + "\n".join(lines) + more
# ── 订阅健康判定（SB-28，与 Node bot subHealth 同一套规则）──
# 只提示：单次 404/410、401、403、DNS/拒绝连接偶发、刚过期、耗尽无节点、全占位
# 确认失效（可一键删）：404/410 连续 3 次、DNS 连续 2 次、拒绝连接连续 3 次、
#   403 连续 10 次且 7 天内没成功、耗尽且有节点、过期 ≥7 天
# 暂时失败（永远不删）：429 / 5xx / 超时 / 连接重置
HEALTH_HARD_STREAK = 3
HEALTH_403_STREAK = 10
HEALTH_403_DAYS = 7
HEALTH_EXPIRED_DAYS = 7
# 源站正文已明确判定订阅作废的证据标签（换 UA/客户端都无法恢复）
HARD_EVIDENCE = ('token_error', 'account_disabled')
def _ago_text(ts) -> str:
    t = int(ts or 0)
    if not t:
        return ""
    m = int((time.time() - t) // 60)
    if m < 1:
        return "刚刚"
    if m < 60:
        return f"{m} 分钟前"
    if m < 1440:
        return f"{m // 60} 小时前"
    return f"{m // 1440} 天前"
def subscription_health_full(sub) -> tuple[str, str, bool]:
    """返回 (分类, 原因, 是否确认失效可删)。分类：valid/temporary/suspect/drained/expired/unknown。"""
    import re
    err = str(sub.get('last_error') or '').strip()
    streak = int(sub.get('fail_streak') or 0)
    last_ok = int(sub.get('last_ok_at') or 0)
    since = f" · 上次成功 {_ago_text(last_ok)}" if last_ok else ""
    times = f" · 连续 {streak} 次失败" if streak > 1 else ""
    if err:
        # 2026-11-15：源站既然已经在正文里写明「令牌失效 / 账号被停用」，这条订阅
        # 换 UA、换客户端都救不回来（已用 6 种 UA 实测），不该再挂在「疑似失效」里
        # 让人干瞪眼。证据来自 convert.classify_error_body 写入的 error_evidence。
        _ev = error_evidence_of(sub)
        if _ev in HARD_EVIDENCE:
            _lbl = error_evidence_label(_ev).replace('源站明确返回：', '')
            return 'suspect', f"HTTP 403/404：{_lbl}" + times + since, True
        m = re.search(r'(?:HTTP\s*|status[=: ]+)(\d{3})', err, re.I)
        status = int(m.group(1)) if m else 0
        kind = str(sub.get('err_kind') or '') or fetch_err_kind(err)
        if status in (404, 410):
            hard = streak >= HEALTH_HARD_STREAK
            return 'suspect', f"HTTP {status}：{'连续失败，地址已失效' if hard else '地址可能失效，待确认'}{times}{since}", hard
        if status == 401:
            return 'suspect', 'HTTP 401：认证失败，需核对令牌' + since, False
        if status == 403:
            ok_recent = last_ok and time.time() - last_ok < HEALTH_403_DAYS * 86400
            hard = streak >= HEALTH_403_STREAK and not ok_recent
            why = (f"HTTP 403：源站拒绝访问，已连续 {streak} 次且 {HEALTH_403_DAYS} 天内未成功" if hard
                   else 'HTTP 403：源站拒绝访问（IP/UA/设备限制，可能临时）')
            return 'suspect', why + since, hard
        if status == 402:
            return 'drained', 'HTTP 402：额度不足/需要付费' + since, False
        if status == 451:
            return 'suspect', 'HTTP 451：因合规原因不可用' + since, False
        if status == 429:
            # 2026-12-24：源站 429 带 Retry-After 时给出确切解锁时刻（hints_json 存着）
            _rl_until = int(_hints_map(sub).get("rate_limit_until") or 0)
            if _rl_until > time.time():
                _rl_left = int(_rl_until - time.time())
                _rl_at = _bj_hms(_rl_until)
                return 'temporary', f'HTTP 429：源站限流，{_rl_at} 后自动恢复（还有 {(_rl_left + 59) // 60} 分钟）' + since, False
            return 'temporary', 'HTTP 429：被限流，稍后自动恢复' + since, False
        if status >= 500:
            # 2026-10-30：5xx 是 CDN/源站层故障，缓存里的节点往往还能用，说清楚别让人以为订阅废了
            _cached = len(nodes_of(sub))
            _cf = '（Cloudflare 回源失败）' if 520 <= status <= 530 else '：源站故障'
            _tail = (f' · 缓存 {_cached} 个节点仍可用' if _cached else ' · 尚无可用缓存')
            return 'temporary', f'HTTP {status}{_cf}' + times + since + _tail, False
        if kind == 'dns':
            hard = streak >= 2
            return 'suspect', '域名解析失败' + ('：多次失败，域名可能已停用' if hard else '，可能是临时 DNS 问题') + since, hard
        if kind == 'refused':
            hard = streak >= HEALTH_HARD_STREAK
            return 'suspect', '端口拒绝连接' + ('：连续失败，服务可能已下线' if hard else '，可能临时宕机') + since, hard
        if kind == 'tls':
            return 'suspect', 'TLS 证书异常（域名/证书不匹配或被劫持）' + since, False
        if kind in ('timeout', 'reset'):
            return 'temporary', ('连接超时' if kind == 'timeout' else '连接被重置') + times + since, False
        if any(x in err.lower() for x in ('empty', 'parse', '解析', '无节点', '未解析', '无内容', 'invalidurl')):
            return 'unknown', '内容或地址待检查' + since, False
        return 'temporary', '本次拉取失败：' + err[:100] + since, False
    nodes = nodes_of(sub)
    def notice(n):
        return str(n.get('server') or '') in ('127.0.0.1','0.0.0.0','localhost','::1') or bool(re.search('下载次数已用尽|重新领取|请续费|订阅已失效|流量已用尽|套餐已到期', str(n.get('name') or '')))
    if nodes and all(notice(n) for n in nodes):
        return 'suspect', '内容全为占位通知，不代表永久失效', False
    exp, total, used = eff_expire(sub), eff_total(sub), eff_used(sub) or 0
    if not eff_expire_unlimited(sub) and exp and exp < int(time.time()):
        days = int((time.time() - exp) // 86400)
        return 'expired', (f'已过期 {days} 天' if days >= 1 else '刚过期'), days >= HEALTH_EXPIRED_DAYS
    if not eff_unlimited(sub) and total and total > 0 and used >= total:
        return 'drained', ('流量已耗尽' if nodes else '流量已耗尽且无可用节点'), bool(nodes)
    if not nodes:
        return 'unknown', '未解析到节点，不计入正常', False
    return 'valid', '', False
def health_reason(sub: dict[str, Any], cat: str, why: str) -> tuple[str, str]:
    """源站正文证据优先：403/404/401 等状态码文案后拼上具体结论。
    证据来自 hints_json.error_evidence（convert 抓取失败时写入），未知标签不回显。
    """
    label = error_evidence_label(error_evidence_of(sub))
    if label:
        return cat, f"{why} · {label}"
    return cat, why
def subscription_health(sub):
    cat, why, _hard = subscription_health_full(sub)
    return health_reason(sub, cat, why)
def subscription_deletable(sub) -> bool:
    """一键删除只删确认失效：与 Node bot deletableGroups 同一规则。"""
    return subscription_health_full(sub)[2]


async def sub_nodes_alive(sub, limit: int = 12, timeout: float = 2.5, *,
                          budget: int = 48, seconds: float = 20.0) -> tuple[str, int]:
    """删除前复核：(alive/dead/unknown，确认可连数)。dead 只用于明确的空快照。

    speed_real 的负结果来自本机 SOCKS → 共享探测目标；即使每个节点都报错，
    也不能区分节点失效、目标故障或本机内核故障。补查只用来找活口。
    """
    try:
        nodes = json.loads(sub.get("nodes_json"))
    except (TypeError, ValueError):
        return "unknown", 0
    if not isinstance(nodes, list) or not all(isinstance(n, dict) for n in nodes):
        return "unknown", 0
    if not nodes:
        return "dead", 0
    if limit < 1 or budget < 1 or seconds <= 0:
        return "unknown", 0

    k = min(len(nodes), limit, budget)
    first = [i * (len(nodes) - 1) // max(1, k - 1) for i in range(k)]
    used = set(first)
    # 补查未抽中的节点，分批提前结束；不为大订阅生成无界任务。
    from itertools import islice
    remaining = (i for i in range(len(nodes)) if i not in used)
    deadline = asyncio.get_running_loop().time() + seconds
    indices = first
    tested = 0
    while indices:
        left = deadline - asyncio.get_running_loop().time()
        if left <= 0:
            break
        try:
            results = await asyncio.wait_for(SPR.latency_probe(
                [nodes[i] for i in indices], timeout=timeout, batch=8, samples=1,
            ), left)
            alive = sum(r.ok is True and isinstance(r.latency_ms, (int, float))
                        and not isinstance(r.latency_ms, bool) and 0 <= r.latency_ms < float('inf')
                        and not r.error for r in results)
            if alive:
                return "alive", alive
            # 空/缺项或服务故障：没有可靠测量，停止消耗补查预算。
            if len(results) != len(indices) or any(
                r.error not in {"连接超时", "连接被拒绝", "域名解析失败", "TLS 握手失败",
                                "服务端空响应", "无响应"} for r in results
            ):
                break
        except Exception:  # 探测异常、预算超时、结果结构损坏均保留
            break
        tested += len(indices)
        indices = list(islice(remaining, min(8, budget - tested)))
    return "unknown", 0
async def sub_alive_ids(subs, seconds: float = 18.0, budget: float = 200.0) -> set:
    """2026-12-25：拉取失败但「存量节点还有能连的」订阅 → 不用管（不进检查清单）。

    爸爸原话：「订阅里面有节点是活的就不用管」。
    用 sub_nodes_alive 抽样实测（与删除前复核同一把尺）；只挑确认 alive 的 id，
    探测不确定 / 超时一律不算（宁可多报一条，也别漏掉真失效）。
    实测：一条订阅的首轮抽样（12 个节点）约 10s，seconds 必须 ≥15 才够两轮；
    并发 3、整体预算 200s，周报在后台跑，多等一两分钟没关系。
    """
    ids: set = set()
    cand = [s for s in (subs or []) if s]
    if not cand:
        return ids
    sem = asyncio.Semaphore(3)
    deadline = time.monotonic() + budget

    async def _one(sub):
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        async with sem:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                state, _n = await asyncio.wait_for(
                    sub_nodes_alive(sub, seconds=min(seconds, left)),
                    timeout=min(seconds, left) + 10,
                )
            except Exception:  # noqa: BLE001
                return None
            return int(sub.get("id") or 0) if state == "alive" else None

    for sid in await asyncio.gather(*(_one(s) for s in cand), return_exceptions=True):
        if isinstance(sid, int) and sid:
            ids.add(sid)
    return ids
def subscription_health_stats(groups):
    labels = [('valid','正常'),('temporary','暂时失败'),('suspect','疑似失效'),('drained','耗尽'),('expired','过期'),('unknown','待检查')]
    return ' | '.join(f'{label}:{len(groups[key])}' for key, label in labels)
def subscription_review_text(subs, rows):
    pos = {s['id']:i for i,s in enumerate(subs,1)}
    lines = []
    for s in rows[:12]:
        cat, reason = subscription_health(s)
        lines.append(f"{pos.get(s['id'], '?')}. {html.escape(str(s.get('name') or '未命名')[:30])} · {html.escape(reason[:100])}")
    if len(rows)>12:
        lines.append('其余见 failed_subs.txt')
    return '\n'.join(lines)
async def run_update_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """执行批量更新，发送结果文件并统计疑似失效订阅。"""
    user_id = update.effective_user.id
    subs = await store.list_subs(user_id)
    groups = {k:[] for k in ('valid','temporary','suspect','drained','expired','unknown')}
    subs_after: list[dict[str, Any]] = []
    for sub in subs:
        url = str(sub.get('url') or '')
        updated = await refresh_sub(user_id, sub, rename=True) if url.startswith(('http://','https://')) else sub
        cat, reason = subscription_health(updated)
        groups[cat].append(updated)
        subs_after.append(updated)
    valid, drained, expired, failed = (groups[k] for k in ('valid','drained','expired','suspect'))
    stats = subscription_health_stats(groups)
    # 2026-12-25：拉取失败但存量节点还有能连的 → 不用管（不进待检查 / 疑似失效 / 可删除清单）
    _alive_ids = await sub_alive_ids(groups['temporary'] + groups['unknown'] + failed + drained + expired)
    def _keep_alive_check(s):
        return int(s.get("id") or 0) not in _alive_ids
    review = subscription_review_text(subs, [s for s in groups['temporary'] + groups['unknown'] if _keep_alive_check(s)])
    if review:
        stats += '\n\n⚠️ 暂时失败 / 待检查（不自动删除）\n' + review
    if _alive_ids:
        stats += f'\n\n<i>另有 {len(_alive_ids)} 条拉取失败，但存量节点仍可连接，已忽略（不用管）。</i>'
    # 生成结果文件
    def _fmt_rows(rows: list[dict[str, Any]]) -> str:
        out = []
        for s in rows:
            out.append(f"#{s['id']} {s['name']} {s['url']} [{subscription_health(s)[0]}] {subscription_health(s)[1]}")
        return "\n".join(out) or "(无)"
    files = [
        ("valid_subs.txt", f"正常订阅 ({len(valid)})\n{_fmt_rows(valid)}"),
        ("failed_subs.txt", f"异常订阅（疑似失效/暂时失败/待检查，共 {len(failed) + len(groups['temporary']) + len(groups['unknown'])} 条）\n{_fmt_rows(failed + groups['temporary'] + groups['unknown']) or '(无)'}"),
        ("update_report.txt", subscription_health_stats(groups) + "\n" + subscription_review_text(subs, failed + groups['temporary'] + groups['unknown'])),
    ]
    for name, content in files:
        doc = InputFile(content.encode("utf-8"), filename=name)
        await context.bot.send_document(chat_id=user_id, document=doc)
    # SB-28：只把确认失效的列为可删；疑似失效只提示，与 upd:delfailed 实际删除的范围一致
    # 2026-12-25：存量节点还能连的不算可删（不用管）—— 与 upd:delfailed 的删除前复核同口径
    deletable = [s for s in subs_after if subscription_deletable(s) and _keep_alive_check(s)]
    pending = [s for s in failed + drained + expired if not subscription_deletable(s) and _keep_alive_check(s)]
    if pending:
        stats += "\n\n❔ 疑似失效 / 刚过期（需人工确认，不进一键删除）\n" + subscription_review_text(subs, pending)
    # 2026-11-28：更新不是只把节点抄下来 —— 顺手对正常订阅抽样跑一次国内真实延迟测试，
    # 把「现在哪条订阅反应快」直接写进结论，用户不用再点一次测试。
    # 只测 groups['valid']，抽样在 latency_overview 内部限流；异常不影响上面的统计。
    try:
        plan = [
            (str(s.get("name") or "未命名"), await nodes_with_rules(user_id, s))
            for s in valid
        ]
        latency_note = await latency_overview(plan) if plan else ""
    except Exception as exc:  # noqa: BLE001
        log.warning("更新后延迟抽样失败（不影响更新结果）: %s", exc)
        latency_note = ""
    if latency_note:
        stats += "\n\n" + latency_note

    # 2026-11-15：与 Node bot 对齐 —— 更新完成后**固定**给「🗑 删除 / ↩️ 暂不删除」两个按钮，
    # 没有可删项时删除按钮写「删除 0 条」并说明原因，用户不必自己先判断有没有失效订阅。
    failed, drained = deletable, []
    n_del = len(failed) + len(drained)
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"🗑 删除 {n_del} 条" if n_del else "🗑 删除 0 条（无可删除）",
                                 callback_data="upd:delfailed"),
            InlineKeyboardButton("↩️ 暂不删除", callback_data="upd:keepfailed"),
        ],
        # 2026-11-28：固定 2/2/1（见 kbd.py）—— 原来中间那行只放 1 个按钮，
        # 上下都是 2 格，视觉上像错位；动作并成一行、主菜单独占末行。
        [
            InlineKeyboardButton("🩺 失效节点明细", callback_data="upd:deadnodes"),
            InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
        ],
        [
            InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
        ],
    ])
    # 2026-12-05 修：原来传 subs_after（全部刷新过的订阅），标题就成了「疑似失效订阅 N 条」= 订阅总数。
    # 只列确认可删的那几条，编号仍按列表页顺序。
    detail = failed_detail_lines(subs, deletable, order=subs) if n_del else ""
    if n_del:
        tail = (f"{detail}\n\n是否从订阅列表中删除这 {n_del} 条？" if detail
                else f"检测到 {n_del} 条失效/耗尽/过期订阅，是否从订阅列表中删除？")
    else:
        attn = len(groups['suspect']) + len(groups['temporary']) + len(groups['unknown'])
        tail = ("没有可确认删除的订阅；剩下的异常属临时失败或待人工确认，已保留，"
                "可在订阅详情里逐条看原因。" if attn else "没有确认失效或流量耗尽的订阅，无需清理。")
    await context.bot.send_message(
        chat_id=user_id,
        text=f"{stats}\n\n{tail}",
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )
async def cmd_recycle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    rows = await store.list_deleted(update.effective_user.id, days=30)
    nav = [[
        InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
        InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
    ]]
    if not rows:
        await update.effective_message.reply_text(
            "♻️ 订阅回收站为空，最近30天内没有可恢复的订阅。",
            reply_markup=InlineKeyboardMarkup(nav),
        )
        return
    lines = [f"♻️ <b>订阅回收站</b>（{len(rows)}）\n"]
    keyboard = []
    for i, row in enumerate(rows[:12], start=1):
        lines.append(f"#{i} {html.escape(row['name'])}")
        keyboard.append([
            InlineKeyboardButton(
                f"恢复 #{i} {row['name']}"[:64],
                callback_data=f"recycle:restore:{int(row['id'])}",
            )
        ])
    keyboard.append([InlineKeyboardButton("🏠 主菜单", callback_data="list:home")])
    await update.effective_message.reply_html(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """聚合订阅入口：先选平台，再按客户端生成一条稳定短链。"""
    if await deny(update):
        return
    user_id = update.effective_user.id
    nodes = await mapped_nodes_for_user(user_id)
    if not nodes:
        await update.effective_message.reply_text(
            "📦 暂无可导出的节点。\n\n先添加订阅并刷新，或粘贴节点链接进「🧩 单节点合集」。",
            reply_markup=MAIN_KB,
        )
        return
    text, kb = aggregate_picker()
    await update.effective_message.reply_html(
        f"{text}\n<i>共 {len(nodes)} 个节点。</i>",
        reply_markup=kb,
        disable_web_page_preview=True,
    )
async def cmd_short(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    await update.effective_message.reply_text(
        "🔗 短链用法：\n发送：短链 https://example.com/xxx\n或先发链接后点「短链」按钮。",
        reply_markup=MAIN_KB,
    )
PATH_ADD_PROMPT = "请输入 路径关键词 空格 配置名称\n例如：liangxinyun 良心云"
def parse_path_rule(raw: str) -> tuple[str, str] | None:
    """Parse target syntax ``keyword name`` while retaining ``keyword=name`` compatibility."""
    raw = " ".join(raw.split()).strip()
    if not raw:
        return None
    if "=" in raw and not raw.lower().startswith(("http://", "https://")):
        keyword, remark = raw.split("=", 1)
    else:
        parts = raw.split(None, 1)
        if len(parts) != 2:
            return None
        keyword, remark = parts
    keyword = keyword.strip()
    remark = remark.strip()
    if not keyword or not remark or len(keyword) > 128 or len(remark) > 128:
        return None
    return keyword, remark
def path_keyboard(maps: list[dict[str, Any]] | None = None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for row in maps or []:
        label = f"🗑 {row['node_name']} → {row['remark']}"[:64]
        rows.append([InlineKeyboardButton(label, callback_data=f"path:delete:{int(row['id'])}")])
    rows.append([InlineKeyboardButton("➕ 添加对应", callback_data="path:add")])
    rows.append([InlineKeyboardButton("🏠 主菜单", callback_data="list:home")])
    return InlineKeyboardMarkup(rows)
async def render_path_page(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    maps = await store.list_path_maps(user_id)
    if not maps:
        return (
            "🧭 <b>路径对应为空</b>\n\n点击下方按钮即可新增一条路径对应规则。",
            path_keyboard(),
        )
    lines = [f"🧭 <b>路径对应</b>（{len(maps)}）\n"]
    for row in maps:
        lines.append(f"• <code>{html.escape(row['node_name'])}</code> → {html.escape(row['remark'])}")
    return "\n".join(lines), path_keyboard(maps)
async def cmd_path(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    args = context.args or []
    user_id = update.effective_user.id
    if args and args[0].lower() == "clear":
        n = await store.clear_path_maps(user_id)
        text, kb = await render_path_page(user_id)
        await update.effective_message.reply_html(f"✅ 已清空 {n} 条路径对应。\n\n{text}", reply_markup=kb)
        return
    if args:
        rule = parse_path_rule(" ".join(args))
        if rule is None:
            await update.effective_message.reply_text(PATH_ADD_PROMPT)
            return
        await store.upsert_path_map(user_id, *rule)
    text, kb = await render_path_page(user_id)
    await update.effective_message.reply_html(text, reply_markup=kb)
async def cmd_renumber(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    n = await store.renumber(update.effective_user.id)
    await update.effective_message.reply_text(f"已重置编号，当前 {n} 条订阅。", reply_markup=MAIN_KB)
async def cmd_delete_match(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    q = " ".join(context.args or []).strip().lower()
    if not q:
        await update.effective_message.reply_text("用法：/d 关键词或订阅链接", reply_markup=MAIN_KB)
        return
    subs = await store.list_subs(update.effective_user.id)
    hits = [s for s in subs if q in f"{s['name']} {s['url']}".lower()]
    if not hits:
        await update.effective_message.reply_text("没有匹配订阅。", reply_markup=MAIN_KB)
        return
    purged = 0
    for sub in hits:
        result = await store.delete_sub(update.effective_user.id, int(sub["id"]))
        if result:
            purged += result.get("purged_links") or 0
    msg = f"✅ 已删除 {len(hits)} 个匹配订阅。"
    if purged:
        msg += f"\n🧹 同时清理 {purged} 条指向它们的失效短链。"
    await update.effective_message.reply_text(msg, reply_markup=MAIN_KB)
async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/cancel：显式退出任意等待输入状态。

    2026-12-01：原来只有 handle_text 里一句 `text.lower() in ("取消","/cancel",...)`，
    而那条 MessageHandler 是 `filters.TEXT & ~filters.COMMAND` —— 带斜杠的 /cancel
    永远进不去，用户按提示发 /cancel 会被静默忽略，接着发的下一句被当成上一个
    状态机的输入（qa_flows: cancel_slash 复现：重命名被写成 stale-input）。
    这里补上命令入口，让斜杠形式和「取消」两个字走同一条清理路径。
    """
    if await deny(update):
        return
    ud = context.user_data
    pending = take_await(ud) if ud is not None else None
    if ud is not None:
        clear_await(ud)
        # 多步向导残留的临时键一并清掉，避免下次进入向导时继承上次的半截数据。
        for key in ("rule_sub_id", "editurl_sub_id", "editurl_page", "token_sub_id",
                    "delnode_sub_id", "pshare_sub_id", "short_sub_id", "rename_sub_id",
                    "sort_mode_pending"):
            ud.pop(key, None)
    if pending:
        await update.effective_message.reply_text("已取消当前操作。", reply_markup=MAIN_KB)
    else:
        await update.effective_message.reply_text("当前没有待取消的操作。", reply_markup=MAIN_KB)


async def cmd_inline_sort(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    args = " ".join(context.args or []).strip()
    if args:
        valid_modes = {"默认", "流量", "到期", "名称"}
        if args not in valid_modes:
            await update.effective_message.reply_text(
                f"❌ 不支持的排序方式：{args}\n可选：{' / '.join(sorted(valid_modes))}", reply_markup=MAIN_KB
            )
            return
        if context.user_data is not None:
            context.user_data["sort_mode"] = args
        # 2026-11-27：原来只写 user_data，而 render_list 读的是 DB —— /i 改了排序，
        # 列表永远没反应。现在与 /sort 一样落到 DB（单一事实源）。
        with suppress(Exception):
            await store.set_feature_setting(update.effective_user.id, "sort_mode", args)
        await update.effective_message.reply_text(f"✅ 内联排序已切换为：{args}", reply_markup=MAIN_KB)
        return
    if context.user_data is not None:
        set_await(context.user_data, "inline_sort")
    current = (context.user_data or {}).get("sort_mode", "默认")
    await update.effective_message.reply_text(
        f"当前排序：{current}\n请发送新的排序方式（默认 / 流量 / 到期 / 名称）。",
        reply_markup=MAIN_KB,
    )
async def cmd_api_test(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    if context.user_data is not None:
        set_await(context.user_data, "api_test")
    await update.effective_message.reply_text(
        "🧪 AI API 批量测试\n请发送要测试的 API 地址和 Key，每行一组：\n地址|Key\n\n也支持直接粘贴 .env、JSON 或 curl 命令，会自动识别。",
        reply_markup=MAIN_KB,
    )
async def cmd_rule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    args = context.args or []
    user_id = update.effective_user.id
    if len(args) == 1 and args[0].isdigit():
        target = await sub_by_display_index(user_id, int(args[0]))
        if not target:
            await update.effective_message.reply_text(
                "订阅编号不存在。", reply_markup=MAIN_KB
            )
            return
        text_out, keyboard = await render_rules(user_id, int(target["id"]))
        await update.effective_message.reply_html(
            text_out, reply_markup=keyboard, disable_web_page_preview=True
        )
        return
    if context.user_data is not None:
        set_await(context.user_data, "rule_sub")
    await update.effective_message.reply_html(
        _rule_help()
        + "\n\n请先发送要配置的订阅编号，例如：<code>1</code>",
        reply_markup=MAIN_KB,
    )
# ── 查入口/出口（2026-10-27 移植 Node exitprobe：mihomo 每节点 socks listener + curl 查出口）──
# 最近一次探测结果缓存（内存）：sub_id → {at, sub_name, data}，15 分钟有效
_EXIT_CACHE: dict[int, dict[str, Any]] = {}
_EXIT_CACHE_TTL = 15 * 60
def _exit_cache_remember(sub_id: int, sub_name: str, data: dict[str, Any]) -> None:
    _EXIT_CACHE[sub_id] = {"at": time.time(), "sub_name": sub_name, "data": data}
    if len(_EXIT_CACHE) > 8:
        oldest = min(_EXIT_CACHE, key=lambda k: _EXIT_CACHE[k]["at"])
        _EXIT_CACHE.pop(oldest, None)
def _edit_target_message_id(edit_fn) -> int | None:
    """edit_fn 是 Message.edit_text 或 CallbackQuery.edit_message_text 绑定方法，取出被编辑消息的 id。"""
    owner = getattr(edit_fn, "__self__", None)
    if owner is None:
        return None
    msg = getattr(owner, "message", None) or owner
    mid = getattr(msg, "message_id", None)
    return int(mid) if mid else None
async def _exit_run_and_send(edit_fn, sub_id: int, sub_name: str,
                             nodes: list[dict[str, Any]], back_callback: str,
                             cached: dict[str, Any] | None = None,
                             bot=None, chat_id: int | None = None) -> None:
    """跑探测并发送可滑动表格。edit_fn(text, **kw) 负责首条消息的编辑/发送。"""
    data = cached["data"] if cached else None
    if data is None:
        if not nodes:
            await edit_fn("⚠️ 拿不到节点，请先刷新订阅或跑一次延迟测试再试。", parse_mode=ParseMode.HTML)
            return
        async def on_progress(text: str) -> None:
            with suppress(Exception):
                await edit_fn(text, parse_mode=ParseMode.HTML)
        try:
            data = await EP.run_exit_probe(sub_name, nodes, on_progress)
        except Exception as exc:
            await edit_fn(f"探测失败：{html.escape(str(exc)[:150])}", parse_mode=ParseMode.HTML)
            return
        if data.get("err"):
            await edit_fn(str(data["err"]), parse_mode=ParseMode.HTML)
            return
        _exit_cache_remember(sub_id, sub_name, data)
    opts = {"cachedAt": cached["at"]} if cached else {}
    cached_at = opts.get("cachedAt")
    # 首选：Rich Message 原生表格，直接显示在对话框里，表格本身可左右滑动
    if bot is not None and chat_id:
        rich_kb = {"inline_keyboard": [
            [{"text": "🔄 重新探测", "callback_data": f"sub:exit:{sub_id}:force"}],
            [{"text": "📄 文本版", "callback_data": f"sub:exittext:{sub_id}"}],
            [{"text": "⬅️ 返回", "callback_data": back_callback}],
        ]}
        try:
            rich_html = PR.build_rich_html(sub_name, data, cached_at)
        except Exception as exc:
            log.warning("rich table build failed: %s", exc)
            rich_html = ""
        if rich_html and await PR.send_rich(bot, chat_id, _edit_target_message_id(edit_fn),
                                            rich_html, rich_kb):
            return
        log.warning("rich table send failed sub=%s, fallback to web page", sub_id)
    # 首选网页版：HTML 表格才有真正的横向滚动（Telegram 里 <pre> 只会折行、图片会被缩放）
    # 2026-11-27 P0-2：原来是 py{sub_id}，可枚举；换成 72bit 随机串。
    code = "p" + secrets.token_urlsafe(9)
    if PP.remember_page(code, sub_name, data, cached_at) and bot is not None and chat_id:
        base = str(PUBLIC_BASE_URL or "").rstrip("/")
        if base:
            url = f"{base}/p/{code}"
            rows = data.get("rows") or []
            stat = data.get("stat") or {}
            ok_n = sum(1 for r in rows if r.get("xIp"))
            lines = [
                f"🔍 <b>入口 / 出口探测</b> · {html.escape(sub_name)}",
                f"<i>{len(rows)} 个节点 · 成功 {ok_n}</i>",
                f"🔗 直连 <b>{stat.get('direct', 0)}</b> · ☁️ CDN <b>{stat.get('cdn', 0)}</b>"
                f" · 🔀 中转 <b>{stat.get('relay', 0)}</b> · ❌ 失败 <b>{stat.get('fail', 0)}</b>"
                + (f" · 🏠 家宽 <b>{stat['residential']}</b>" if stat.get("residential") else "")
                + (f" · ⚠️ 落地不符 <b>{stat['mismatch']}</b>" if stat.get("mismatch") else ""),
                "",
                f'📱 <a href="{html.escape(url)}">点开看可滑动的表格</a>',
                "<i>表格较宽，卡片里看不全 —— 点上面链接在浏览器打开，可左右滑动、长按复制</i>",
            ]
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 重新探测", callback_data=f"sub:exit:{sub_id}:force")],
                [InlineKeyboardButton("⬅️ 返回", callback_data=back_callback)],
            ])
            try:
                with suppress(Exception):
                    await edit_fn("🔍 探测完成，点上面的链接看表格。",
                                  parse_mode=ParseMode.HTML)
                await bot.send_message(chat_id=chat_id, text="\n".join(lines),
                                       parse_mode=ParseMode.HTML,
                                       reply_markup=kb, disable_web_page_preview=False)
                return
            except Exception:
                pass
    # 次选：图片表格
    # 2026-11-27：5 页 PNG、每页最长 20s，同步跑会把整个 bot 卡住。
    files, head_lines = await asyncio.to_thread(PI.render_probe_images, sub_name, data, cached_at)
    if files and bot is not None and chat_id:
        sent_all = True
        for idx, path in enumerate(files):
            last = idx == len(files) - 1
            kb = None
            if last:
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔄 重新探测", callback_data=f"sub:exit:{sub_id}:force")],
                    [InlineKeyboardButton("⬅️ 返回", callback_data=back_callback)],
                ])
            caption = "\n".join(head_lines) if idx == 0 else f"第 {idx + 1} 页"
            try:
                with open(path, "rb") as fh:
                    await bot.send_photo(chat_id=chat_id, photo=fh, caption=caption,
                                         parse_mode=ParseMode.HTML, reply_markup=kb)
            except Exception:
                sent_all = False
            finally:
                with suppress(Exception):
                    Path(path).unlink(missing_ok=True)
            if not sent_all:
                break
        if sent_all:
            with suppress(Exception):
                await edit_fn("🔍 探测完成，表格见上图。", parse_mode=ParseMode.HTML)
            return
    msgs = EP.exit_table_messages(sub_name, data, opts)
    for i, msg in enumerate(msgs):
        kb = None
        if msg.get("last"):
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 重新探测", callback_data=f"sub:exit:{sub_id}:force")],
                [InlineKeyboardButton("⬅️ 返回", callback_data=back_callback)],
            ])
        if i == 0:
            with suppress(Exception):
                await edit_fn(msg["text"], parse_mode=ParseMode.HTML,
                              disable_web_page_preview=True, reply_markup=kb)
        else:
            with suppress(Exception):
                if cached and hasattr(edit_fn, "message") and edit_fn.message:
                    await edit_fn.message.reply_html(msg["text"], disable_web_page_preview=True)
                else:
                    await edit_fn("\n" + msg["text"], parse_mode=ParseMode.HTML,
                                  disable_web_page_preview=True)
async def cmd_exit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/exit [编号]：对指定订阅（默认第 1 条）查入口/出口。"""
    if await deny(update):
        return
    user_id = update.effective_user.id
    subs = await store.list_subs(user_id)
    if not subs:
        await update.effective_message.reply_text("暂无订阅可探测。", reply_markup=MAIN_KB)
        return
    args = context.args or []
    index = 1
    if args and args[0].isdigit():
        index = int(args[0])
    if index < 1 or index > len(subs):
        await update.effective_message.reply_text("订阅编号不存在。", reply_markup=MAIN_KB)
        return
    target = subs[index - 1]
    sub_name = str(target["name"])
    nodes = await nodes_for_probe(user_id, target)
    status = await update.effective_message.reply_text(
        f"🔍 <b>探测入口/出口</b> · {html.escape(sub_name)}\n<i>准备中…</i>",
        parse_mode=ParseMode.HTML,
    )
    await _exit_run_and_send(status.edit_text, int(target.get("id") or 0), sub_name,
                             nodes, back_callback="list:home",
                             bot=context.bot, chat_id=update.effective_chat.id)
async def _cb_exit_probe(update: Update, context: ContextTypes.DEFAULT_TYPE,
                         sub_id: int, force: bool) -> None:
    """按钮入口：sub:exit:{sub_id}[:force]。sub_id=0 为合集。"""
    q = update.callback_query
    user_id = update.effective_user.id
    if sub_id == 0:
        sub_name = str(COLLECT_NAME)
        nodes = await collect_nodes(user_id)
        back = "collect:home"
    else:
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await __answer_cb(q, "订阅不存在", show_alert=True)
            return
        sub_name = str(sub["name"])
        nodes = await nodes_for_probe(user_id, sub)
        back = f"sub:open:{sub_id}:0"
    if not force:
        hit = _EXIT_CACHE.get(sub_id)
        if hit and time.time() - hit["at"] < _EXIT_CACHE_TTL:
            await __answer_cb(q, f"使用 {time.strftime('%H:%M', time.localtime(hit['at']))} 的探测结果")
            await _exit_run_and_send(q.edit_message_text, sub_id, hit["sub_name"],
                                     [], back, cached=hit,
                                     bot=context.bot, chat_id=user_id)
            return
    await __answer_cb(q, "探测中…")
    await _exit_run_and_send(q.edit_message_text, sub_id, sub_name, nodes, back,
                             bot=context.bot, chat_id=user_id)
# ────────── 失效节点清单（节点级体检，2026-11-25）──────────
# 与「死订阅检查」互补：那个看订阅级（上游能不能拉），这个看节点级（每个节点通不通）。
# 输出按订阅分组，只列测不通的节点，支持分页与 TXT 导出。
DEADNODES_TTL = 30 * 60
DEADNODES_PER_PAGE = 25


def _deadnodes_key(user_id: int) -> str:
    return f"deadnodes:{user_id}"


def _deadnodes_err(err: str) -> str:
    """错误信息归一成中文短语，避免把英文堆栈塞给用户。"""
    e = (err or "").lower()
    if not e:
        return "无响应"
    if "timeout" in e or "timed out" in e:
        return "连接超时"
    if "refused" in e:
        return "连接被拒绝"
    if "reset" in e:
        return "连接被重置"
    if "tls" in e or "certificate" in e or "handshake" in e:
        return "TLS 握手失败"
    if "dns" in e or "resolve" in e or "no address" in e:
        return "域名解析失败"
    if "eof" in e:
        return "服务端主动断开"
    if "unreachable" in e:
        return "网络不可达"
    return (err or "无响应")[:16]


_DEADNODES_BANNER_RX = re.compile(
    r"订阅已失效|请重新获取|加入频道|加入群聊|请续费|已到期|已过期|剩余流量|"
    r"重置\s*[:：]|到期\s*[:：]|官网\s*[:：]|^通知|公告|试用|维护中|停机|客服|距离下次重置",
    re.I,
)
_DEADNODES_BANNER_SERVERS = {
    "127.0.0.1", "0.0.0.0", "localhost", "::1",
    "baidu.com", "360.com", "4399.com", "example.com", "notice.invalid", "invalid",
}


def _deadnodes_is_banner(name: str, server: str) -> bool:
    """机场常在订阅里塞公告节点（到期/流量/加入频道），它们天然测不通，不该算失效节点。"""
    s = (server or "").strip().lower()
    if s in _DEADNODES_BANNER_SERVERS:
        return True
    return bool(_DEADNODES_BANNER_RX.search(name or ""))


async def _deadnodes_scan(user_id: int, subs: list[dict[str, Any]], status=None) -> dict[str, Any]:
    """逐订阅测延迟，收集失效节点。优先复用 15 分钟内的探测缓存。"""
    groups: list[dict[str, Any]] = []
    total_ok = total_bad = 0
    skipped = 0
    scanned_subs = 0
    last_edit = 0.0
    for idx, sub in enumerate(subs, start=1):
        name = str(sub.get("name") or "")
        try:
            cached = _LAST_PROBE.get(_probe_cache_key(sub))
            if cached and time.time() - int(cached.get("ts") or 0) <= PROBE_CACHE_TTL:
                dead = list(cached.get("dead") or [])
                total = int(cached.get("total") or 0)
            else:
                nodes = await nodes_for_probe(user_id, sub)
                if not nodes:
                    continue
                before = len(nodes)
                nodes = [n for n in nodes
                         if not _deadnodes_is_banner(str(n.get("name") or ""), str(n.get("server") or ""))]
                skipped += before - len(nodes)
                if not nodes:
                    continue
                results = await run_latency_test(nodes)
                _remember_probe(sub, results)
                dead = [r for r in results if not r.ok]
                total = len(results)
        except Exception:
            continue
        if total:
            scanned_subs += 1
            total_ok += total - len(dead)
            total_bad += len(dead)
            if dead:
                groups.append({
                    "sub": name,
                    "sid": int(sub.get("id") or 0),
                    "total": total,
                    "dead": [
                        {
                            "name": str(r.node_name or ""),
                            "type": str(r.node_type or ""),
                            "server": str(r.server or ""),
                            "port": int(r.port or 0),
                            "err": _deadnodes_err(str(r.error or "")),
                        }
                        for r in dead
                    ],
                })
        if status is not None and idx % 3 == 0 and time.time() - last_edit > 4:
            last_edit = time.time()
            try:
                await status.edit_text(
                    f"🩺 节点体检中… {idx}/{len(subs)}\n"
                    f"已扫 {total_ok + total_bad} 个节点 · 失效 {total_bad} 个"
                )
            except Exception:
                pass
    return {
        "ts": time.time(),
        "groups": groups,
        "ok": total_ok,
        "bad": total_bad,
        "subs": scanned_subs,
        "total_subs": len(subs),
        "skipped": skipped,
    }


def _deadnodes_render(rec: dict[str, Any], page: int = 0) -> tuple[str, int, int]:
    """渲染一页。返回 (文本, 当前页, 总页数)。"""
    groups = sorted(rec.get("groups") or [],
                    key=lambda _g: -len(_g.get("dead") or []))
    ok, bad = int(rec.get("ok") or 0), int(rec.get("bad") or 0)
    total = ok + bad
    if not groups:
        skipped = int(rec.get("skipped") or 0)
        if not total and skipped:
            return (f"🩺 <b>失效节点清单</b>\n\n"
                    f"扫 {rec.get('subs', 0)} 条订阅，里面 {skipped} 个节点全是占位/公告"
                    "（到期、流量、加入频道这类），没有真实节点可测。", 0, 1)
        return (f"🩺 <b>失效节点清单</b>\n\n"
                f"已扫 {rec.get('subs', 0)} 条订阅 · {total} 个节点，<b>全部可用</b>。", 0, 1)
    # 摊平成行，再按页切
    rows: list[str] = []
    for grp in groups:
        dead = grp.get("dead") or []
        rows.append(f"\n<b>▎{html.escape(str(grp.get('sub'))[:24])}</b> "
                    f"<i>{len(dead)}/{grp.get('total')} 失效</i>")
        for item in dead:
            addr = f"{item.get('server')}:{item.get('port')}"
            rows.append(
                f"  🔴 {html.escape(str(item.get('name'))[:26])} "
                f"<i>({html.escape(str(item.get('type'))[:8])})</i> "
                f"— {html.escape(str(item.get('err')))} "
                f"<code>{html.escape(addr[:40])}</code>"
            )
    per = DEADNODES_PER_PAGE
    pages = max(1, (len(rows) + per - 1) // per)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * per:(page + 1) * per]
    skipped = int(rec.get("skipped") or 0)
    skip_txt = f"<i>另有 {skipped} 个占位/公告节点已跳过。</i>\n" if skipped else ""
    top_txt = ""
    if bad and len(groups) > 1 and page == 0:
        top = [g for g in groups if (g.get("dead") or [])][:5]
        if top:
            parts = [f"{html.escape(str(g.get('sub'))[:14])} {len(g.get('dead') or [])}/{g.get('total')}"
                     for g in top]
            top_txt = "<i>失效最多：" + " · ".join(parts) + "</i>\n"
    head = (f"🩺 <b>失效节点清单</b>\n"
            f"扫 {rec.get('subs', 0)} 条订阅 · {total} 个节点 · "
            f"<b>失效 {bad} 个</b>（{bad * 100 // total if total else 0}%）\n"
            + top_txt +
            "<i>按订阅分组，只列测不通的节点。</i>\n" + skip_txt).rstrip("\n")
    foot = f"\n<i>第 {page + 1}/{pages} 页 · 共 {bad} 个失效节点</i>"
    return "\n".join([head] + chunk + [foot]), page, pages


def _deadnodes_kb(page: int, pages: int, has_data: bool = True) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_data and pages > 1:
        # 2026-11-28：翻页行固定两格（与 list_keyboard 一致）。原来中间塞「n/N」
        # 变成 3 个按钮，夹在 2 列动作区里视觉错位；页码在正文末尾已有。
        rows.append([
            InlineKeyboardButton("◀️ 上一页", callback_data=f"deadnodes:page:{max(0, page - 1)}"),
            InlineKeyboardButton("下一页 ▶️", callback_data=f"deadnodes:page:{min(pages - 1, page + 1)}"),
        ])
    if has_data:
        rows.append([
            InlineKeyboardButton("📄 导出 TXT", callback_data="deadnodes:export"),
            InlineKeyboardButton("🔄 重新体检", callback_data="deadnodes:rescan"),
        ])
    rows.append([
        InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
        InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
    ])
    return InlineKeyboardMarkup(rows)


def _deadnodes_export_text(rec: dict[str, Any]) -> str:
    lines = [
        "失效节点清单",
        f"扫描时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"订阅：{rec.get('subs', 0)} 条 · 节点：{int(rec.get('ok') or 0) + int(rec.get('bad') or 0)} 个 "
        f"· 可用 {rec.get('ok', 0)} · 失效 {rec.get('bad', 0)}",
        "",
    ]
    for grp in rec.get("groups") or []:
        lines.append(f"== {grp.get('sub')} （{len(grp.get('dead') or [])}/{grp.get('total')} 失效）")
        for item in grp.get("dead") or []:
            lines.append(
                f"  {item.get('name')} | {item.get('type')} | {item.get('server')}:{item.get('port')} "
                f"| {item.get('err')}"
            )
        lines.append("")
    return "\n".join(lines) or "(无失效节点)"


async def cmd_deadnodes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """🩺 失效节点清单：逐节点体检，列出测不通的。用法 /deadnodes [编号]"""
    if await deny(update):
        return
    user_id = update.effective_user.id
    message = update.effective_message
    args = context.args or []
    subs = await store.list_subs(user_id, with_nodes=True)
    if not subs:
        await message.reply_text("暂无订阅可体检。", reply_markup=MAIN_KB)
        return
    if args and args[0].isdigit():
        index = int(args[0])
        if index < 1 or index > len(subs):
            await message.reply_text("订阅编号不存在。", reply_markup=MAIN_KB)
            return
        targets = [subs[index - 1]]
    elif args and args[0].lower() in ("all", "全", "全部"):
        targets = subs
    else:
        # 无参：先给选择器，用户点数字或直接 /deadnodes all
        lines = ["🩺 <b>失效节点清单</b>",
                 "逐个节点测延迟，把测不通的单独列出来。", "",
                 "请选择要体检的订阅编号：", ""]
        for idx, sub in enumerate(subs[:30], start=1):
            lines.append(f"{idx}. {html.escape(str(sub['name']))}")
        lines.extend(["", f"全部体检：<code>/deadnodes all</code>（{len(subs)} 条，耗时可能几分钟）",
                      "单条体检：<code>/deadnodes 3</code>"])
        await message.reply_html("\n".join(lines), reply_markup=MAIN_KB,
                                 disable_web_page_preview=True)
        return
    status = await message.reply_text(
        f"🩺 开始体检 {len(targets)} 条订阅的节点…\n"
        "<i>真实出网检测，每个节点都要跑一次，请稍候。</i>"
    )
    try:
        rec = await _deadnodes_scan(user_id, targets, status=status)
    except Exception as exc:  # noqa: BLE001
        await status.edit_text(f"体检失败：{html.escape(str(exc))}")
        return
    await store.set_feature_setting(user_id, _deadnodes_key(user_id),
                                    json.dumps(rec, ensure_ascii=False))
    text, page, pages = _deadnodes_render(rec, 0)
    try:
        await status.edit_text(text, parse_mode=ParseMode.HTML,
                               reply_markup=_deadnodes_kb(page, pages),
                               disable_web_page_preview=True)
    except Exception:  # noqa: BLE001
        await status.edit_text(text[:4000], reply_markup=_deadnodes_kb(page, pages))

async def deadnodes_run(user_id: int, reply_msg: Any, subs: list[dict[str, Any]]) -> None:
    """体检并渲染第一页。命令与回调共用；reply_msg 需有 reply_text 方法。"""
    if not subs:
        await reply_msg.reply_text("暂无订阅可体检。", reply_markup=MAIN_KB)
        return
    if len(subs) >= 15:
        _hint = (f"🩺 开始体检 {len(subs)} 条订阅的节点…\n"
                 "<i>全库节点较多，预计 15-25 分钟；跑完会把清单直接发给你，"
                 "期间可以先去忙别的。</i>")
    else:
        _hint = (f"🩺 开始体检 {len(subs)} 条订阅的节点…\n"
                 "<i>真实出网检测，请稍候。</i>")
    status = await reply_msg.reply_text(_hint)
    try:
        rec = await _deadnodes_scan(user_id, subs, status=status)
    except Exception as exc:  # noqa: BLE001
        await status.edit_text(f"体检失败：{html.escape(str(exc))}")
        return
    await store.set_feature_setting(user_id, _deadnodes_key(user_id),
                                    json.dumps(rec, ensure_ascii=False))
    text, page, pages = _deadnodes_render(rec, 0)
    try:
        await status.edit_text(text, parse_mode=ParseMode.HTML,
                               reply_markup=_deadnodes_kb(page, pages),
                               disable_web_page_preview=True)
    except Exception:  # noqa: BLE001
        await status.edit_text(text[:4000], reply_markup=_deadnodes_kb(page, pages))



async def cmd_ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    args = context.args or []
    user_id = update.effective_user.id
    subs = await store.list_subs(user_id)
    if not subs:
        await update.effective_message.reply_text("暂无订阅可测试。", reply_markup=MAIN_KB)
        return
    if args and args[0].isdigit():
        index = int(args[0])
        if index < 1 or index > len(subs):
            await update.effective_message.reply_text("订阅编号不存在。", reply_markup=MAIN_KB)
            return
        target = subs[index - 1]
        nodes = await nodes_for_probe(user_id, target)
        if not nodes:
            await update.effective_message.reply_text(
                "该订阅没有可测试节点，请先刷新订阅。", reply_markup=MAIN_KB
            )
            return
        status = await update.effective_message.reply_text(
            f"📶 正在测试「{html.escape(str(target['name']))}」的节点…"
        )
        try:
            results = await run_latency_test(nodes)
            await status.edit_text(
                format_probe_report(results, mode=probe_mode()),
                parse_mode=ParseMode.HTML,
                reply_markup=MAIN_KB,
                disable_web_page_preview=True,
            )
        except Exception as exc:
            await status.edit_text(f"测试失败：{html.escape(str(exc))}")
        return
    lines = ["📶 <b>延迟测试</b>", "请选择要测试的订阅编号：", ""]
    for index, sub in enumerate(subs[:30], start=1):
        lines.append(f"{index}. {html.escape(str(sub['name']))}")
    lines.append("")
    lines.append("发送数字即可测试，例如：<code>1</code>")
    await update.effective_message.reply_html(
        "\n".join(lines), reply_markup=MAIN_KB, disable_web_page_preview=True
    )
async def cmd_auto(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    user_id = update.effective_user.id
    args = context.args or []
    if args:
        if len(args) not in (2, 3) or not args[0].isdigit():
            await update.effective_message.reply_html(
                "用法：<code>/auto 1 on 60</code> 或 <code>/auto 1 off</code>",
                reply_markup=MAIN_KB,
            )
            return
        target = await sub_by_display_index(user_id, int(args[0]))
        if not target:
            await update.effective_message.reply_text(
                "订阅编号不存在。", reply_markup=MAIN_KB
            )
            return
        mode = args[1].casefold()
        if mode not in {"on", "off", "enable", "disable"}:
            await update.effective_message.reply_html(
                "状态只能是 <code>on</code> 或 <code>off</code>。",
                reply_markup=MAIN_KB,
            )
            return
        current = await store.get_subscription_refresh(user_id, int(target["id"]))
        interval = int(current.get("interval_minutes") or 60) if current else 60
        if len(args) == 3:
            parsed_interval = parse_auto_interval(args[2])
            if parsed_interval is None:
                await update.effective_message.reply_text(
                    "间隔格式无效。可用：60、1440、30m、24h、1d。",
                    reply_markup=MAIN_KB,
                )
                return
            interval = parsed_interval
        if interval < 15 or interval > 10080:
            await update.effective_message.reply_text(
                "间隔必须是 15 到 10080 分钟（即 15 分钟到 7 天）。",
                reply_markup=MAIN_KB,
            )
            return
        enabled = mode in {"on", "enable"}
        await store.set_subscription_refresh(
            user_id,
            int(target["id"]),
            enabled,
            interval,
            True,
        )
        await update.effective_message.reply_html(
            f"✅ <b>{html.escape(str(target['name']))}</b>\n"
            f"自动刷新：{'已开启' if enabled else '已关闭'}\n"
            f"检查间隔：{interval} 分钟",
            reply_markup=MAIN_KB,
            disable_web_page_preview=True,
        )
        return
    text, kb = await auto_panel_view(user_id)
    await update.effective_message.reply_html(
        text,
        reply_markup=kb,
        disable_web_page_preview=True,
    )
async def cmd_token(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    args = context.args or []
    user_id = update.effective_user.id
    if not args or not args[0].isdigit():
        subs = await store.list_subs(user_id, with_nodes=False)
        if not subs:
            await update.effective_message.reply_text(
                "暂无订阅可重置。", reply_markup=MAIN_KB
            )
            return
        if context.user_data is not None:
            set_await(context.user_data, "token_sub")
        lines = ["🔑 <b>重置订阅令牌</b>", "请选择订阅编号：", ""]
        for index, sub in enumerate(subs[:30], start=1):
            lines.append(f"{index}. {html.escape(str(sub['name']))}")
        lines.extend(
            [
                "",
                "<i>重置后旧订阅链接会立即失效。</i>",
                "发送数字选择，例如：<code>1</code>",
            ]
        )
        await update.effective_message.reply_html(
            "\n".join(lines),
            reply_markup=MAIN_KB,
            disable_web_page_preview=True,
        )
        return
    subs = await store.list_subs(user_id)
    index = int(args[0])
    if index < 1 or index > len(subs):
        await update.effective_message.reply_text("订阅编号不存在。", reply_markup=MAIN_KB)
        return
    sub = subs[index - 1]
    await reset_subscription_token(update.effective_message, user_id, sub)
async def reset_subscription_token(
    message: Any,
    user_id: int,
    sub: dict[str, Any],
) -> None:
    new_token = __import__("secrets").token_urlsafe(12)
    updated = await store.update_sub(user_id, int(sub["id"]), token=new_token)
    if not updated:
        await message.reply_text("令牌更新失败。", reply_markup=MAIN_KB)
        return
    await message.reply_html(
        f"✅ <b>{html.escape(str(updated['name']))}</b> 的访问令牌已更新。\n"
        "旧链接已失效。\n\n"
        f"<code>{html.escape(sub_token_url(new_token, 'clash'))}</code>",
        reply_markup=MAIN_KB,
        disable_web_page_preview=True,
    )
async def cmd_search_export(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    q = " ".join(context.args or []).strip().lower()
    subs = await store.list_subs(update.effective_user.id)
    hits = [s for s in subs if not q or q in f"{s['name']} {s['url']}".lower()]
    if not hits:
        await update.effective_message.reply_text("没有匹配订阅。", reply_markup=MAIN_KB)
        return
    nodes = []
    for sub in hits:
        nodes.extend(nodes_of(sub))
    if not nodes:
        await update.effective_message.reply_text("匹配订阅暂无可导出节点。", reply_markup=MAIN_KB)
        return
    _agg_u = agg_url(await store.get_or_create_agg_token(update.effective_user.id))
    await update.effective_message.reply_html(
        f"📦 搜索导出完成：{len(hits)} 个订阅，{len(nodes)} 个节点\n"
        f"<code>{html.escape(_agg_u)}</code>",
        reply_markup=MAIN_KB,
        disable_web_page_preview=True,
    )
async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    q = " ".join(context.args or []).strip()
    if not q:
        await update.effective_message.reply_text("用法：/s 关键词", reply_markup=MAIN_KB)
        return
    subs = await store.list_subs(update.effective_user.id)
    hits = []
    for i, sub in enumerate(subs, start=1):
        blob = f"{sub['name']} {sub['url']}".lower()
        if q.lower() in blob:
            hits.append(sub_summary_line(i, sub))
    if not hits:
        await update.effective_message.reply_text("没有匹配订阅。", reply_markup=MAIN_KB)
        return
    await update.effective_message.reply_html("🔍 搜索结果\n\n" + "\n\n".join(hits), reply_markup=MAIN_KB)
async def cmd_github_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """高可用 GitHub 搜索：并发检索代码片段与热门开源仓库，并提供网页直达按钮。"""
    if await deny(update):
        return
    query = " ".join(context.args or []).strip()
    if not query:
        await update.effective_message.reply_text("用法：/g 关键词或开源项目名称\n例如：/g clash 或 /g subs-bot", reply_markup=MAIN_KB)
        return
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    }
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    repos_results: list[dict[str, Any]] = []
    code_results: list[dict[str, Any]] = []
    source = "GitHub"
    try:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            # 1. 优先搜索高赞开源仓库 (免 Token 100% 可用)
            repo_url = f"https://api.github.com/search/repositories?q={quote_plus(query)}&sort=stars&order=desc&per_page=5"
            try:
                async with session.get(repo_url) as resp:
                    if resp.status == 200:
                        payload = await resp.json(content_type=None)
                        repos_results = payload.get("items") or []
            except Exception as e:
                log.warning("GitHub repo search failed: %s", e)
            # 2. 搜索公开代码 (有 Token 优先，无 Token 带扩展名)
            code_query = query
            if not GITHUB_TOKEN and " " not in query:
                code_query = f"{query} extension:yaml extension:txt"
            code_url = f"https://api.github.com/search/code?q={quote_plus(code_query)}&per_page=5"
            try:
                async with session.get(code_url) as resp:
                    if resp.status == 200:
                        payload = await resp.json(content_type=None)
                        code_results = payload.get("items") or []
            except Exception as e:
                log.warning("GitHub code search failed: %s", e)
            # 3. 如果代码为空，尝试备用 grep.app
            if not code_results:
                try:
                    async with session.get(
                        f"https://grep.app/api/search?q={quote_plus(query)}&regexp=false"
                    ) as resp:
                        if resp.status == 200:
                            payload = await resp.json(content_type=None)
                            grep_items = payload.get("hits", {}).get("hits", [])
                            if grep_items:
                                source = "grep.app"
                                code_results = grep_items[:5]
                except Exception:
                    pass
    except Exception as exc:
        log.warning("GitHub multi-search error: %s", exc)
    if not repos_results and not code_results:
        # 即使接口完全触发官方限流，依然提供一键直达网页结果的按钮
        web_search_url = f"https://github.com/search?q={quote_plus(query)}&type=code"
        btn_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🌐 点击在 GitHub 网页查看代码结果", url=web_search_url)]
        ])
        await update.effective_message.reply_html(
            f"🔎 <b>GitHub 搜索</b>\n关键词：<code>{html.escape(query)}</code>\n\n"
            "⚠️ 当前官方搜索 API 暂受频控限制，已为您生成网页端专属查询直链：",
            reply_markup=btn_kb,
            disable_web_page_preview=True,
        )
        return
    lines = [f"🔎 <b>GitHub 搜索结果</b>\n关键词：<code>{html.escape(query)}</code>\n"]
    # 展示热门开源项目
    if repos_results:
        lines.append("📦 <b>热门开源仓库：</b>")
        for r in repos_results:
            full_name = html.escape(str(r.get("full_name") or "unknown"))
            html_url = r.get("html_url") or ""
            stars = r.get("stargazers_count", 0)
            star_str = f"⭐ {stars / 1000:.1f}k" if stars >= 1000 else f"⭐ {stars}"
            desc = html.escape(str(r.get("description") or "无项目描述").strip())
            desc_short = desc[:45] + "…" if len(desc) > 45 else desc
            lines.append(f"• <a href=\"{html.escape(html_url, quote=True)}\"><b>{full_name}</b></a> ({star_str})\n  <i>{desc_short}</i>")
        lines.append("")
    # 展示代码搜索匹配项
    if code_results:
        lines.append(f"📄 <b>相关公开代码（{source}）：</b>")
        for item in code_results:
            if source == "GitHub":
                repo = item.get("repository") or {}
                repo_name = repo.get("full_name") or "unknown"
                path = item.get("path") or ""
                html_url = item.get("html_url") or ""
            else:
                repo = item.get("repo") or {}
                repo_name = repo.get("raw") or repo.get("name") or "unknown"
                path = item.get("path") or ""
                html_url = f"https://github.com/{repo_name}/blob/HEAD/{path}" if path else ""
            title = f"{repo_name}/{path}" if path else repo_name
            if html_url:
                lines.append(f"• <a href=\"{html.escape(html_url, quote=True)}\">{html.escape(title)}</a>")
            else:
                lines.append(f"• {html.escape(title)}")
    web_url = f"https://github.com/search?q={quote_plus(query)}&type=code"
    action_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🌐 在 GitHub 查看更多代码结果", url=web_url)]
    ])
    await update.effective_message.reply_html(
        "\n".join(lines),
        reply_markup=action_kb,
        disable_web_page_preview=True,
    )
COLLECT_NAME = "单节点合集"
COLLECT_URL = "collect://singlenodes"
async def add_nodes_to_collect(user_id: int, links: list[str]) -> tuple[int, int]:
    """把节点加入合集，按连接身份去重。
    Returns ``(added, skipped)``. 按身份而不是原始 URL 去重，因为同一个节点
    换个名字（#fragment）就是另一条字符串，但其实是同一个节点。
    """
    existing = await store.list_temp(user_id)
    seen: set[tuple[str, ...]] = set()
    for row in existing:
        parsed = parse_share_link(row["url"])
        if not parsed:
            parsed = {"share": row["url"], "name": row["name"], "type": "unknown"}
        if not parsed.get("share"):
            parsed["share"] = row["url"]
        seen.add(node_identity(parsed))
    added = skipped = 0
    _new_nodes: list[dict[str, Any]] = []
    for link in links:
        parsed = parse_share_link(link)
        if not parsed:
            parsed = {"share": link, "name": node_name_from_url(link), "type": "unknown"}
        if not parsed.get("share"):
            parsed["share"] = link
        key = node_identity(parsed)
        if key in seen:
            skipped += 1
            continue
        seen.add(key)
        name = parsed.get("name") or node_name_from_url(link)
        if await store.add_temp(user_id, link, name):
            added += 1
            _new_nodes.append(parsed)
        else:
            skipped += 1
    # 2026-12-20：新加入的合集节点立刻查服务商（ip-api），统一命名时才有服务商/国家
    if _new_nodes:
        try:
            await UNIFY.warm_providers(_new_nodes)
        except Exception:
            pass
    return added, skipped
async def collect_nodes(user_id: int) -> list[dict[str, Any]]:
    """把临时节点解析成统一格式的节点列表。"""
    rows = await store.list_temp(user_id)
    out: list[dict[str, Any]] = []
    for t in rows:
        parsed = parse_share_link(t["url"])
        if not parsed:
            parsed = {"name": t["name"], "type": "unknown", "share": t["url"]}
        else:
            parsed = dict(parsed)
            if not parsed.get("share"):
                parsed["share"] = t["url"]
            # 保留用户可见的名称
            if t.get("name"):
                parsed["name"] = t["name"]
        out.append(parsed)
    # 2026-12-20：合集节点同样统一命名（🇭🇰 香港 DMIT 01 …），与订阅/聚合同一套规则
    return UNIFY.renumber_node_names(dedup_nodes(out))
# ── 合集延迟测试支持 ─────────────────────────────────────────
# 合集的节点存在 temp_nodes 表，nodes_json 恒为空；直接走 nodes_with_rules
# 会得到 0 个节点（实测「合集测速看不到节点」）。这里统一取节点入口。
def is_collect_sub(sub: dict[str, Any]) -> bool:
    return str(sub.get("url") or "") == COLLECT_URL
async def nodes_for_probe(user_id: int, sub: dict[str, Any]) -> list[dict[str, Any]]:
    """测试用节点列表：合集走 collect_nodes，普通订阅走 nodes_with_rules。"""
    if is_collect_sub(sub):
        return await collect_nodes(user_id)
    return await nodes_with_rules(user_id, sub)
# 最近一次延迟测试结果缓存：供「清理死节点」按钮复用（内存，15 分钟有效）。
_LAST_PROBE: dict[str, dict[str, Any]] = {}
PROBE_CACHE_TTL = 15 * 60
def _probe_cache_key(sub: dict[str, Any]) -> str:
    return "collect" if is_collect_sub(sub) else f"sub:{sub.get('id')}"
def _remember_probe(sub: dict[str, Any], results: list[Any]) -> None:
    dead = [r for r in results if not r.ok]
    _LAST_PROBE[_probe_cache_key(sub)] = {"dead": dead, "ts": time.time(), "total": len(results)}
def _recent_dead(sub: dict[str, Any]) -> list[Any] | None:
    rec = _LAST_PROBE.get(_probe_cache_key(sub))
    if not rec:
        return None
    if time.time() - rec.get("ts", 0) > PROBE_CACHE_TTL:
        return None
    return rec.get("dead") or []
async def clean_collect_dead(user_id: int) -> int:
    """按最近一次延迟测试结果清理合集死节点。返回移除条数。"""
    sub = {"id": 0, "url": COLLECT_URL}
    dead = _recent_dead(sub)
    if dead is None:
        return -1  # 无有效缓存
    dead_keys = {(str(r.server), int(r.port)) for r in dead if r.server and r.port}
    if not dead_keys:
        return 0
    rows = await store.list_temp(user_id)
    removed = 0
    for row in rows:
        parsed = parse_share_link(row["url"])
        if not parsed:
            continue
        key = (str(parsed.get("server") or ""), int(parsed.get("port") or 0))
        if key in dead_keys:
            if await store.delete_temp_by_id(user_id, int(row["id"])):
                removed += 1
    return removed
async def dedupe_collect(user_id: int) -> int:
    """刷新去重：按连接身份清理合集内的存量重复条目（保留首见）。返回移除条数。
    与入库去重（add_nodes_to_collect）互补——这里面向已入库的存量数据：
    旧版本入库的重复、换名重复、参数顺序不同等都能清理。
    无法解析的条目用原始 URL 判重，不会与正常节点互相误伤。
    """
    rows = await store.list_temp(user_id)
    seen: set[Any] = set()
    removed = 0
    for row in rows:
        parsed = parse_share_link(row["url"])
        if not parsed or not parsed.get("server"):
            # 解析失败/无 server 的条目用原始 URL 判重（避免空身份互相误判）
            key: tuple[Any, ...] = ("raw", str(row["url"] or "").strip().lower())
        else:
            if not parsed.get("share"):
                parsed["share"] = row["url"]
            key = node_identity(parsed)
        if key in seen:
            if await store.delete_temp_by_id(user_id, int(row["id"])):
                removed += 1
            continue
        seen.add(key)
    return removed
async def collapse_collect_rows(user_id: int) -> int:
    """同一个人只允许一条 collect:// 指针；重复的当场收敛掉，返回删了几条。

    为什么会有重复：单节点合集的「订阅行」只是给列表/详情页用的指针，节点本体在
    temp_nodes。恢复旧备份、并发脚本重建、手动 add_sub 都会再造出一条，用户就会在
    订阅列表里看到两个「单节点合集 [? GB] 未知」。面板本身只读 temp_nodes，所以删
    副本不丢节点。
    """
    try:
        subs = await store.list_subs(user_id, with_nodes=False)
    except Exception as e:  # noqa: BLE001
        log.warning("收敛合集指针时读列表失败: %s", e)
        return 0
    rows = [s for s in subs if str(s.get("url") or "") == COLLECT_URL]
    if len(rows) <= 1:
        return 0
    rows.sort(key=lambda s: int(s["id"]))
    keep = rows[0]
    gone = 0
    for s in rows[1:]:
        try:
            ok = await store.delete_sub_hard(user_id, int(s["id"]))
        except Exception as e:  # noqa: BLE001
            log.warning("删除重复合集指针 id=%s 失败: %s", s.get("id"), e)
            continue
        if ok:
            gone += 1
            log.warning(
                "重复的合集指针已收敛：删除 id=%s，保留 id=%s（节点在 temp_nodes，不受影响）",
                s.get("id"), keep.get("id"),
            )
    return gone


async def ensure_collect_sub(user_id: int) -> dict[str, Any] | None:
    """确保合集在订阅列表里存在；没有节点时返回 None。"""
    await collapse_collect_rows(user_id)
    rows = await store.list_temp(user_id)
    if not rows:
        return None
    subs = await store.list_subs(user_id, with_nodes=False)
    for s in subs:
        if s["url"] == COLLECT_URL:
            return s
    return await store.add_sub(user_id, COLLECT_NAME, COLLECT_URL)
# ── 单节点合集：国家/地区分布（2026-12-27，对齐 Node bot bundlePanelText 图3）──
_COLLECT_FLAG_RX = re.compile(r"[\U0001F1E6-\U0001F1FF]{2}")
_COLLECT_CHIP_TOP = 8
_COLLECT_PREVIEW = 6


def collect_region_dist(nodes: list[dict[str, Any]]) -> list[tuple[str, int]]:
    """合集节点按国家/地区聚合 → [(地区键, 数量)]，数量降序。键口径同 subs_unify.REGION_FLAG。"""
    dist: dict[str, int] = {}
    for n in nodes or []:
        if not isinstance(n, dict):
            continue
        name = str(n.get("name") or "")
        key = UNIFY.unify_region_key(name) or "other"
        dist[key] = dist.get(key, 0) + 1
    return sorted(dist.items(), key=lambda kv: (-kv[1], kv[0]))


def collect_region_chips(nodes: list[dict[str, Any]], top: int = _COLLECT_CHIP_TOP) -> str:
    """`🇭🇰14 🇯🇵13 …` 地区分布小标签（取前 top 个地区）。"""
    return " ".join(
        f"{UNIFY.REGION_FLAG.get(k, '🌐')}{v}" for k, v in collect_region_dist(nodes)[:top]
    )


def collect_node_flag(name: str) -> str:
    """节点名对应的国旗；认不出地区给 🌐。"""
    key = UNIFY.unify_region_key(str(name or ""))
    return UNIFY.REGION_FLAG.get(key, "🌐") if key else "🌐"


def collect_node_label(name: str, limit: int = 24) -> str:
    """节点名去掉国旗后的纯文字（国旗单独放前面，避免重复）。"""
    s = _COLLECT_FLAG_RX.sub("", str(name or "")).strip() or "未命名"
    return s if len(s) <= limit else s[: max(1, limit - 1)] + "…"


async def collect_pick_page_url(user_id: int) -> str:
    """合集的「选格式页」短链：/s/<code> —— 浏览器打开是格式选择页，客户端直接下载。"""
    try:
        token = await _collect_token(user_id)
        code = await store.create_short(user_id, collect_smart_url(token))
        return f"{PUBLIC_BASE_URL}/s/{code}"
    except Exception as exc:  # noqa: BLE001
        log.warning("collect pick page url failed: %s", exc)
        return ""


async def cmd_collect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """单节点合集：查看 / 取链接 / 清空。"""
    if await deny(update):
        return
    user_id = update.effective_user.id
    rows = await store.list_temp(user_id)
    if not rows:
        await update.effective_message.reply_text(
            "🧩 单节点合集为空。\n\n直接粘贴 ss:// vmess:// vless:// trojan:// 等节点链接，"
            "会自动归入合集并生成一个聚合链接。",
            reply_markup=MAIN_KB,
        )
        return
    sub = await ensure_collect_sub(user_id)
    nodes = await collect_nodes(user_id)
    # 2026-12-27：面板对齐 Node bot 图3 —— 数量 + 地区分布（国旗）+ 节点预览 + 🎯 选格式页
    chips = collect_region_chips(nodes)
    preview = "\n".join(
        f"{collect_node_flag(str(n.get('name') or ''))} "
        f"{html.escape(collect_node_label(str(n.get('name') or '')))}"
        for n in nodes[:_COLLECT_PREVIEW]
    )
    more = f"\n<i>…另有 {len(nodes) - _COLLECT_PREVIEW} 个</i>" if len(nodes) > _COLLECT_PREVIEW else ""
    page_url = await collect_pick_page_url(user_id)
    lines = [
        f"📦 <b>{COLLECT_NAME}</b>",
        "<i>零散节点自动汇集 · 可独立导出</i>",
        "",
        f"<blockquote>🔢 <b>共 {len(nodes)} 个节点</b>",
        f"<i>原始 {len(rows)} 条，已自动去重</i>",
    ]
    if chips:
        lines.append(f"🌏 {chips}")
    if preview:
        lines.append(preview + more)
    lines.append("</blockquote>")
    if page_url:
        lines.append("")
        lines.append("🎯 选格式页")
        lines.append(f"<code>{html.escape(page_url)}</code>")
    lines.append("")
    lines.append("<i>选择客户端后生成对应格式的固定链接；新增节点后无需换链接。</i>")
    # 2026-11-28：固定 2/2/2/1（见 kbd.py）—— 除最后一行外每行都是 2 格，
    # Telegram 才把两列排成一条竖线；原来 1/2/2/1/1 会看出错位。
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎯 选择客户端格式", callback_data="collect:pick"),
         InlineKeyboardButton("📋 节点清单", callback_data="collect:list")],
        [InlineKeyboardButton("🔄 刷新去重", callback_data="collect:dedup"),
         InlineKeyboardButton("📶 延迟测试/清理", callback_data="collect:probe")],
        [InlineKeyboardButton("🗑 清空合集", callback_data="collect:clear"),
         InlineKeyboardButton("🔍 查入口/出口", callback_data="sub:exit:0")],
        [InlineKeyboardButton("🏠 主菜单", callback_data="list:home")],
    ])
    await update.effective_message.reply_html("\n".join(lines), reply_markup=kb, disable_web_page_preview=True)
    _ = sub
async def http_collect(request: web.Request) -> web.Response:
    """合集下载入口：/collect/<token>/<kind>（SEC-02：token 化，无效 token 404）"""
    user_id = await store.user_id_by_agg_token(request.match_info.get("token", ""))
    if user_id is None:
        return web.Response(status=404, text="not found")
    # 授权检查：管理员 + 已批准用户可下载；被收回授权后其订阅链接立即失效
    if not allowed(user_id):
        return web.Response(status=404, text="not found")
    _blocked = await guardx.gate(user_id, request, what="聚合/合集")
    if _blocked is not None:
        return _blocked
    raw_kind = request.match_info.get("kind", "")
    kind = normalize_format(detect_target_format(request.headers.get("User-Agent", ""), raw_kind))
    nodes = await collect_nodes(user_id)
    nodes = filter_anytls(nodes, await anytls_mode_of(user_id))
    # 2026-12-20：ninja 类型先剔除，去 anytls 后整表重编号，避免某地区编号出现缺口
    nodes = [n for n in nodes if str(n.get("type", "")).lower() not in _CLASH_DROP_TYPES]
    nodes = UNIFY.renumber_node_names(nodes)
    if not nodes:
        # 合集为空：明确说明而不是丢一个空响应（客户端会显示成「配置损坏」）
        return web.Response(
            status=200,
            text="# 🧩 单节点合集为空\n# 先给 bot 发送 ss:// vmess:// vless:// 等节点链接，"
                 "再点「🧩 单节点合集」查看。\n",
            content_type="text/plain",
            headers={"X-Node-Count": "0"},
        )
    # Surfboard 的 #!MANAGED-CONFIG 必须写「本机可访问的地址」，否则客户端
    # 拿它去更新会失败 —— 这里用不带 kind 后缀的 /collect/<uid>/surfboard
    # 2026-11-22：优先 Sub-Store 引擎渲染，失败降级本地（同 http_sub）。
    _route_mode = await route_mode_of(user_id)
    _ad_mode = await ad_mode_of(user_id)
    _base_url = f"{PUBLIC_BASE_URL}{request.path}"
    body = await render_via_engine(nodes, kind, _base_url)
    if body:
        body = await asyncio.to_thread(_inject_only, body, kind, _route_mode, _ad_mode)
    else:
        # ⚠️ 顺序决定规则优先级：分流先注入、去广告后注入 → 去广告排最前。
        body = await asyncio.to_thread(
            _render_and_inject, nodes, kind, _base_url, _route_mode, _ad_mode
        )
    content_type = "application/json" if kind == "singbox" else (
        "text/yaml" if kind == "clash" else "text/plain"
    )
    headers = sub_meta_headers({"name": COLLECT_NAME}, kind)
    headers["X-Node-Count"] = str(len(nodes))
    return web.Response(
        text=body,
        content_type=content_type,
        headers=headers,
    )
async def cmd_pshare(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    私密分享：/pshare 编号 [可领取次数] —— 生成限次领取的订阅链接（60 分钟有效）。
    对齐 node 端 /pshare：领取走 /start claim_<code>；存储复用 store.create_share。
    """
    if await deny(update):
        return
    user_id = update.effective_user.id
    args = context.args or []
    subs = await store.list_subs(user_id, with_nodes=True)
    if not args or not args[0].isdigit():
        rows = await store.list_subs(user_id)
        lines = ["🔒 <b>私密分享</b>（生成限次领取的订阅链接，60 分钟内有效）", ""]
        for i, s in enumerate(rows, start=1):
            mark = " 🧩" if is_collect_sub(s) else ""
            lines.append(f"<code>{i:02d}</code> {html.escape(str(s.get('name') or ''))[:30]}{mark}")
        lines += ["", "用法：<code>/pshare 编号 [可领取次数]</code>（默认 1 次，最长 50 次）",
                  "<i>对方点开链接即可领取订阅地址；次数用尽/过期自动失效。</i>"]
        await update.effective_message.reply_html("\n".join(lines), reply_markup=MAIN_KB)
        return
    idx = int(args[0])
    if idx < 1 or idx > len(subs):
        await update.effective_message.reply_text(f"没有编号 {idx}。", reply_markup=MAIN_KB)
        return
    sub = subs[idx - 1]
    if is_collect_sub(sub):
        await update.effective_message.reply_text(
            "🧩 合集订阅请直接把聚合链接发给自己（/export），私密分享仅支持单条订阅。",
            reply_markup=MAIN_KB,
        )
        return
    max_views = 1
    if len(args) > 1 and args[1].isdigit():
        max_views = max(1, min(50, int(args[1])))
    content = sub_smart_url(str(sub.get("token") or ""))
    code = await store.create_share(
        sender_id=user_id,
        sender_name=str(update.effective_user.first_name or "用户"),
        content=content,
        max_views=max_views,
        duration_minutes=60,
    )
    bot_username = get_bot_username(context.bot)
    link = f"https://t.me/{bot_username}?start=claim_{code}"
    await update.effective_message.reply_html(
        "🔒 <b>私密分享已生成</b>\n"
        f"<blockquote>{html.escape(str(sub.get('name') or ''))} · 可领取 {max_views} 次 · 60 分钟内有效</blockquote>\n"
        "领取链接：\n"
        f"<code>{html.escape(link)}</code>\n"
        "<i>对方点开后会收到订阅地址；次数用尽/过期自动失效。</i>",
        reply_markup=MAIN_KB,
        disable_web_page_preview=True,
    )

async def cmd_delnode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    移除合集内节点：/delnode 编号 —— 对齐 node 端 /delnode（dropBundleNode 等价）。
    编号按 /temp 列表顺序（list_temp 存储行序）。
    """
    if await deny(update):
        return
    user_id = update.effective_user.id
    args = context.args or []
    temps = await store.list_temp(user_id)
    if not args or not args[0].isdigit():
        lines = ["🧩 <b>合集节点移除</b>（对齐 node 端 /delnode）", ""]
        if temps:
            for i_, t in enumerate(temps, start=1):
                lines.append(f"<code>{i_:02d}</code> {html.escape(str(t.get('name') or ''))[:40]}")
        else:
            lines.append("当前没有临时/合集节点。")
        lines += ["", "用法：<code>/delnode 编号</code>（移除对应节点）"]
        await update.effective_message.reply_html("\n".join(lines), reply_markup=MAIN_KB)
        return
    idx = int(args[0])
    if idx < 1 or idx > len(temps):
        await update.effective_message.reply_text(f"没有编号 {idx}。", reply_markup=MAIN_KB)
        return
    t = temps[idx - 1]
    await store.delete_temp_by_id(user_id, int(t["id"]))
    await update.effective_message.reply_text(
        f"✔️ 已移除：{html.escape(str(t.get('name') or ''))[:40]}",
        reply_markup=MAIN_KB,
    )

async def cmd_temp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    args = context.args or []
    user_id = update.effective_user.id
    if args and args[0].lower() == "clear":
        n = await store.clear_temp(user_id)
        await update.effective_message.reply_text(f"已清空临时节点 {n} 条。", reply_markup=MAIN_KB)
        return
    rows = await store.list_temp(user_id)
    if not rows:
        await update.effective_message.reply_text("临时列表为空。", reply_markup=MAIN_KB)
        return
    # 只显示 协议 + 名称 + server，节点多时不再堆完整 URL（48 条就会超 4096 上限）
    nodes = await collect_nodes(user_id)
    lines = [f"🧩 <b>{COLLECT_NAME}</b> — 共 {len(rows)} 条 / {len(nodes)} 个有效节点\n"]
    page_size = 30
    for i, n in enumerate(nodes[:page_size], start=1):
        typ = html.escape(str(n.get("type") or "?").upper())
        nm = html.escape(str(n.get("name") or "未命名")[:26])
        addr = html.escape(f"{n.get('server') or '?'}:{n.get('port') or '?'}")
        lines.append(f"<code>{i:02d}</code> [{typ}] {nm} · {addr}")
    if len(nodes) > page_size:
        lines.append(f"\n<i>… 其余 {len(nodes) - page_size} 个已省略</i>")
    lines.append("\n<i>用「🧩 单节点合集」可一键取聚合链接。</i>")
    await update.effective_message.reply_html("\n".join(lines), reply_markup=MAIN_KB)
async def show_detail(update: Update, user_id: int, idx: int, page: int = 0) -> None:
    subs = await store.list_subs(user_id)
    if idx < 1 or idx > len(subs):
        await update.effective_message.reply_text("编号不存在。", reply_markup=MAIN_KB)
        return
    sub = subs[idx - 1]
    if is_collect_sub(sub):
        # 合集是虚拟订阅：节点在 temp_nodes，跳过刷新（collect:// 必失败）
        nodes = await collect_nodes(user_id)
    else:
        if not nodes_of(sub):
            sub = await refresh_sub(user_id, sub)
        nodes = await nodes_with_rules(user_id, sub)
    await update.effective_message.reply_html(
        await detail_text_async(sub, idx, nodes),
        reply_markup=detail_keyboard(int(sub["id"]), page, len(nodes)),
        disable_web_page_preview=True,
    )
MENU_TEXTS = keyboard_menu_texts() | MENU_TEXT_EXTRA


async def _ai_deliver(update, context, parsed: dict, results: list, placeholder=None) -> None:
    """AI 探测结果 → 首选 Rich Message 原生表格（PR.send_rich），失败回退文字报告。"""
    report = AI.format_ai_report(parsed, results)
    html_body = AI.build_ai_rich_html(parsed, results) if results else ""
    if html_body:
        try:
            if await PR.send_rich(
                context.bot, update.effective_chat.id,
                placeholder.message_id if placeholder is not None else None,
                html_body, MAIN_KB.to_dict(),
            ):
                return
        except Exception:
            log.warning("ai rich table send failed", exc_info=True)
    if placeholder is not None:
        try:
            await placeholder.edit_text(report[:4000], reply_markup=MAIN_KB)
            return
        except Exception:
            pass
    await update.effective_message.reply_text(report[:4000], reply_markup=MAIN_KB)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    text = (update.effective_message.text or "").strip()
    # 键盘改名的兼容层：新旧按钮文案都收敛到分派链认识的字面量（见 _MENU_CANON）
    text = _MENU_CANON.get(text, text)

    user_id = update.effective_user.id
    if not text:
        return
    # ── 交互状态机 ─────────────────────────────────
    state = take_await(context.user_data)
    # ReplyKeyboard 菜单按钮优先级最高：点击菜单时取消正在等待的输入。
    menu_texts = MENU_TEXTS
    if state and text in menu_texts and context.user_data is not None:
        context.user_data.pop("await", None)
        state = None
    if text.lower() in ("取消", "/cancel", "cancel", "退出"):
        # 斜杠形式由 CommandHandler("cancel", cmd_cancel) 接管，这里只处理纯文本「取消」；
        # 两种入口共用同一套清理动作，回复文案保持一致（qa_flows 两条用例都断言「已取消」）。
        if context.user_data is not None:
            clear_await(context.user_data)
        await update.effective_message.reply_text("已取消当前操作。", reply_markup=MAIN_KB)
        return
    # ── 换订阅链接状态机（2026-11-09）─────────────────
    # 原地替换 url：访问令牌、名称锁、手动流量/到期、规则、短链、编号全部保留。
    # 先验证新链接能解析出真实节点，失败时原链接与所有设定都不动。
    if state == "sub_editurl":
        sub_id = (context.user_data or {}).pop("editurl_sub_id", None)
        page = (context.user_data or {}).pop("editurl_page", 0)
        if context.user_data is not None:
            context.user_data.pop("await", None)
        new_url = text.strip()
        sub = await store.get_sub(user_id, sub_id) if sub_id else None
        if not sub:
            await update.effective_message.reply_text("❌ 订阅不存在或已被删除。", reply_markup=MAIN_KB)
            return
        if not new_url.startswith(("http://", "https://")):
            await update.effective_message.reply_text(
                "❌ 请粘贴 http/https 开头的订阅地址，原链接未改动。", reply_markup=MAIN_KB)
            return
        if new_url == str(sub.get("url") or ""):
            await update.effective_message.reply_text(
                "ℹ️ 新链接与当前链接相同，无需更换。", reply_markup=MAIN_KB)
            return
        result = await fetch_subscription(new_url)
        nodes, meta, err = result
        if err or not nodes:
            await update.effective_message.reply_text(
                f"❌ 新链接验证失败：{html.escape(str(err or '未解析到可用节点')[:200])}\n"
                "<i>原链接和全部设定保持不变。</i>",
                parse_mode=ParseMode.HTML, reply_markup=MAIN_KB)
            return
        old_hints = str(sub.get("hints_json") or "")
        try:
            old_map = json.loads(old_hints) if old_hints else {}
        except Exception:
            old_map = {}
        if not isinstance(old_map, dict):
            old_map = {}
        old_map.pop("error_evidence", None)
        old_map.pop("error_evidence_at", None)
        fields: dict[str, Any] = {
            "url": new_url,
            "hints_json": json.dumps(old_map, ensure_ascii=False) if old_map else "",
        }
        updated = await store.update_sub(user_id, int(sub_id), **fields)
        if not updated:
            await update.effective_message.reply_text("❌ 保存失败，原链接未改动。", reply_markup=MAIN_KB)
            return
        updated = await refresh_sub(user_id, updated, rename=False, fetch_result=result) or updated
        nodes = await nodes_with_rules(user_id, updated)
        subs = await store.list_subs(user_id)
        idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == int(sub_id)), sub_id)
        await update.effective_message.reply_html(
            "✅ <b>订阅链接已更换并刷新</b>\n"
            "<i>访问令牌与短链不变，客户端无需重新导入。</i>\n\n"
            + await detail_text_async(updated, idx, nodes),
            reply_markup=detail_keyboard(int(sub_id), page, len(nodes)),
            disable_web_page_preview=True,
        )
        return
    # ── 订阅重命名状态机 ─────────────────────────
    if state == "sub_rename":
        sub_id = (context.user_data or {}).pop("rename_sub_id", None)
        page = (context.user_data or {}).pop("rename_page", 0)
        context.user_data.pop("await", None)
        new_name = text.strip()
        if not new_name or len(new_name) > 64:
            await update.effective_message.reply_text("❌ 名称不能为空且不能超过 64 个字符，重命名已取消。", reply_markup=MAIN_KB)
            return
        updated = await store.update_sub(user_id, sub_id, name=new_name, name_locked=1)
        if not updated:
            await update.effective_message.reply_text("❌ 订阅不存在或已被删除。", reply_markup=MAIN_KB)
            return
        nodes = await nodes_with_rules(user_id, updated)
        subs = await store.list_subs(user_id)
        idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == sub_id), sub_id)
        await update.effective_message.reply_html(
            f"✅ 订阅名称已更新为：<b>{html.escape(new_name)}</b>\n\n"
            + await detail_text_async(updated, idx, nodes),
            reply_markup=detail_keyboard(sub_id, page, len(nodes)),
            disable_web_page_preview=True,
        )
        return
    # ── 手动设置流量 ─────────────────────────────
    if state == "sub_setflow":
        sub_id = (context.user_data or {}).pop("setflow_sub_id", None)
        page = (context.user_data or {}).pop("setflow_page", 0)
        context.user_data.pop("await", None)
        parsed = parse_flow_input(text)
        if parsed is None:
            await update.effective_message.reply_text(
                "❌ 格式不对，已取消。示例：<code>500GB</code> / <code>1.5TB</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=MAIN_KB,
            )
            return
        fields: dict[str, Any] = {}
        if "total" in parsed:
            fields["manual_total"] = parsed["total"]
        if "used" in parsed:
            fields["manual_used"] = parsed["used"]
        # 只设总量、没写「已用」时补 0，保证剩余流量当场可算出来
        # （历史记录里 manual_used 为 None 的由 remain_traffic_gb 兜底）。
        if "total" in parsed and "used" not in parsed:
            fields["manual_used"] = 0.0
        updated = await store.update_sub(user_id, sub_id, **fields)
        if not updated:
            await update.effective_message.reply_text("❌ 订阅不存在或已被删除。", reply_markup=MAIN_KB)
            return
        nodes = await nodes_with_rules(user_id, updated)
        subs = await store.list_subs(user_id)
        idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == sub_id), sub_id)
        await update.effective_message.reply_html(
            "✅ <b>流量已设定</b>\n\n" + await detail_text_async(updated, idx, nodes),
            reply_markup=detail_keyboard(sub_id, page, len(nodes)),
            disable_web_page_preview=True,
        )
        return
    # ── 手动设置到期 ─────────────────────────────
    if state == "sub_setexp":
        sub_id = (context.user_data or {}).pop("setexp_sub_id", None)
        page = (context.user_data or {}).pop("setexp_page", 0)
        context.user_data.pop("await", None)
        ts = parse_expire_input(text)
        if ts is None:
            await update.effective_message.reply_text(
                "❌ 格式不对，已取消。示例：<code>2027-01-01</code> 或 <code>30天</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=MAIN_KB,
            )
            return
        updated = await store.update_sub(user_id, sub_id, manual_expire=ts)
        if not updated:
            await update.effective_message.reply_text("❌ 订阅不存在或已被删除。", reply_markup=MAIN_KB)
            return
        nodes = await nodes_with_rules(user_id, updated)
        subs = await store.list_subs(user_id)
        idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == sub_id), sub_id)
        await update.effective_message.reply_html(
            "✅ <b>到期时间已设定</b>\n\n" + await detail_text_async(updated, idx, nodes),
            reply_markup=detail_keyboard(sub_id, page, len(nodes)),
            disable_web_page_preview=True,
        )
        return
    # ── 令牌重置选择状态机 ───────────────────────
    if state == "token_sub":
        context.user_data.pop("await", None)
        if not text.isdigit():
            await update.effective_message.reply_text(
                "❌ 订阅编号必须是数字，操作已取消。",
                reply_markup=MAIN_KB,
            )
            return
        sub = await sub_by_display_index(user_id, int(text))
        if not sub:
            await update.effective_message.reply_text(
                "❌ 订阅编号不存在，操作已取消。",
                reply_markup=MAIN_KB,
            )
            return
        sub_id = int(sub["id"])
        await update.effective_message.reply_html(
            f"🔑 确认重置「{html.escape(str(sub['name']))}」的访问令牌？\n"
            "<i>旧订阅链接会立即失效，需要重新导入客户端。</i>",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "✅ 确认重置",
                            callback_data=f"sub:token:{sub_id}",
                        ),
                        InlineKeyboardButton(
                            "❌ 取消",
                            callback_data=f"sub:open:{sub_id}:0",
                        ),
                    ]
                ]
            ),
            disable_web_page_preview=True,
        )
        return
    # ── 页码跳转状态机 ──────────────────────────────
    if state == "list_jump":
        context.user_data.pop("await", None)
        if not text.isdigit():
            await update.effective_message.reply_text("❌ 页码必须是数字，已取消跳转。", reply_markup=MAIN_KB)
            return
        page = int(text) - 1
        if page < 0:
            page = 0
        subs_total = await store.count_subs(user_id)
        max_page = max(0, (subs_total - 1) // 8)
        if page > max_page:
            await update.effective_message.reply_text(
                f"❌ 页码超出范围（最大 {max_page + 1}），已取消。", reply_markup=MAIN_KB
            )
            return
        text_out, kb = await render_list(user_id, page)
        await update.effective_message.reply_html(text_out, reply_markup=kb, disable_web_page_preview=True)
        return
    # ── 路径对应新增状态机 ─────────────────────────
    if state == "path_add":
        rule = parse_path_rule(text)
        if rule is None:
            # 保留等待状态，输错后可直接重试，不用重新点“添加对应”。
            await update.effective_message.reply_text(PATH_ADD_PROMPT)
            return
        context.user_data.pop("await", None)
        await store.upsert_path_map(user_id, *rule)
        page_text, page_kb = await render_path_page(user_id)
        await update.effective_message.reply_html(
            f"✅ 已添加路径对应：<code>{html.escape(rule[0])}</code> → {html.escape(rule[1])}\n\n{page_text}",
            reply_markup=page_kb,
        )
        return
    # ── /ai API 测试状态机 ─────────────────────────
    if state == "api_test":
        context.user_data.pop("await", None)
        # 2026-12-26：统一走 ai_probe（地址|Key、.env、JSON、curl、Gemini ?key= 都认）
        _ai_parsed = AI.parse_ai_input(text)
        if not AI.has_ai_signal(_ai_parsed):
            await update.effective_message.reply_text(
                "⚠️ 格式错误：未解析到任何 API 地址和 Key。\n请用 地址|Key（每行一组），也支持直接粘贴 .env / JSON / curl。",
                reply_markup=MAIN_KB,
            )
            return
        _ai_results = await AI.run_ai_probe(_ai_parsed) if _ai_parsed.get("pairs") else []
        await _ai_deliver(update, context, _ai_parsed, _ai_results)
        return
    # ── 内联排序状态机 ─────────────────────────────
    if state == "inline_sort":
        context.user_data.pop("await", None)
        mode = text.strip()
        valid_modes = {"默认", "流量", "到期", "名称"}
        if mode not in valid_modes:
            await update.effective_message.reply_text(
                f"❌ 不支持的排序方式：{mode}\n可选：{' / '.join(sorted(valid_modes))}", reply_markup=MAIN_KB
            )
            return
        context.user_data["sort_mode"] = mode
        # 2026-12-01：cmd_inline_sort 的带参分支早已落库，这条交互分支漏了 ——
        # 用户点 /i 再回一句「名称」会看到「已切换」，但 render_list 读的是 DB，
        # 列表排序一动不动（qa_flows: inline_sort 复现：DB 仍是「默认」）。
        with suppress(Exception):
            await store.set_feature_setting(user_id, "sort_mode", mode)
        await update.effective_message.reply_text(f"✅ 内联排序已切换为：{mode}", reply_markup=MAIN_KB)
        return
    # ── 规则配置状态机 ─────────────────────────────
    if state == "rule_sub":
        context.user_data.pop("await", None)
        if not text.isdigit():
            await update.effective_message.reply_text(
                "❌ 订阅编号必须是数字，操作已取消。", reply_markup=MAIN_KB
            )
            return
        sub = await sub_by_display_index(user_id, int(text))
        if not sub:
            await update.effective_message.reply_text(
                "❌ 订阅不存在，操作已取消。", reply_markup=MAIN_KB
            )
            return
        sub_id = int(sub["id"])
        context.user_data["rule_sub_id"] = sub_id
        set_await(context.user_data, "rule_edit")
        await update.effective_message.reply_html(
            f"⚙️ 正在编辑「<b>{html.escape(str(sub['name']))}</b>」的规则。\n\n"
            + _rule_help()
            + "\n\n发送 <code>完成</code> 退出规则编辑。",
            reply_markup=MAIN_KB,
            disable_web_page_preview=True,
        )
        return
    if state == "rule_edit":
        if text in ("完成", "退出", "结束", "取消"):
            context.user_data.pop("await", None)
            sub_id = int(context.user_data.pop("rule_sub_id", 0) or 0)
            text_out, keyboard = await render_rules(user_id, sub_id)
            await update.effective_message.reply_html(
                text_out, reply_markup=keyboard, disable_web_page_preview=True
            )
            return
        if text in ("规则清单", "查看规则", "清空规则", "规则清空"):
            sub_id = int(context.user_data.get("rule_sub_id") or 0)
            if text in ("清空规则", "规则清空"):
                await store.clear_subscription_rules(user_id, sub_id)
            text_out, keyboard = await render_rules(user_id, sub_id)
            await update.effective_message.reply_html(
                text_out, reply_markup=keyboard, disable_web_page_preview=True
            )
            return
        rule = parse_rule_command(text)
        if rule is None:
            await update.effective_message.reply_text(
                "❌ 规则格式不正确。请使用 include / exclude / rename / type / sort / dedup。"
            )
            return
        sub_id = int(context.user_data.get("rule_sub_id") or 0)
        await store.add_subscription_rule(
            user_id,
            sub_id,
            rule.action,
            rule.value,
            rule.replacement,
        )
        text_out, keyboard = await render_rules(user_id, sub_id)
        await update.effective_message.reply_html(
            "✅ 规则已添加。\n\n" + text_out,
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
        return
    if text in ("📦 订阅列表", "📋 订阅列表", "订阅列表"):
        return await cmd_list(update, context)
    if text in ("⏳ 临期列表", "🟠 临期列表", "临期列表"):
        return await cmd_expire(update, context)
    if text in ("⚙️ 规则管理", "规则管理"):
        return await cmd_rule(update, context)
    if text in ("📶 延迟测试", "延迟测试"):
        return await cmd_ping(update, context)
    if text in ("🔄 自动刷新", "自动刷新"):
        return await cmd_auto(update, context)
    if text in ("🔑 重置令牌", "重置令牌"):
        return await cmd_token(update, context)
    if text in ("🔗 短链", "短链"):
        return await cmd_short(update, context)
    if text in ("📦 导出", "📤 导出链接", "导出", "导出链接", "📦 聚合订阅", "聚合订阅"):
        return await cmd_export(update, context)
    if text in ("🔄 更新所有", "更新所有"):
        return await cmd_update_all_ask(update, context)
    if text in ("🔢 重置编号", "重置编号"):
        return await cmd_renumber(update, context)
    if text in ("♻️ 撤销删除", "撤销删除"):
        return await cmd_recycle(update, context)
    if text in ("🧩 单节点合集", "单节点合集", "合集"):
        return await cmd_collect(update, context)
    if text in ("🧭 路径对应", "路径对应"):
        return await cmd_path(update, context)
    if text in ("人工智能", "🤖 人工智能"):
        context.args = []
        return await cmd_api_test(update, context)
    if text in ("❓ 帮助菜单", "帮助菜单", "帮助"):
        return await cmd_help(update, context)
    if text in ("🛡 去广告", "去广告"):
        context.args = []
        return await cmd_ad(update, context)
    if text in ("🚦 分流规则", "分流规则", "分流"):
        context.args = []
        return await cmd_route(update, context)
    if text in ("🧩 格式列表", "格式列表", "格式"):
        return await cmd_formats(update, context)
    if text.lower() in ("🔐 订阅安全", "订阅安全", "订阅锁", "lock", "/lock"):
        _text, _kb = await guardx.panel(user_id)
        await update.effective_message.reply_html(_text, reply_markup=_kb)
        return
    if text in ("👥 授权管理", "授权管理", "授权"):
        context.args = []
        return await cmd_auth(update, context)
    if text.isdigit():
        return await show_detail(update, user_id, int(text))
    if text.startswith("短链 ") or text.lower().startswith("short "):
        target = text.split(" ", 1)[1].strip()
        if not re.match(r"^https?://", target):
            await update.effective_message.reply_text("短链目标必须是 http/https 链接。")
            return
        code = await store.create_short(user_id, target)
        short = f"{PUBLIC_BASE_URL}/s/{code}"
        await update.effective_message.reply_html(
            "✅ <b>短链已生成</b>\n"
            "<i>浏览器打开会先显示格式选择页；订阅客户端访问直接跳转。</i>\n\n"
            f"<code>{html.escape(short)}</code>",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📋 复制短链", copy_text=CopyTextButton(text=short))],
                [InlineKeyboardButton("🌐 浏览器打开", url=short)],
                [InlineKeyboardButton("🏠 主菜单", callback_data="list:home")],
            ]),
            disable_web_page_preview=True,
        )
        return
    # ── AI API 地址 + Key 自动识别（2026-12-26）─────────
    # 只认「成对的地址+Key」「强特征的 AI 地址」「已知格式的 Key」；订阅链接/节点链接不走这里。
    _ai_parsed = AI.parse_ai_input(text)
    if AI.has_ai_signal(_ai_parsed):
        _ai_msg = None
        if _ai_parsed.get("pairs"):
            _ai_msg = await update.effective_message.reply_text("🧪 识别到 AI API 凭据，正在测试…")
        _ai_results = await AI.run_ai_probe(_ai_parsed) if _ai_parsed.get("pairs") else []
        await _ai_deliver(update, context, _ai_parsed, _ai_results, placeholder=_ai_msg)
        return
    if "=" in text and not text.lower().startswith("http") and "://" not in text.split("=", 1)[0]:
        rule = parse_path_rule(text)
        if rule is None:
            await update.effective_message.reply_text(PATH_ADD_PROMPT)
            return
        await store.upsert_path_map(user_id, *rule)
        page_text, page_kb = await render_path_page(user_id)
        await update.effective_message.reply_html(
            f"✅ 已设置路径对应：<code>{html.escape(rule[0])}</code> → {html.escape(rule[1])}\n\n{page_text}",
            reply_markup=page_kb,
        )
        return
    # name|url
    if "|" in text and re.search(r"https?://", text):
        name, url = [x.strip() for x in text.split("|", 1)]
        if re.match(r"^https?://", url):
            clean_url = url.rstrip("/")
            existing = [s for s in await store.list_subs(user_id, with_nodes=False) if s["url"].rstrip("/") == clean_url]
            if existing:
                sub = existing[0]
                if name:
                    sub = await store.update_sub(user_id, int(sub["id"]), name=name, name_locked=1) or sub
                sub = await refresh_sub(user_id, sub, rename=not bool(name))
                if sub.get("last_error"):
                    await update.effective_message.reply_text(f"⚠️ 订阅已存在，但本次更新失败，已保留旧数据：{sub['last_error']}", reply_markup=MAIN_KB)
                    return
                subs = await store.list_subs(user_id)
                idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == int(sub["id"])), 1)
                await update.effective_message.reply_html(
                    f"🔄 <b>订阅已存在，已为您自动更新！</b>\n\n#{idx} <b>{html.escape(sub['name'])}</b>\n节点数: {len(nodes_of(sub))}",
                    reply_markup=MAIN_KB,
                )
                return
            sub, error = await add_verified_subscription(user_id, name or await next_pls_name(user_id), url, name_locked=bool(name))
            if error:
                await update.effective_message.reply_text(f"❌ 未添加：{error}\n链接必须返回可解析的节点订阅。", reply_markup=MAIN_KB)
                return
            await update.effective_message.reply_html(
                f"✅ 已添加订阅 <b>{html.escape(sub['name'])}</b>\n节点: {len(nodes_of(sub))}",
                reply_markup=MAIN_KB,
            )
            return
    # subscription urls
    urls = re.findall(r"https?://\S+", text)
    if urls and not extract_share_links(text):
        added = []
        updated_list = []
        rejected = []
        existing_subs = await store.list_subs(user_id, with_nodes=False)
        existing_url_map = {s["url"].rstrip("/"): s for s in existing_subs}
        single_sub = None
        for url in urls:
            clean_url = url.rstrip("/")
            if clean_url in existing_url_map:
                old_sub = existing_url_map[clean_url]
                refreshed = await refresh_sub(user_id, old_sub, rename=True)
                if refreshed.get("last_error"):
                    rejected.append(f"{refreshed['name']}：更新失败，已保留旧数据（{refreshed['last_error']}）")
                else:
                    updated_list.append(f"{refreshed['name']} ({len(nodes_of(refreshed))} 节点)")
                    single_sub = refreshed
            else:
                name = await next_pls_name(user_id)
                sub, error = await add_verified_subscription(user_id, name, url)
                if error:
                    rejected.append(f"第 {urls.index(url) + 1} 条链接未添加：{error}")
                    continue
                existing_url_map[clean_url] = sub
                added.append(f"{sub['name']} ({len(nodes_of(sub))} 节点)")
                single_sub = sub
        # 2026-12-18：只发了一条订阅链接 → 直接回「节点订阅库」样式详情卡片（不发文字汇总）
        if len(urls) == 1 and single_sub is not None and not rejected:
            try:
                subs_now = await store.list_subs(user_id)
                idx_now = next((i for i, s in enumerate(subs_now, 1) if int(s["id"]) == int(single_sub["id"])), 1)
                nodes_now = await nodes_with_rules(user_id, single_sub)
                await update.effective_message.reply_html(
                    await detail_text_async(single_sub, idx_now, nodes_now),
                    reply_markup=detail_keyboard(int(single_sub["id"]), 0, len(nodes_now)),
                    disable_web_page_preview=True,
                )
                return
            except Exception:
                log.exception("single-link detail reply failed")
        msg_lines = []
        if added:
            msg_lines.append("✅ 已添加新增订阅:\n" + "\n".join(added))
        if updated_list:
            msg_lines.append("🔄 检测到重复订阅，已为您自动更新:\n" + "\n".join(updated_list))
        if rejected:
            msg_lines.append("❌ 未添加 / 更新失败：\n" + "\n".join(rejected[:10]))
        await update.effective_message.reply_text("\n\n".join(msg_lines), reply_markup=MAIN_KB)
        return
    # node share links
    links = extract_share_links(text)
    if links:
        added, dup = await add_nodes_to_collect(user_id, links)
        sub = await ensure_collect_sub(user_id)
        nodes = await collect_nodes(user_id)
        lines = [f"🧩 <b>{COLLECT_NAME}</b> 已更新"]
        lines.append(f"本次新增 {added} 条" + (f"，跳过重复 {dup} 条" if dup else ""))
        lines.append(f"合集现有 <b>{len(nodes)}</b> 个节点\n")
        _coll_token = await store.get_or_create_agg_token(user_id)
        lines.append(f"<b>Clash</b>\n<code>{html.escape(collect_url(_coll_token, 'clash'))}</code>\n")
        lines.append(f"<b>Base64</b>\n<code>{html.escape(collect_url(_coll_token, 'base64'))}</code>\n")
        lines.append("<i>此链接固定不变，以后新增节点自动包含。</i>")
        await update.effective_message.reply_html(
            "\n".join(lines), reply_markup=MAIN_KB, disable_web_page_preview=True
        )
        _ = sub
        return
    await update.effective_message.reply_text(
        "未识别内容。可发送订阅链接、节点链接，或点击帮助菜单。",
        reply_markup=MAIN_KB,
    )
async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    message = update.effective_message
    document = message.document
    filename = (document.file_name or "upload.txt").strip() or "upload.txt"
    suffix = _document_suffix(filename)
    if suffix not in ALLOWED_DOCUMENT_SUFFIXES:
        await message.reply_text("不支持的文件类型。请上传 .txt、.log、.yaml、.yml 或 .json 文件。", reply_markup=MAIN_KB)
        return
    if document.file_size and document.file_size > MAX_DOCUMENT_BYTES:
        await message.reply_text(f"文件过大，最大支持 {MAX_DOCUMENT_BYTES // 1024 // 1024} MB。", reply_markup=MAIN_KB)
        return
    status = await message.reply_text("正在读取文件…")
    try:
        telegram_file = await context.bot.get_file(document.file_id)
        raw = bytes(await telegram_file.download_as_bytearray())
        if len(raw) > MAX_DOCUMENT_BYTES:
            await status.edit_text("文件过大，下载后超过大小限制。")
            return
        text = _decode_document(raw)
    except Exception:
        log.exception("document download failed")
        await status.edit_text("文件读取失败，请稍后重试。")
        return
    # ── AI API 地址 + Key 自动识别（2026-12-26）─────────
    _ai_parsed = None
    _ai_results: list = []
    try:
        _ai_parsed = AI.parse_ai_input(text)
        if AI.has_ai_signal(_ai_parsed) and _ai_parsed.get("pairs"):
            _ai_results = await AI.run_ai_probe(_ai_parsed)
    except Exception:
        log.exception("ai probe on document failed")
        _ai_parsed = None
    if _ai_parsed is not None and AI.has_ai_signal(_ai_parsed):
        await _ai_deliver(update, context, _ai_parsed, _ai_results, placeholder=status)
        return
    user_id = update.effective_user.id
    parsed_nodes = parse_nodes_from_text(text)
    structured = bool(parsed_nodes and ("proxies:" in text or "outbounds" in text))
    created: list[tuple[str, int]] = []
    failures: list[str] = []
    skipped = 0
    temp_count = 0
    if structured:
        # JSON 订阅里的元信息（名称/流量/到期）优先于文件名
        json_meta = parse_json_meta(text) if text.lstrip().startswith("{") else {}
        name = (json_meta.get("title") or "").strip() or filename.rsplit("/", 1)[-1].rsplit(".", 1)[0][:64] or "导入配置"
        # 结构化配置去重：如果已有同名本地配置，直接更新其节点，避免重复创建
        existing_imported = [s for s in await store.list_subs(user_id, with_nodes=False) if s.get("name") == name and s.get("url", "").startswith("uploaded://")]
        if existing_imported:
            old_sub = existing_imported[0]
            fields: dict[str, Any] = {
                "nodes_json": json.dumps(parsed_nodes[:MAX_IMPORTED_NODES], ensure_ascii=False),
                "traffic_total": json_meta.get("traffic_total"),
                "traffic_used": json_meta.get("traffic_used"),
                "expire_at": json_meta.get("expire"),
                "hints_json": "", "last_error": None, "fail_streak": 0, "err_kind": None,
            }
            await store.update_sub(user_id, int(old_sub["id"]), **fields)
            created.append((f"{name} (已覆盖更新)", len(parsed_nodes[:MAX_IMPORTED_NODES])))
        else:
            local = await store.add_imported_sub(
                user_id, name, parsed_nodes[:MAX_IMPORTED_NODES],
                expire_at=json_meta.get("expire"),
                traffic_used=json_meta.get("traffic_used"),
                traffic_total=json_meta.get("traffic_total"),
            )
            created.append((str(local["name"]), len(parsed_nodes[:MAX_IMPORTED_NODES])))
    else:
        existing_url_norm = {sub["url"].rstrip("/"): sub for sub in await store.list_subs(user_id, with_nodes=False)}
        urls = _unique(value.rstrip(".,;:!?)]}>\"\'") for value in re.findall(r"https?://[^\s<>\"]+", text))
        for url in urls[:MAX_IMPORTED_SUBSCRIPTIONS]:
            clean_url = url.rstrip("/")
            if clean_url in existing_url_norm:
                old_sub = existing_url_norm[clean_url]
                try:
                    updated = await refresh_sub(user_id, old_sub, rename=True)
                    if updated.get("last_error"):
                        failures.append(f"{updated['name']}: 更新失败，保留旧数据（{updated['last_error']}）")
                    else:
                        created.append((f"{updated['name']} (已更新)", len(nodes_of(updated))))
                except Exception:
                    skipped += 1
                continue
            name = await next_pls_name(user_id)
            try:
                updated, error = await add_verified_subscription(user_id, name, url)
                if error:
                    failures.append(f"{name} 未添加: {error}")
                else:
                    created.append((str(updated.get("name") or name), len(nodes_of(updated))))
            except Exception as exc:
                failures.append(f"{name}: {exc}")
        links = _unique(extract_share_links(text))[:MAX_IMPORTED_NODES]
        added_n, _skipped_n = await add_nodes_to_collect(user_id, links)
        temp_count = added_n
        if added_n:
            await ensure_collect_sub(user_id)
    lines = [f"✅ 已处理文件：{html.escape(filename)}"]
    for name, count in created:
        lines.append(f"已添加：{html.escape(name)}（{count} 节点）")
    if temp_count:
        lines.append(f"已归入{COLLECT_NAME}：{temp_count} 条")
        lines.append(
            "合集链接（固定不变）：\n"
            f"<code>{html.escape(collect_url(await store.get_or_create_agg_token(user_id), 'clash'))}</code>"
        )
    if skipped:
        lines.append(f"已跳过重复订阅：{skipped} 条")
    if failures:
        lines.append("失败：" + "；".join(html.escape(item) for item in failures[:8]))
    if not created and not temp_count and not failures and not skipped:
        lines.append("未识别到订阅或节点内容。")
    await status.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
         InlineKeyboardButton("🏠 主菜单", callback_data="list:home")],
    ]), parse_mode=ParseMode.HTML)
async def _auth_notify_admins(context: ContextTypes.DEFAULT_TYPE, text: str, kb=None) -> None:
    for admin_id in sorted(ADMIN_IDS):
        try:
            await context.bot.send_message(
                chat_id=admin_id, text=text, parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                **({"reply_markup": kb} if kb else {}),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("通知管理员 %s 失败: %s", admin_id, exc)
async def _auth_notify_user(context: ContextTypes.DEFAULT_TYPE, uid: int, text: str) -> None:
    try:
        await context.bot.send_message(
            chat_id=uid, text=text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("通知用户 %s 失败: %s", uid, exc)
async def _auth_send_panel(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    pending = await store.auth_list("pending")
    approved = await store.auth_list("approved")
    await context.bot.send_message(
        chat_id=chat_id,
        text=AE.panel_text(pending, approved),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=AE.panel_markup(pending, approved),
    )
async def handle_auth_callback(
    q, context: ContextTypes.DEFAULT_TYPE, data: str, user_id: int
) -> None:
    """授权相关的内联回调。申请人（未授权）可点申请/刷新；审批仅管理员。"""
    parts = data.split(":")
    act = parts[1] if len(parts) > 1 else ""
    target = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    # ── 申请人自助（任何人）────────────────────────────────────────
    if act in ("req", "st"):
        if allowed(user_id):
            await __answer_cb(q, "你已经有使用权限了", show_alert=True)
            return
        fresh = False
        if act == "req":
            name, username = AE.display_name(update_user_of(q))
            try:
                fresh = await store.auth_request(user_id, name, username)
            except Exception as exc:  # noqa: BLE001
                log.warning("登记申请失败: %s", exc)
        rec = await store.auth_get(user_id)
        await __answer_cb(q, "申请已提交，请等待管理员处理" if fresh else ("申请已在队列中" if act == "req" else "状态已刷新"))
        with suppress(Exception):
            await q.edit_message_text(
                AE.gate_text(user_id, rec), parse_mode=ParseMode.HTML,
                reply_markup=AE.gate_markup(rec), disable_web_page_preview=True,
            )
        if fresh and rec:
            notice, kb = AE.request_notice(rec)
            await _auth_notify_admins(context, notice, kb)
        return
    # ── 以下仅管理员 ───────────────────────────────────────────────
    if not is_admin(user_id):
        await __answer_cb(q, "仅管理员可操作", show_alert=True)
        return
    if act in ("ok", "no") and target:
        rec = await store.auth_decide(target, act == "ok", user_id)
        if not rec:
            await __answer_cb(q, "该申请已处理过了", show_alert=True)
            return
        await reload_approved()
        if act == "ok":
            await _auth_notify_user(context, target, AE.approved_notice())
            await __answer_cb(q, "已批准")
        else:
            await _auth_notify_user(context, target, AE.rejected_notice())
            await __answer_cb(q, "已拒绝")
        pending = await store.auth_list("pending")
        approved = await store.auth_list("approved")
        with suppress(Exception):
            await q.edit_message_text(
                AE.panel_text(pending, approved), parse_mode=ParseMode.HTML,
                reply_markup=AE.panel_markup(pending, approved), disable_web_page_preview=True,
            )
        return
    if act == "rev" and target:
        ok = await store.auth_revoke(target)
        if not ok:
            await __answer_cb(q, "该用户不在授权列表", show_alert=True)
            return
        await reload_approved()
        await _auth_notify_user(context, target, AE.revoked_notice())
        await __answer_cb(q, "已收回授权")
        pending = await store.auth_list("pending")
        approved = await store.auth_list("approved")
        with suppress(Exception):
            await q.edit_message_text(
                AE.panel_text(pending, approved), parse_mode=ParseMode.HTML,
                reply_markup=AE.panel_markup(pending, approved), disable_web_page_preview=True,
            )
        return
    if act == "re":
        await __answer_cb(q, "已刷新")
        await _auth_send_panel(context, q.message.chat_id if q.message else user_id)
        return
    await __answer_cb(q, "未知操作", show_alert=True)
def update_user_of(q):
    """回调里拿申请人资料（tg 的 CallbackQuery.from_user）。"""
    return getattr(q, "from_user", None)
async def cmd_auth(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/auth —— 授权管理面板；/auth approve|revoke|deny <id> 命令行操作。"""
    user_id = update.effective_user.id if update.effective_user else 0
    args = context.args or []
    msg = update.effective_message
    if not is_admin(user_id):
        await msg.reply_html("🔒 <b>仅管理员可查看授权管理</b>")
        return
    if not args:
        pending = await store.auth_list("pending")
        approved = await store.auth_list("approved")
        await msg.reply_html(
            AE.panel_text(pending, approved),
            reply_markup=AE.panel_markup(pending, approved),
            disable_web_page_preview=True,
        )
        return
    sub = args[0].lower()
    target = int(args[1]) if len(args) > 1 and args[1].isdigit() else 0
    if not target:
        await msg.reply_html(
            "用法：<code>/auth</code> 面板 · <code>/auth approve &lt;id&gt;</code> · "
            "<code>/auth revoke &lt;id&gt;</code> · <code>/auth deny &lt;id&gt;</code>"
        )
        return
    if sub in ("approve", "ok"):
        rec = await store.auth_decide(target, True, user_id)
        if not rec:
            rec = {"user_id": target, "name": "用户", "username": ""}
        await reload_approved()
        await _auth_notify_user(context, target, AE.approved_notice())
        await msg.reply_html(f"✅ 已授权 <code>{target}</code>")
        return
    if sub in ("deny", "no", "reject"):
        await store.auth_decide(target, False, user_id)
        await _auth_notify_user(context, target, AE.rejected_notice())
        await msg.reply_html(f"🚫 已拒绝 <code>{target}</code>")
        return
    if sub in ("revoke", "rev"):
        ok = await store.auth_revoke(target)
        if not ok:
            await msg.reply_html("该用户不在授权列表。")
            return
        await reload_approved()
        await _auth_notify_user(context, target, AE.revoked_notice())
        await msg.reply_html(f"🚫 已收回 <code>{target}</code> 的授权")
        return
    await msg.reply_html("未知子命令，可用：approve / revoke / deny")
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """回调入口：先做参数容错，再交给具体分支。
    2026-10-25：很多分支用 `int(parts[N])` 裸解析 callback_data。
    畸形值（旧消息残留 / 手工构造 / 截断）会抛 ValueError，
    直接冒到 on_error，用户只看到「操作失败」而不明所以。
    这里统一捕获参数类异常，给明确提示。
    """
    try:
        return await _on_callback_impl(update, context)
    except (ValueError, IndexError, KeyError) as exc:
        _bad = getattr(getattr(update, "callback_query", None), "data", "") or ""
        log.warning("回调参数异常 [%s] %s: %s | data=%s",
                    err_code(exc), type(exc).__name__, exc, str(_bad)[:80])
        q = update.callback_query
        if q is not None:
            with suppress(Exception):
                await __answer_cb(q, "链接参数无效，请重新打开列表再试", show_alert=True)
        return
async def _on_callback_impl(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q:
        return
    data = q.data or ""
    user_id = update.effective_user.id if update.effective_user else 0
    # 2026-11-27：导航类回调一律取消等待中的输入。用户点「返回/列表/详情」后
    # 随手发的一句话，不该再被当成上一个面板要的流量/名称。
    if data == "list:home" or data.startswith(("list:page:", "sub:open:", "sub:back:", "sub:exit", "collect:home", "fmt:home")):
        clear_await(context.user_data)
    # ── 规则 / 更新 / 聚合（2026-11-27 切到 subs_admin）──
    if (data.startswith("rule:") or data.startswith("cnretest:")
            or data.startswith("upd:") or data.startswith("deadnodes:")
            or data.startswith("agg:")):
        if await SAD.handle(data, q, context, user_id, allowed):
            return
    # ── 开关面板：去广告 / anytls / 分流（2026-11-27 切到 subs_route）──
    if data.startswith("ad:") or data.startswith("anytls:") or data.startswith("route:"):
        if await SR.handle(data, q, context, user_id, allowed):
            return
    # ── 安全守卫 / 回收站（2026-11-27 切到 subs_guard）──
    if data.startswith("guard:") or data.startswith("recycle:"):
        if await SG.handle(data, q, context, user_id, allowed):
            return
    # ── 自动刷新面板快捷操作 ───────────────────────────────────────
    # 2026-11-27 模块化：auto:* 三个分支搬到 subs_auto.handle()
    if data.startswith("auto:"):
        if await SA.handle(data, q, context, user_id, allowed):
            return
    # ── 授权认证：申请人（尚未授权）也要能点「申请使用 / 刷新状态」，
    #    所以必须排在下面的白名单拦截之前 ──────────────────────────────────────
    if data.startswith("auth:"):
        await handle_auth_callback(q, context, data, user_id)
        return
    # ── 公开私密分享领取：任何人均可参与，不受管理员白名单拦截 ─────────────────────
    # 2026-11-27 模块化：share:* 回调搬到 subs_share.handle()
    if data.startswith("share:"):
        if await SS.handle(data, q, context, user_id, allowed):
            return
    # 管理员白名单拦截（其余管理指令如删除、刷新、导出必须经过授权）
    if await deny(update):
        return
    await __answer_cb(q)
    if data == "noop":
        return
    if data == "list:home":
        name = html.escape(update.effective_user.first_name or "用户")
        await q.message.reply_text(
            f"👋 你好，{name}！\n\n"
            "🤖 订阅管理机器人\n"
            "发送订阅链接，或发送文本 / 上传 .txt、.log、.yaml、.yml 文件，"
            "可进行订阅查询、节点解析、导出节点和短链生成。\n"
            "更多内容请查看帮助菜单。",
            reply_markup=MAIN_KB,
        )
        return
    if data == "list:jump":
        if context.user_data is not None:
            set_await(context.user_data, "list_jump")
        await q.message.reply_text("🔢 请输入要跳转的页码数字（如 2）。")
        return
    if data == "path:add":
        if context.user_data is not None:
            set_await(context.user_data, "path_add")
        await q.message.reply_text(PATH_ADD_PROMPT)
        return
    if data.startswith("path:delete:"):
        map_id = int(data.split(":")[-1])
        deleted = await store.delete_path_map(user_id, map_id)
        page_text, page_kb = await render_path_page(user_id)
        prefix = "✅ 已删除路径对应。\n\n" if deleted else "❌ 路径对应不存在。\n\n"
        with suppress(Exception):
            await q.edit_message_text(prefix + page_text, parse_mode=ParseMode.HTML, reply_markup=page_kb)
        return
    if data.startswith("deadnodes:"):
        kind = data.split(":")[1] if data.count(":") >= 1 else ""
        if kind in ("page", "export"):
            raw = await store.get_feature_setting(user_id, _deadnodes_key(user_id), "")
            if not raw:
                with suppress(Exception):
                    await __answer_cb(q, "清单已过期，请重新体检", show_alert=True)
                return
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                with suppress(Exception):
                    await __answer_cb(q, "清单已损坏，请重新体检", show_alert=True)
                return
            if kind == "export":
                body = _deadnodes_export_text(rec)
                doc = InputFile(body.encode("utf-8"), filename="dead_nodes.txt")
                with suppress(Exception):
                    await __answer_cb(q, "正在发送…")
                await context.bot.send_document(chat_id=user_id, document=doc)
                return
            try:
                page = int(data.split(":")[2])
            except (IndexError, ValueError):
                page = 0
            text, page, pages = _deadnodes_render(rec, page)
            with suppress(Exception):
                await __answer_cb(q)
                await q.edit_message_text(text, parse_mode=ParseMode.HTML,
                                          reply_markup=_deadnodes_kb(page, pages),
                                          disable_web_page_preview=True)
            return
        if kind == "rescan":
            subs = await store.list_subs(user_id, with_nodes=True)
            with suppress(Exception):
                await __answer_cb(q, "重新体检中…")
            await deadnodes_run(user_id, q.message, subs)
            return
        with suppress(Exception):
            await __answer_cb(q)
        return
    if data.startswith("sub:ping:"):
        sub_id = int(data.split(":")[-1])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await __answer_cb(q, "订阅不存在", show_alert=True)
            return
        nodes = await nodes_for_probe(user_id, sub)
        if not nodes:
            await __answer_cb(q, "没有可测试节点", show_alert=True)
            return
        await q.edit_message_text("📶 正在测试节点延迟，请稍候…")
        try:
            results = await run_latency_test(nodes)
            _remember_probe(sub, results)
            rows_kb = []
            if is_collect_sub(sub) and any(not r.ok for r in results):
                rows_kb.append([InlineKeyboardButton("🧹 清理死节点", callback_data="collect:clean")])
            rows_kb.append([InlineKeyboardButton("⬅️ 返回订阅", callback_data=f"sub:open:{sub_id}:0")])
            await q.edit_message_text(
                format_probe_report(results, mode=probe_mode()),
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows_kb),
                disable_web_page_preview=True,
            )
        except Exception as exc:
            await q.edit_message_text(f"测试失败：{html.escape(str(exc))}")
        return
    if data.startswith("sub:auto:"):
        sub_id = int(data.split(":")[-1])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await __answer_cb(q, "订阅不存在", show_alert=True)
            return
        refresh = await store.get_subscription_refresh(user_id, sub_id)
        enabled = bool(refresh and refresh.get("enabled"))
        interval = int(refresh.get("interval_minutes") or 60) if refresh else 60
        await store.set_subscription_refresh(
            user_id,
            sub_id,
            not enabled,
            interval,
            True,
        )
        await __answer_cb(q, "已开启自动刷新" if not enabled else "已关闭自动刷新")
        with suppress(Exception):
            await q.edit_message_text(
                f"🔄 <b>{html.escape(str(sub['name']))}</b>\n"
                f"自动刷新：{'已开启' if not enabled else '已关闭'}\n"
                f"间隔：{interval} 分钟",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ 返回订阅", callback_data=f"sub:open:{sub_id}:0")]]
                ),
            )
        return
    if data.startswith("sub:editurl:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await __answer_cb(q, "订阅不存在", show_alert=True)
            return
        if context.user_data is None:
            context.user_data = {}
        set_await(context.user_data, "sub_editurl")
        context.user_data["editurl_sub_id"] = sub_id
        context.user_data["editurl_page"] = page
        with suppress(Exception):
            await q.edit_message_text(
                f"🔄 <b>换链接：{html.escape(str(sub['name']))}</b>\n"
                "<i>粘贴新的订阅地址。当前链接、访问令牌、名称、手动流量/到期、"
                "规则和短链全部保留；新链接验证失败时原链接不动。</i>\n"
                "发送「取消」可退出。",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("❌ 取消", callback_data=f"sub:open:{sub_id}:{page}"),
                ]]),
                disable_web_page_preview=True,
            )
        await __answer_cb(q)
        return
    if data.startswith("sub:tokenask:"):
        # 按钮格式是 sub:tokenask:{sub_id}:{page}，尾域是页码不是 id；
        # 早前用 [-1] 取到的是 page，导致「重置令牌」永远提示订阅不存在。
        _tap = data.split(":")
        sub_id = int(_tap[2])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await __answer_cb(q, "订阅不存在", show_alert=True)
            return
        with suppress(Exception):
            await q.edit_message_text(
                f"🔑 确认重置「{html.escape(str(sub['name']))}」的访问令牌？\n"
                "<i>旧订阅链接会立即失效，需要重新导入客户端。</i>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ 确认重置",
                                callback_data=f"sub:token:{sub_id}",
                            ),
                            InlineKeyboardButton(
                                "❌ 取消",
                                callback_data=f"sub:open:{sub_id}:0",
                            ),
                        ]
                    ]
                ),
            )
        return
    if data.startswith("sub:token:"):
        sub_id = int(data.split(":")[-1])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await __answer_cb(q, "订阅不存在", show_alert=True)
            return
        await reset_subscription_token(q.message, user_id, sub)
        await __answer_cb(q, "令牌已重置")
        return
    if data == "list:updateall":
        subs = await store.list_subs(user_id)
        n = len(subs)
        if not n:
            await q.message.reply_text("暂无订阅可更新。", reply_markup=MAIN_KB)
            return
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ 立即更新", callback_data="upd:run"),
                InlineKeyboardButton("❌ 取消", callback_data="upd:cancel"),
            ],
            [InlineKeyboardButton("⏰ 自动刷新设置", callback_data="auto:openpanel")],
        ])
        await q.message.reply_text(
            f"您是否要更新 {n} 条订阅？\n<i>也可配置定时自动刷新（下方按钮）</i>",
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
        )
        return
    if data.startswith("sub:exittext:"):
        sid_raw = data.split(":")[-1]
        sid = int(sid_raw) if sid_raw.isdigit() else 0
        # 2026-11-27 P0-3：补归属校验（内联键盘可被转发，缓存键只有 sub_id）。
        if sid > 0:
            if not await store.get_sub(user_id, sid):
                await __answer_cb(q, "找不到这条订阅", show_alert=True)
                return
        else:
            _subs = await store.list_subs(user_id)
            if not any(str(x.get("url") or "").startswith("collect://") for x in _subs):
                await __answer_cb(q, "找不到合集", show_alert=True)
                return
        hit = _EXIT_CACHE.get(sid)
        if not hit:
            await __answer_cb(q, "探测结果已过期，请重新探测", show_alert=True)
            return
        await __answer_cb(q, "文本表格…")
        back = "collect:home" if sid == 0 else "sub:open:%d:0" % sid
        msgs = EP.exit_table_messages(hit["sub_name"], hit["data"], {"cachedAt": hit["at"]})
        for msg in msgs:
            kb = None
            if msg.get("last"):
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔄 重新探测", callback_data="sub:exit:%d:force" % sid)],
                    [InlineKeyboardButton("⬅️ 返回", callback_data=back)],
                ])
            with suppress(Exception):
                await context.bot.send_message(
                    chat_id=user_id, text=msg["text"], parse_mode=ParseMode.HTML,
                    reply_markup=kb, disable_web_page_preview=True)
        return
    if data.startswith("sub:exit:"):
        parts = data.split(":")
        sub_id = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        force = len(parts) > 3 and parts[3] == "force"
        await _cb_exit_probe(update, context, sub_id, force)
        return
    if data.startswith("fmt:"):
        parts = data.split(":")
        if data == "fmt:home" or data == "fmt:all":
            await __answer_cb(q, "打包中…" if data == "fmt:all" else "格式目录")
            text, kb = formats_catalog()
            with suppress(Exception):
                await q.edit_message_text(text, parse_mode=ParseMode.HTML,
                                          reply_markup=kb, disable_web_page_preview=True)
            if data == "fmt:all":
                fname, body = await build_format_bundle(user_id)
                if not body:
                    await __answer_cb(q, "合集为空，先加节点", show_alert=True)
                    return
                with suppress(Exception):
                    await context.bot.send_document(
                        chat_id=user_id,
                        document=io.BytesIO(body.encode("utf-8")),
                        filename=fname,
                        caption="📋 合集全部格式链接（贴进客户端即可导入）",
                    )
            return
        if "platform" in parts:
            platform = parts[parts.index("platform") + 1] if len(parts) > parts.index("platform") + 1 else ""
            text, kb = format_platform_picker(
                title="格式工厂 · 选择客户端", action="fmt", target_id="c",
                platform=platform, back_action="fmt:home",
            )
            with suppress(Exception):
                await q.edit_message_text(text, parse_mode=ParseMode.HTML,
                                          reply_markup=kb, disable_web_page_preview=True)
            return
        client = parts[-1] if len(parts) > 1 else ""
        await _send_collect_link(q, user_id, client,
                                 back_label="⬅️ 返回格式工厂", back_callback="fmt:home")
        return
    if data.startswith("collect:"):
        action = data.split(":", 2)[1]
        if action == "clear":
            n = await store.clear_temp(user_id)
            with suppress(Exception):
                await q.edit_message_text(
                    f"🗑 已清空{COLLECT_NAME}（{n} 条）。\n\n发送节点链接可重新加入。",
                    parse_mode=ParseMode.HTML,
                )
            return
        if action == "list":
            nodes = await collect_nodes(user_id)
            if not nodes:
                await __answer_cb(q, "合集为空", show_alert=True)
                return
            page_size = 30
            lines = [f"🧩 <b>{COLLECT_NAME}</b> — {len(nodes)} 个节点"]
            _chips = collect_region_chips(nodes)
            if _chips:
                lines.append(f"🌏 {_chips}")
            lines.append("")
            for i, n in enumerate(nodes[:page_size], start=1):
                typ = html.escape(str(n.get("type") or "?").upper())
                _raw_name = str(n.get("name") or "未命名")
                _flag = collect_node_flag(_raw_name)
                nm = html.escape(collect_node_label(_raw_name, 26))
                addr = html.escape(f"{n.get('server') or '?'}:{n.get('port') or '?'}")
                lines.append(f"{_flag} <code>{i:02d}</code> [{typ}] {nm} · {addr}")
            if len(nodes) > page_size:
                lines.append(f"\n<i>… 其余 {len(nodes) - page_size} 个已省略</i>")
            with suppress(Exception):
                await q.edit_message_text(
                    "\n".join(lines),
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("⬅️ 返回合集", callback_data="collect:home")],
                    ]),
                )
            return
        if action == "home":
            await cmd_collect(update, context)
            return
        if action == "probe":
            nodes = await collect_nodes(user_id)
            if not nodes:
                await __answer_cb(q, "合集为空", show_alert=True)
                return
            await __answer_cb(q, "开始延迟测试…")
            await q.edit_message_text(f"📶 正在测试合集 {len(nodes)} 个节点，请稍候…")
            sub = {"id": 0, "url": COLLECT_URL}
            try:
                results = await run_latency_test(nodes)
                _remember_probe(sub, results)
                rows_kb = []
                if any(not r.ok for r in results):
                    rows_kb.append([InlineKeyboardButton("🧹 清理死节点", callback_data="collect:clean")])
                rows_kb.append([InlineKeyboardButton("⬅️ 返回合集", callback_data="collect:home")])
                await q.edit_message_text(
                    format_probe_report(results, mode=probe_mode()),
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(rows_kb),
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                await q.edit_message_text(f"测试失败：{html.escape(str(exc))}")
            return
        if action == "clean":
            removed = await clean_collect_dead(user_id)
            if removed < 0:
                await __answer_cb(q, "延迟测试结果已过期，请重新测一次", show_alert=True)
                return
            if removed == 0:
                await __answer_cb(q, "没有匹配到可清理的死节点", show_alert=True)
                return
            remaining = await collect_nodes(user_id)
            await __answer_cb(q, f"已清理 {removed} 个死节点")
            with suppress(Exception):
                await q.edit_message_text(
                    f"🧹 <b>已清理 {removed} 个死节点</b>\n"
                    f"<i>合集剩 {len(remaining)} 个节点，链接不变。</i>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("⬅️ 返回合集", callback_data="collect:home")],
                    ]),
                    disable_web_page_preview=True,
                )
            return
        if action == "dedup":
            await __answer_cb(q, "去重中…")
            removed = await dedupe_collect(user_id)
            remaining = await collect_nodes(user_id)
            if removed == 0:
                with suppress(Exception):
                    await q.edit_message_text(
                        "✅ <b>没有发现重复节点</b>\n"
                        f"<i>合集共 {len(remaining)} 个有效节点。</i>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("⬅️ 返回合集", callback_data="collect:home")],
                        ]),
                    )
                return
            with suppress(Exception):
                await q.edit_message_text(
                    "🔄 <b>已刷新去重</b>\n"
                    f"<i>移除 {removed} 条重复 · 现共 {len(remaining)} 个节点。</i>\n"
                    "<i>合集链接不变，客户端无需换链接。</i>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("⬅️ 返回合集", callback_data="collect:home")],
                    ]),
                )
            return
        if action == "pick":
            text, kb = format_picker(
                title=f"{COLLECT_NAME} · 选择客户端",
                action="collect:fmt",
                target_id="x",
                back_action="collect:home",
            )
            await q.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return
        if action == "fmt":
            parts = data.split(":")
            platform = ""
            if "platform" in parts:
                idx = parts.index("platform")
                platform = parts[idx + 1] if len(parts) > idx + 1 else ""
            client = "" if platform else format_key(parts[-1] if parts else "")
            if platform:
                text, kb = format_platform_picker(
                    title=f"{COLLECT_NAME} · 选择客户端",
                    action="collect:fmt",
                    target_id="x",
                    platform=platform,
                    back_action="collect:pick",
                )
                with suppress(Exception):
                    await q.edit_message_text(
                        text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb,
                        disable_web_page_preview=True,
                    )
                return
            await _send_collect_link(q, user_id, client,
                                     back_label="⬅️ 返回合集", back_callback="collect:home")
            return
            # ── 以下为历史实现，已由 _send_collect_link() 取代 ──
            kind = normalize_format(client)
            nodes = await collect_nodes(user_id)
            if not nodes:
                await __answer_cb(q, "合集为空", show_alert=True)
                return
            size = len(render_nodes(nodes, kind)) if client != "smart" else 1
            title = format_label(client)
            if not size:
                await __answer_cb(q, f"{title} 无可用节点", show_alert=True)
                return
            # 合集取链：与其它入口一致，直接生成可复制的短链。
            # 之前这里给的是 /collect/<uid>/<kind> 明文长链，用户复制后
            # 还能用，但和其它入口行为不一致；统一走短链 + 复制按钮。
            _coll_token = await store.get_or_create_agg_token(user_id)
            target = collect_smart_url(_coll_token) if client == "smart" else collect_url(_coll_token, kind)
            code = await store.create_short(user_id, target)
            short = f"{PUBLIC_BASE_URL}/s/{code}"
            text = short_result_text(
                label=title,
                scope=COLLECT_NAME,
                subtitle=f"共 {len(nodes)} 个节点，新增节点后链接不变。",
                short=short,
                client=client,
                deeplink_name=COLLECT_NAME,
            )
            with suppress(Exception):
                await q.message.reply_html(
                    text,
                    reply_markup=short_result_markup(
                        short=short,
                        short_code=code,
                        back_label="⬅️ 返回合集",
                        back_callback="collect:home",
                    ),
                    disable_web_page_preview=True,
                )
            return
    if data.startswith("list:page:"):
        page = int(data.split(":")[-1])
        text, kb = await render_list(user_id, page)
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
        return
    if data.startswith("sub:open:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.edit_message_text("订阅不存在")
            return
        if is_collect_sub(sub):
            nodes = await collect_nodes(user_id)
        else:
            # 2026-10-30：无节点，或上次刷新是失败状态 → 打开详情就现场重读一次源站，
            # 读到即自愈（状态转正常、节点表换新），不用等手动刷新。同一订阅 60 秒只重读一次。
            if not nodes_of(sub) or sub.get("last_error"):
                if _detail_autoread_allowed(sub_id):
                    sub = await refresh_sub(user_id, sub, rename=True)
            nodes = await nodes_with_rules(user_id, sub)
        subs = await store.list_subs(user_id)
        idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == sub_id), sub_id)
        await q.edit_message_text(
            await detail_text_async(sub, idx, nodes),
            parse_mode=ParseMode.HTML,
            reply_markup=detail_keyboard(sub_id, page, len(nodes)),
            disable_web_page_preview=True,
        )
        return
    if data.startswith("sub:vn:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        list_page = int(parts[3]) if len(parts) > 3 else 0
        node_page = int(parts[4]) if len(parts) > 4 else 0
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.edit_message_text("订阅不存在")
            return
        nodes = await collect_nodes(user_id) if is_collect_sub(sub) else nodes_of(sub)
        if not nodes:
            await __answer_cb(q, "该订阅当前未解析到节点", show_alert=True)
            return
        node_page_size = 10
        total_pages = max(1, (len(nodes) + node_page_size - 1) // node_page_size)
        node_page = max(0, min(node_page, total_pages - 1))
        start_idx = node_page * node_page_size
        chunk_nodes = nodes[start_idx : start_idx + node_page_size]
        lines = [
            f"📡 <b>节点浏览：{html.escape(sub['name'])}</b>",
            f"<i>共 {len(nodes)} 个节点 ｜ 第 {node_page + 1}/{total_pages} 页</i>\n",
        ]
        for i, n in enumerate(chunk_nodes, start=start_idx + 1):
            n_type = html.escape(str(n.get("type") or "node")).upper()
            n_name = html.escape(str(n.get("name") or "未命名"))
            lines.append(f"<code>#{i:02d}</code> [{n_type}] <b>{n_name}</b>")
        nav_row: list[InlineKeyboardButton] = []
        if node_page > 0:
            nav_row.append(InlineKeyboardButton("⬅️ 上页", callback_data=f"sub:vn:{sub_id}:{list_page}:{node_page - 1}"))
        nav_row.append(InlineKeyboardButton(f"📄 {node_page + 1}/{total_pages}", callback_data="noop"))
        if node_page + 1 < total_pages:
            nav_row.append(InlineKeyboardButton("下页 ➡️", callback_data=f"sub:vn:{sub_id}:{list_page}:{node_page + 1}"))
        kb_rows = []
        if total_pages > 1:
            kb_rows.append(nav_row)
        kb_rows.append([
            InlineKeyboardButton("⬅️ 返回订阅详情", callback_data=f"sub:open:{sub_id}:{list_page}")
        ])
        await q.edit_message_text(
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(kb_rows),
            disable_web_page_preview=True,
        )
        return
    if data.startswith("sub:back:"):
        page = int(data.split(":")[-1])
        text, kb = await render_list(user_id, page)
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
        return
    if data.startswith("sub:fmt:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.message.reply_text("订阅不存在")
            return
        text, kb = format_picker(
            title=f"{sub['name']} · 本条订阅取链",
            action="sub:pick",
            target_id=sub_id,
            back_action=f"sub:open:{sub_id}:0",
        )
        await q.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        return
    if data.startswith("sub:pick:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        platform = ""
        if "platform" in parts:
            idx = parts.index("platform")
            platform = parts[idx + 1] if len(parts) > idx + 1 else ""
        client = "" if platform else format_key(parts[3] if len(parts) > 3 else "")
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.message.reply_text("订阅不存在")
            return
        if platform:
            text, kb = format_platform_picker(
                title=f"{sub['name']} · 本条订阅取链",
                action="sub:pick",
                target_id=sub_id,
                platform=platform,
                back_action=f"sub:fmt:{sub_id}",
            )
            await q.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return
        kind = normalize_format(client)
        if not is_collect_sub(sub) and not nodes_of(sub):
            sub = await refresh_sub(user_id, sub, rename=True)
        title = format_label(client)
        # 单条订阅取链：只输出当前订阅的节点，不能混入同账号其它订阅。
        # 聚合订阅保留在「📦 聚合订阅」入口（cmd_export），两边互不替代。
        target = sub_smart_url(sub["token"]) if client == "smart" else sub_token_url(sub["token"], kind)
        sub_name = str(sub.get("name") or "订阅")
        sub_nodes = await nodes_for_probe(user_id, sub)
        if not sub_nodes:
            await q.message.reply_html(
                f"⚠️ <b>{html.escape(sub_name)} 暂无节点</b>\n"
                "<i>请先刷新订阅，或检查源站是否可用。</i>"
            )
            return
        node_count = len(sub_nodes)
        if node_count <= FORMAT_PRECHECK_LIMIT:
            try:
                size = len(render_nodes(sub_nodes, kind))
            except Exception as exc:  # noqa: BLE001
                log.warning("sub format precheck failed (%s): %s", kind, exc)
                size = 0
            if not size:
                await q.message.reply_html(
                    f"⚠️ <b>{html.escape(title)}</b> 对该订阅没有可输出的节点\n"
                    "<i>节点协议不被此格式支持，可改用其它格式。</i>"
                )
                return
        code = await store.create_short(user_id, target)
        short = f"{PUBLIC_BASE_URL}/s/{code}"
        text = short_result_text(
            label=title,
            scope="本条订阅",
            subtitle=(
                f"{sub_name} · 共 {node_count} 个节点，"
                "链接即所选客户端的订阅地址，可直接粘贴导入（只含本条订阅）。"
            ),
            short=short,
            client=client,
            deeplink_name=sub_name,
        )
        await q.message.reply_html(
            text,
            reply_markup=short_result_markup(
                short=short,
                short_code=code,
                back_label="⬅️ 返回订阅",
                back_callback=f"sub:open:{sub_id}:0",
            ),
            disable_web_page_preview=True,
        )
        return
    if data.startswith("sub:refresh:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.edit_message_text("订阅不存在")
            return
        if is_collect_sub(sub):
            await __answer_cb(q, "合集无需刷新（节点直接存本地）", show_alert=True)
            return
        # 2026-11-25：refresh_sub 真去抓源站，最长 25s。先应答，
        # 否则 Telegram 会一直转圈，用户以为按钮没生效。
        await _answer_quiet(q, "🔄 正在刷新并测延迟…")
        sub = await refresh_sub(user_id, sub, rename=True)
        nodes = await nodes_with_rules(user_id, sub)
        # 2026-11-28：刷新成功就顺手抽样测延迟（国内目标真实出网），结论写进详情正文；
        # 探测失败只记日志 —— 刷新本身的结果照常显示。
        extra = ""
        if nodes and not sub.get("last_error"):
            try:
                results = await run_latency_test(nodes[:LAT_REFRESH_SAMPLE])
                extra = latency_summary_line(results)
            except Exception as exc:  # noqa: BLE001
                log.warning("刷新后延迟测试失败（不影响刷新结果）: %s", exc)
        # find display index
        subs = await store.list_subs(user_id)
        idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == sub_id), sub_id)
        # 2026-10-30：刷新后数据没变化时，同一条消息的编辑会被 Telegram 拒绝
        # （BadRequest: Message is not modified），旧代码让它冒到 on_error，
        # 用户就收到一条「⚠️ 操作失败」。这里按结果给出准确提示。
        try:
            await q.edit_message_text(
                await detail_text_async(sub, idx, nodes, extra=extra),
                parse_mode=ParseMode.HTML,
                reply_markup=detail_keyboard(sub_id, page, len(nodes)),
                disable_web_page_preview=True,
            )
        except Exception as exc:  # noqa: BLE001
            if not _is_not_modified(exc):
                raise
            failed = sub.get("last_error")
            if failed:
                await _answer_quiet(q, f"刷新失败：{str(failed)[:60]}", show_alert=True)
            else:
                await _answer_quiet(q, "已刷新 · 内容无变化")
            return
        await _answer_quiet(q, "已刷新 · 已测延迟" if extra else "已刷新")
        return
    if data.startswith("sub:rename:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.edit_message_text("订阅不存在")
            return
        if context.user_data is not None:
            set_await(context.user_data, "sub_rename")
            context.user_data["rename_sub_id"] = sub_id
            context.user_data["rename_page"] = page
        await q.message.reply_text(
            f"✏️ 请发送订阅「<b>{html.escape(sub['name'])}</b>」的新名称：\n<i>（输入 取消 可退出）</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KB,
        )
        return
    if data.startswith("sub:setflow:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.edit_message_text("订阅不存在")
            return
        cur = _manual_flow_desc(sub)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("♾ 不限流量", callback_data=f"sub:mflow:{sub_id}:unlimited:{page}")],
            [InlineKeyboardButton("🚫 清除手动值（用源站数据）", callback_data=f"sub:mflow:{sub_id}:clear:{page}")],
            [InlineKeyboardButton("⬅️ 返回", callback_data=f"sub:open:{sub_id}:{page}")],
        ])
        await q.message.reply_html(
            f"✍️ <b>设置流量</b>「{html.escape(sub['name'])}」\n\n"
            f"当前: {html.escape(cur)}\n\n"
            "请直接发送总量，例如：\n"
            "<code>500GB</code> / <code>1.5TB</code> / <code>2T</code>\n"
            "也可发送 <code>已用 100GB</code> 一并设定已用量\n\n"
            "<i>手动设定后不会被刷新覆盖；输入 取消 可退出</i>",
            reply_markup=kb,
        )
        if context.user_data is not None:
            set_await(context.user_data, "sub_setflow")
            context.user_data["setflow_sub_id"] = sub_id
            context.user_data["setflow_page"] = page
        return
    if data.startswith("sub:mflow:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        action = parts[3]
        page = int(parts[4]) if len(parts) > 4 else 0
        if action == "unlimited":
            await store.update_sub(user_id, sub_id, manual_total=MANUAL_UNLIMITED, manual_used=0.0)
        elif action == "clear":
            await store.update_sub(user_id, sub_id, manual_total=None, manual_used=None)
        if context.user_data is not None:
            context.user_data.pop("await", None)
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.edit_message_text("订阅不存在")
            return
        nodes = await nodes_with_rules(user_id, sub)
        subs = await store.list_subs(user_id)
        idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == sub_id), sub_id)
        await q.edit_message_text(
            await detail_text_async(sub, idx, nodes),
            parse_mode=ParseMode.HTML,
            reply_markup=detail_keyboard(sub_id, page, len(nodes)),
            disable_web_page_preview=True,
        )
        return
    if data.startswith("sub:setexp:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.edit_message_text("订阅不存在")
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("♾ 不限时间", callback_data=f"sub:mexp:{sub_id}:unlimited:{page}")],
            [InlineKeyboardButton("🚫 清除手动值（用源站数据）", callback_data=f"sub:mexp:{sub_id}:clear:{page}")],
            [InlineKeyboardButton("⬅️ 返回", callback_data=f"sub:open:{sub_id}:{page}")],
        ])
        await q.message.reply_html(
            f"📅 <b>设置到期时间</b>「{html.escape(sub['name'])}」\n\n"
            f"当前: {html.escape(expire_line(sub))}\n\n"
            "请发送日期，例如：\n"
            "<code>2027-01-01</code> / <code>2027/1/1</code>\n"
            "也可发送天数，例如 <code>30天</code>（从现在起算）\n\n"
            "<i>手动设定后不会被刷新覆盖；输入 取消 可退出</i>",
            reply_markup=kb,
        )
        if context.user_data is not None:
            set_await(context.user_data, "sub_setexp")
            context.user_data["setexp_sub_id"] = sub_id
            context.user_data["setexp_page"] = page
        return
    if data.startswith("sub:mexp:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        action = parts[3]
        page = int(parts[4]) if len(parts) > 4 else 0
        if action == "unlimited":
            await store.update_sub(user_id, sub_id, manual_expire=-1)
        elif action == "clear":
            await store.update_sub(user_id, sub_id, manual_expire=None)
        if context.user_data is not None:
            context.user_data.pop("await", None)
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.edit_message_text("订阅不存在")
            return
        nodes = await nodes_with_rules(user_id, sub)
        subs = await store.list_subs(user_id)
        idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == sub_id), sub_id)
        await q.edit_message_text(
            await detail_text_async(sub, idx, nodes),
            parse_mode=ParseMode.HTML,
            reply_markup=detail_keyboard(sub_id, page, len(nodes)),
            disable_web_page_preview=True,
        )
        return
    if data.startswith("sub:delask:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.edit_message_text("订阅不存在")
            return
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ 确认删除", callback_data=f"sub:del:{sub_id}:{page}"),
                InlineKeyboardButton("❌ 取消", callback_data=f"sub:back:{page}"),
            ]
        ])
        await q.edit_message_text(
            f"确认删除订阅「{html.escape(sub['name'])}」？\n删除后 30 天内可在回收站恢复。",
            reply_markup=keyboard,
        )
        return
    if data.startswith("sub:del:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
        result = await store.delete_sub(user_id, sub_id)
        text, kb = await render_list(user_id, page)
        prefix = "❌ 删除失败\n\n" if not result else f"✅ 已删除「{html.escape(result['name'])}」"
        if result and result.get("purged_links"):
            prefix += f"（同时清理 {result['purged_links']} 条失效短链）"
        if result:
            prefix += "\n\n"
        await q.edit_message_text(prefix + text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
        return
    if data.startswith("sub:short:"):
        sub_id = int(data.split(":")[-1])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.message.reply_text("订阅不存在")
            return
        text, kb = format_picker(
            title=f"{sub['name']} · 本条订阅短链",
            action="sub:shortpick",
            target_id=sub_id,
            back_action=f"sub:open:{sub_id}:0",
        )
        await q.message.reply_html(text, reply_markup=kb, disable_web_page_preview=True)
        return
    if data.startswith("sub:shortpick:"):
        parts = data.split(":")
        sub_id = int(parts[2])
        platform = ""
        if "platform" in parts:
            idx = parts.index("platform")
            platform = parts[idx + 1] if len(parts) > idx + 1 else ""
        client = "" if platform else format_key(parts[3] if len(parts) > 3 else "")
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.message.reply_text("订阅不存在")
            return
        if platform:
            text, kb = format_platform_picker(
                title=f"{sub['name']} · 本条订阅短链",
                action="sub:shortpick",
                target_id=sub_id,
                platform=platform,
                back_action=f"sub:short:{sub_id}",
            )
            await q.message.reply_html(
                text,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return
        kind = normalize_format(client)
        target = sub_smart_url(sub["token"]) if client == "smart" else sub_token_url(sub["token"], kind)
        code = await store.create_short(user_id, target)
        short = f"{PUBLIC_BASE_URL}/s/{code}"
        label = format_label(client)
        sub_name = str(sub.get("name") or "订阅")
        text = short_result_text(
            label=label,
            scope="本条订阅",
            subtitle=(
                f"{sub_name} · 链接只代理本条订阅，可直接粘贴导入客户端；"
                "聚合订阅请用「📦 聚合订阅」入口。"
            ),
            short=short,
            client=client,
            deeplink_name=sub_name,
        )
        await q.message.reply_html(
            text,
            reply_markup=short_result_markup(
                short=short,
                short_code=code,
                back_label="⬅️ 返回订阅",
                back_callback=f"sub:open:{sub_id}:0",
            ),
            disable_web_page_preview=True,
        )
        return
    if data.startswith("sub:nodes:"):
        sub_id = int(data.split(":")[-1])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.message.reply_text("订阅不存在")
            return
        maps = {m["node_name"]: m["remark"] for m in await store.list_path_maps(user_id)}
        nodes = await nodes_for_probe(user_id, sub)
        nodes = apply_path_maps(nodes, maps)
        links = to_share_links(nodes)
        if not links:
            await q.message.reply_text("没有可导出的分享链接（可能来自 YAML 订阅）。")
            return
        content = "\n".join(links)
        doc = InputFile(content.encode("utf-8"), filename="Base64.txt")
        await q.message.reply_document(document=doc, caption="📦 节点导出完成")
        return
def _capped(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Never materialise more nodes than a client can actually use."""
    return nodes[:MAX_NODES_PER_SUB] if len(nodes) > MAX_NODES_PER_SUB else nodes
async def ad_mode_of(user_id: int) -> str:
    """用户的去广告模式：off / lite / full。
    **默认开启精简版**（未设置过的用户走 lite）：
      - 只拦国内广告域名，体积小、误拦率低
      - 规则集拉取失败是软失败，客户端照常启动
      - 已显式设过 off 的仍保持 off（这里只决定「从未设置」时的默认值）
    """
    try:
        # get_feature_setting 在未设置时返回空串（不是 None）
        value = await store.get_feature_setting(user_id, "adblock")
    except Exception:  # noqa: BLE001
        return "lite"
    if not value:
        return "lite"
    return value if value in ("lite", "full") else "off"
def apply_ad(body: str, kind: str, mode: str) -> str:
    """在渲染结果上追加去广告规则（后处理，不改动原渲染逻辑）。"""
    if mode == "off" or not body:
        return body
    try:
        out = AB.inject_ad_rules(body, kind, mode)
    except Exception as exc:  # noqa: BLE001
        log.warning("inject ad rules failed (%s/%s): %s", kind, mode, exc)
        return body
    # 补充源 anti-AD（与 217heidai 互补，并集覆盖率更高）
    try:
        out = AB.inject_anti_ad(out, kind, mode)
    except Exception as exc:  # noqa: BLE001
        log.warning("inject anti-AD failed (%s/%s): %s", kind, mode, exc)
    return out
async def route_mode_of(user_id: int) -> str:
    """用户的分流开关：on / off。
    **默认开启**（未设置过的用户走 on）：
      - 规则集拉取失败是软失败，客户端照常启动，只是该条规则不生效
      - 已显式设过 off 的仍保持 off（这里只决定「从未设置」时的默认值）
    """
    try:
        # get_feature_setting 在未设置时返回空串（不是 None）
        value = await store.get_feature_setting(user_id, "routing")
    except Exception:  # noqa: BLE001
        return "on"
    if not value:
        return "on"
    return value if value == "on" else "off"
async def anytls_mode_of(user_id: int) -> str:
    """anytls 节点处理开关：keep / hide。
    **默认保留**（keep）：内核够新的用户不需要关心。
    anytls 需要 sing-box 1.12+ / 较新 mihomo；旧内核见到该类型会直接
    拒绝加载整份配置，所以老客户端用户应设为 hide。
    """
    try:
        value = await store.get_feature_setting(user_id, "anytls")
    except Exception:  # noqa: BLE001
        return "keep"
    return "hide" if value == "hide" else "keep"
def apply_route(body: str, kind: str, mode: str) -> str:
    """在渲染结果上追加分流规则（后处理，与去广告串联）。"""
    if mode != "on" or not body:
        return body
    try:
        return RT.inject_route_rules(body, kind, mode)
    except Exception as exc:  # noqa: BLE001
        log.warning("inject route rules failed (%s/%s): %s", kind, mode, exc)
        return body
def filter_anytls(nodes: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    """按用户设置决定是否剔除 anytls 节点。
    anytls 是较新的协议，需要 sing-box 1.12+ / mihomo 较新版本才支持；
    旧内核遇到 `type: anytls` 会直接报 "unknown outbound type" 并拒绝加载
    **整份配置**（不是跳过该节点）—— 一个节点拖垮整条订阅。
    mode:
      "hide" —— 剔除 anytls（旧内核用户选这个）
      "keep" —— 保留（默认，内核够新）
    """
    if mode == "hide":
        return [n for n in nodes if str(n.get("type") or "").lower() != "anytls"]
    return nodes
def ensure_self_direct(body: str, kind: str) -> str:
    """给配置类输出注入「订阅域名直连」规则（独立于分流/去广告开关）。
    客户端开着 fake-ip/TUN 且无本域名直连例外时，会把订阅域名本身也走代理，
    代理节点不稳则订阅根本拉不下来（用户实测：短链打不开/聚合导入失败）。
    DOMAIN-SUFFIX 后缀匹配，一条覆盖 haohannb.cc.cd 全部子域。
    """
    if not body:
        return body
    try:
        from urllib.parse import urlparse as _up
        host = _up(PUBLIC_BASE_URL).hostname or ""
    except Exception:  # noqa: BLE001
        return body
    if not host:
        return body
    k = (kind or "").lower()
    try:
        # Clash 系 / Egern（YAML）
        if k in ("clash", "clashmeta", "mihomo", "stash", "clash-meta",
                 "clashverge", "clash-verge", "egern") or body.lstrip().startswith(("mixed-port", "port:", "proxies:")):
            data = yaml_load(body)
            if isinstance(data, dict) and isinstance(data.get("rules"), list):
                line = f"DOMAIN-SUFFIX,{host},DIRECT"
                if line not in data["rules"]:
                    data["rules"] = [line] + [r for r in data["rules"] if r != line]
                    # 2026-10-25：hardened dump，防止 proxies 里 Reality short-id 被当 float
                    from convert import yaml_dump_hardened
                    return yaml_dump_hardened(data)
            return body
        # sing-box（JSON）
        if k in ("singbox", "sing-box", "json") or body.lstrip().startswith("{"):
            import json as _json
            data = _json.loads(body)
            if isinstance(data, dict):
                route = data.setdefault("route", {})
                rules = route.setdefault("rules", [])
                rule = {"domain_suffix": [host], "outbound": "direct"}
                if not any(isinstance(r, dict) and r.get("domain_suffix") == [host] for r in rules):
                    route["rules"] = [rule] + list(rules)
                    return _json.dumps(data, ensure_ascii=False, indent=2)
            return body
        # Surge / Loon / QX（段落式）
        if k in ("surge", "loon", "surfboard", "surgemac", "qx", "quantumult", "quantumultx"):
            seg = "[Rule]" if k != "qx" and k != "quantumult" and k != "quantumultx" else "[filter_local]"
            line = f"DOMAIN-SUFFIX,{host},DIRECT"
            if seg in body and line not in body:
                return body.replace(seg + "\n", seg + "\n" + line + "\n", 1)
            return body
    except Exception:  # noqa: BLE001
        return body
    return body
# ---------------------------------------------------------------------------
# 2026-11-22：Sub-Store 引擎渲染层（py 端接入 127.0.0.1:8789）
# ---------------------------------------------------------------------------
# 之前 py bot 完全用 convert.py 本地渲染，Sub-Store 引擎升级（新字段如
# xhttp/ech-config/Snell v6）不会自动生效。现在对引擎支持的 5 个目标格式
# （clash/surge/loon/qx/surfboard）优先走引擎：节点→URI 列表→POST 临时
# sub→GET /download/sub/<name>/<target>→DELETE 清理。任何异常（引擎不可用/
# 超时/非 200）返回 None，调用点降级回本地 render_nodes()，行为与历史版本
# 完全一致——引擎只是增强，不引入单点故障。
# singbox 保留本地渲染（py 端 to_singbox 组装完整 dns/inbounds/route，
# 引擎裸 outbounds 反而不如本地）；uri/base64/shadowrocket 本地更快；
# egern 引擎输出与 py 后处理链对不齐，保留本地。
_ENGINE_TARGETS = {
    "clash": "ClashMeta",
    "surge": "Surge",
    "loon": "Loon",
    "qx": "QX",
    "surfboard": "Surge",
}
_ENGINE_UA = "clash-verge/1.6.6"
_ENGINE_TMP_PREFIX = "__pyengine"
def _engine_temp_name(kind: str) -> str:
    # Sub-Store sub name 只允许字母/数字/-_，时间戳保证并发不撞名
    return f"{_ENGINE_TMP_PREFIX}{int(time.time()*1000)}{kind}"[:48]
def _clash_proxy_count(body: str) -> int:
    """Count entries in the `proxies:` section of a Clash YAML body.

    2026-12-26: Sub-Store 的 ClashMeta 输出会静默丢掉它不认的节点
    （anytls + reality-opts），正文条数少于节点数 -> 渲染后按正文实数校验，
    少了就返回 None 让调用方回退本地 to_clash（本地渲染保留 anytls）。
    """
    n = 0
    in_proxies = False
    for ln in body.splitlines():
        s = ln.strip()
        if not in_proxies:
            if s == "proxies:" or s.startswith("proxies: "):
                in_proxies = True
            continue
        if not s or s.startswith("#"):
            continue
        if not ln[:1].isspace() and not s.startswith("-"):
            break
        indent = len(ln) - len(ln.lstrip())
        if indent <= 2 and (s.startswith("- {") or s.startswith("- name:") or s.startswith("- type:")):
            n += 1
    return n


async def render_via_engine(nodes: list[dict[str, Any]], kind: str, self_url: str = "") -> str | None:
    """Try to render `nodes` with the local Sub-Store engine.
    Returns the rendered body on success, or None when the engine is
    disabled / unreachable / failed / timed out (caller falls back to the
    local renderers, which are always available).
    """
    if not SUBSTORE_ENGINE_FMT:
        return None
    k = normalize_format(kind)
    target = _ENGINE_TARGETS.get(k)
    if not target or not nodes:
        return None
    uris = to_share_links(_capped(nodes))
    uris = [u for u in uris if isinstance(u, str) and u.strip()]
    if not uris:
        return None
    tmp = _engine_temp_name(k)
    url = SUBSTORE_ENGINE_URL
    timeout = aiohttp.ClientTimeout(total=SUBSTORE_ENGINE_TIMEOUT)
    try:
        async with shared_session_ctx() as sess:
            # 1) 注册临时 local sub（node 端 convertViaSource 同款契约）
            async with sess.post(
                f"{url}/api/subs",
                json={"name": tmp, "source": "local", "content": uris},
                headers={"user-agent": _ENGINE_UA},
                timeout=timeout,
            ) as resp:
                if resp.status not in (200, 201):
                    log.info("engine: create %s -> %s, fallback local", tmp, resp.status)
                    return None
            try:
                # 2) 引擎渲染下载。路径与 node 端 bot.mjs:3248 同款：
                #    /download/<name>/<target>（不是 /download/sub/...，后者 404）；
                #    老 Clash target 会滤掉 hysteria2/vless 等新协议，所以用 ClashMeta。
                async with sess.get(
                    f"{url}/download/{quote(tmp, safe='')}/{quote(target, safe='')}",
                    headers={"user-agent": _ENGINE_UA},
                    timeout=timeout,
                ) as resp:
                    if resp.status != 200:
                        log.info("engine: download %s/%s -> %s, fallback local", tmp, target, resp.status)
                        return None
                    body = await resp.text(errors="replace")
                    if not body or not body.strip():
                        return None
                    if k == "clash":
                        _cnt = _clash_proxy_count(body)
                        if _cnt != len(uris):
                            log.warning(
                                "engine: clash proxy count mismatch (engine=%d uris=%d), fallback local render",
                                _cnt, len(uris),
                            )
                            return None
            finally:
                # 3) finally 必删临时 sub，防 /api/subs 堆积（删除失败只打日志）
                with suppress(Exception):
                    async with sess.delete(
                        f"{url}/api/sub/{quote(tmp, safe='')}",
                        headers={"user-agent": _ENGINE_UA},
                        timeout=timeout,
                    ) as dresp:
                        if dresp.status not in (200, 204, 404):
                            log.warning("engine: cleanup %s -> %s", tmp, dresp.status)
        log.info("engine: hit kind=%s target=%s nodes=%d bytes=%d", k, target, len(uris), len(body))
        return body
    except Exception as exc:  # noqa: BLE001
        log.info("engine: unavailable (%s), fallback local render", str(exc)[:120])
        return None
def render_nodes(nodes: list[dict[str, Any]], kind: str, self_url: str = "") -> str:
    """Map a format name to its renderer (single source of truth)."""
    nodes = _capped(nodes)
    # Older rows may still contain the provider's private `x365` label.  It is
    # wire-compatible with VLESS, and Clash-family renderers tolerate it, but
    # URI/Base64/Egern renderers do not.  Normalize at the common render entry
    # so existing DB rows work without rewriting or re-importing subscriptions.
    normalized: list[dict[str, Any]] = []
    for node in nodes:
        if isinstance(node, dict) and str(node.get("type") or "").lower() == "x365":
            item = dict(node)
            item["type"] = "vless"
            normalized.append(item)
        else:
            normalized.append(node)
    nodes = normalized
    kind = normalize_format(kind)
    # base64 类：直接输出原始分享链接（保留源站原样）。
    # ⚠️ 小火箭（Shadowrocket）要的就是「base64 包装的 URI 列表」——
    #    Sub-Store 的 "Shadowrocket" 输出是 Clash YAML，小火箭根本导入不了。
    #    此前漏登记，shadowrocket 掉进 to_clash() 兜底 → 导入后 0 节点。
    #    放在 sanitize 之前与 base64 同一条路径，保证两种格式输出一致。
    # 2026-10-25：URI 是「明文未编码节点链接」，与 base64 不同。
    # 之前 FORMAT_ALIASES 把 uri 映到 base64，选「URI 列表」拿到的是 base64，
    # 粘到脚本里用不了（node 端同病，两边一起修）。
    if kind == "uri":
        return "\n".join(to_share_links(nodes))
    if kind in ("base64", "v2ray", "mixed",
                "shadowrocket", "sr", "rocket", "小火箭", "火箭"):
        return to_base64_sub(nodes)
    # 转换类格式（clash/singbox/surge/qx）必须先把畸形节点修掉：
    # server/port 缺失会让客户端拒绝加载整份配置，或生成一行空节点。
    # base64 直接输出原始链接，无需此步（保留源站原样）。
    nodes = sanitize_nodes(nodes)
    # ⚠️ 名称唯一化前置到各非 base64 渲染器之前：
    #    sing-box 对重复 outbound tag 直接 FATAL 拒绝整份配置
    #    （实测 duplicate outbound/endpoint tag）；Surge/QX/Egern 同名
    #    节点产生歧义条目。to_clash 内部虽有一次兜底，singbox/surge/
    #    qx/egern 此前没有 —— 「同名不同节点」会让客户端整份配置加载失败。
    nodes = dedup_names(nodes)
    if kind in ("singbox", "sing-box"):
        return ensure_self_direct(to_singbox(nodes), kind)
    # ⚠️ Surge 族（surge/loon/surfboard/surgemac）共用同一分段结构；
    #    此前 loon/surfboard 会掉进下面的 to_clash() 兜底，产出 Clash YAML，
    #    而这两个客户端根本不吃 YAML —— 导入后 0 节点。
    if kind in ("surge", "loon", "surfboard", "surgemac"):
        # 仅 Surfboard 需要托管配置头（靠它长按更新）
        return ensure_self_direct(to_surge(nodes, self_url if kind == "surfboard" else ""), kind)
    if kind in ("qx", "quantumult", "quantumultx"):
        return ensure_self_direct(to_qx(nodes), kind)
    # ⚠️ Egern 不是 Clash 系（段名/字段名/组类型都不同），必须单独渲染，
    #    否则会掉进 to_clash() 兜底产出 Clash YAML，导入后 0 节点。
    if kind == "egern":
        return ensure_self_direct(to_egern(nodes), kind)
    # Stash 是 Clash 系，读 YAML 没问题；其余未知格式仍按 Clash 兜底
    return ensure_self_direct(to_clash(nodes), kind)
async def render_sub_content(user_id: int, sub: dict[str, Any], kind: str) -> str:
    """Render one subscription in the requested format (mirrors http_sub)."""
    maps = {m["node_name"]: m["remark"] for m in await store.list_path_maps(user_id)}
    if is_collect_sub(sub):
        nodes = await collect_nodes(user_id)
    else:
        nodes = apply_path_maps(await nodes_with_rules(user_id, sub), maps)
        if not nodes:
            sub = await refresh_sub(user_id, sub)
            nodes = apply_path_maps(await nodes_with_rules(user_id, sub), maps)
    # 2026-11-22：TG 侧/分享路径同样优先引擎，失败降级本地。
    return await render_via_engine(nodes, kind) or render_nodes(nodes, kind)
async def mapped_nodes_for_user(user_id: int) -> list[dict[str, Any]]:
    maps = {m["node_name"]: m["remark"] for m in await store.list_path_maps(user_id)}
    nodes: list[dict[str, Any]] = []
    for sub in await store.list_subs(user_id):
        nodes.extend(apply_path_maps(await nodes_with_rules(user_id, sub), maps))
    # ⚠️ 临时节点也必须解析成与订阅节点同构的结构，否则：
    #    base64 能输出（直接给 share 链接），但 clash/singbox 等配置类格式
    #    会因为缺 server/port 而被 sanitize_nodes 丢弃 —— 同一个合集，
    #    在 /collect/ 里能导出、在 /agg/ 里却少几个节点。
    # 2026-12-20：临时节点统一走 collect_nodes（与 /collect/ 同一套解析 + 统一命名）。
    nodes.extend(await collect_nodes(user_id))
    # 按连接身份去重，再对整张表做全局重编号（同一地区跨订阅连续 01、02…，
    # 不再出现「🇯🇵 日本 AWS 01 (2)」后缀），最后兜底保证名称唯一 ——
    # Clash Meta 遇到同名节点会直接拒绝加载整份聚合配置
    # （实测「proxy 🇯🇵 日本 Oracle 01 is the duplicate name」导致整份聚合配置失效）
    nodes = dedup_nodes(nodes)
    nodes = UNIFY.renumber_node_names(nodes)
    return dedup_names(nodes)
def sub_meta_headers(sub: dict[str, Any], fmt: str) -> dict[str, str]:
    """客户端导入时用到的元信息响应头。
    没有这些头，Clash 系客户端会把「配置名」显示成 URL 末尾的 token 或
    数字串，也不显示流量/到期。这里按各家客户端约定补齐：
      - content-disposition: 配置文件名（FlClash / Clash Verge / Stash 读它）
      - profile-title:       配置名（Surge / Shadowrocket / Loon 读它）
      - subscription-userinfo: 流量与到期（几乎全部客户端读它）
    """
    from urllib.parse import quote as _quote
    name = str(sub.get("name") or "订阅").strip() or "订阅"
    ext = {"clash": "yaml", "singbox": "json", "sing-box": "json"}.get(fmt, "txt")
    filename = f"{name}.{ext}"
    headers: dict[str, str] = {
        "content-disposition": f"attachment; filename*=UTF-8''{_quote(filename)}",
        "profile-title": f"base64:{base64.b64encode(name.encode('utf-8')).decode()}",
    }
    used_gb = eff_used(sub)
    total_gb = eff_total(sub)
    expire = eff_expire(sub)
    parts = []
    if used_gb is not None:
        # 订阅头按字节计
        parts.append(f"upload=0; download={int(float(used_gb) * 1024 ** 3)}")
    if total_gb is not None and not is_unlimited_total(total_gb):
        # 哨兵值不往下游转发：客户端拿到 9999999999 GB 会显示成天文数字/异常条
        parts.append(f"total={int(float(total_gb) * 1024 ** 3)}")
    if expire:
        try:
            parts.append(f"expire={int(expire)}")
        except Exception:
            pass
    if parts:
        headers["subscription-userinfo"] = "; ".join(parts)
    return headers
def _render_and_inject(nodes: list[dict[str, Any]], kind: str, base_url: str,
                       route_mode: str, ad_mode: str) -> str:
    """纯 CPU：渲染 + 分流 + 去广告。只在 to_thread 里调用。

    2026-11-27：原来这三步直接写在 request handler 里。1295 个节点的 clash
    配置渲染约 220ms，客户端刷一遍格式矩阵 = 事件循环被占约 2s，期间 bot
    轮询与其它人的下载全部排队。
    """
    body = render_nodes(nodes, kind, base_url)
    body = apply_route(body, kind, route_mode)
    return apply_ad(body, kind, ad_mode)


def _inject_only(body: str, kind: str, route_mode: str, ad_mode: str) -> str:
    """引擎渲染成功时只需规则注入（同样是 CPU 活，同样别占循环）。"""
    body = apply_route(body, kind, route_mode)
    return apply_ad(body, kind, ad_mode)


async def http_sub(request: web.Request) -> web.Response:
    token = request.match_info["token"]
    kind = request.match_info.get("kind", "").lower()
    sub = await store.get_sub_by_token(token)
    if not sub:
        return web.Response(status=404, text="not found")
    user_agent = request.headers.get("User-Agent", "")
    requested_kind = request.query.get("target", "")
    if kind:
        requested_kind = kind
    # 2026-12-25: explicit format suffix/param -> never the HTML picker
    _explicit_kind = bool(requested_kind)
    kind = normalize_format(detect_target_format(user_agent, requested_kind))
    user_id = int(sub["user_id"])
    # 授权检查：订阅归属者被收回授权后，其订阅链接立即失效
    if not allowed(user_id):
        return web.Response(status=403, text="forbidden")
    _blocked = await guardx.gate(user_id, request, what="订阅")
    if _blocked is not None:
        return _blocked
    # 2026-12-25: browser opening /sub/<token> (no format suffix) -> 302 to the
    # short-link HTML picker page; subscription clients still get raw YAML.
    if not _explicit_kind and wants_html_picker(user_agent):
        try:
            _sc = await store.create_short(user_id, f"{PUBLIC_BASE_URL}/sub/{token}")
            raise web.HTTPFound(f"{PUBLIC_BASE_URL}/s/{_sc}")
        except web.HTTPException:
            raise
        except Exception:
            pass
    # 鉴权/防盗用通过后才读缓存：删订阅、收回授权、被限流都不会命中旧内容。
    cache_key = (token, kind)
    etag_in = (request.headers.get("If-None-Match") or "").strip()
    if _SUB_CACHE_TTL > 0:
        _hit = _SUB_CACHE.get(cache_key)
        if _hit is not None and time.time() - _hit[0] <= _SUB_CACHE_TTL:
            _ts, _body, _ctype, _hdrs, _etag = _hit
            _h = dict(_hdrs)
            _h["ETag"] = _etag
            if etag_in and etag_in == _etag:
                # 协商命中：正文不回传，客户端直接用本地缓存
                _h["X-Sub-Cache"] = "304"
                return web.Response(status=304, headers=_h)
            _h["X-Sub-Cache"] = "hit"
            return web.Response(text=_body, content_type=_ctype, headers=_h)
    _gen = _CACHE_GEN  # [2026-11-27 P0#3] 记下渲染开始时的代次
    maps = {m["node_name"]: m["remark"] for m in await store.list_path_maps(user_id)}
    if is_collect_sub(sub):
        nodes = await collect_nodes(user_id)
    else:
        nodes = apply_path_maps(await nodes_with_rules(user_id, sub), maps)
        if not nodes:
            sub = await refresh_sub(user_id, sub)
            nodes = apply_path_maps(await nodes_with_rules(user_id, sub), maps)
    nodes = filter_anytls(nodes, await anytls_mode_of(user_id))
    # 2026-11-22：优先 Sub-Store 引擎渲染，失败降级本地（同 http_agg）。
    _route_mode = await route_mode_of(user_id)
    _ad_mode = await ad_mode_of(user_id)
    _base_url = f"{PUBLIC_BASE_URL}{request.path}"
    body = await render_via_engine(nodes, kind, _base_url)
    if body:
        body = await asyncio.to_thread(_inject_only, body, kind, _route_mode, _ad_mode)
    else:
        # ⚠️ 顺序决定规则优先级：分流先注入、去广告后注入 → 去广告排最前。
        body = await asyncio.to_thread(
            _render_and_inject, nodes, kind, _base_url, _route_mode, _ad_mode
        )
    content_type = "application/json" if kind == "singbox" else (
        "text/yaml" if kind == "clash" else "text/plain"
    )
    headers = sub_meta_headers(sub, kind)
    headers["X-Node-Count"] = str(len(_capped(nodes)))
    headers["ETag"] = _etag_of(body)
    headers["X-Sub-Cache"] = "miss"
    if _SUB_CACHE_TTL > 0 and _gen == _CACHE_GEN:
        # [2026-11-27 P0#3] 渲染期间若发生失效（代次变化），旧结果作废不写回
        if len(_SUB_CACHE) >= _SUB_CACHE_MAX:
            _oldest = min(_SUB_CACHE, key=lambda k: _SUB_CACHE[k][0])
            _SUB_CACHE.pop(_oldest, None)
        _SUB_CACHE[cache_key] = (
            time.time(), body, content_type, dict(headers), headers["ETag"]
        )
    return web.Response(
        text=body,
        content_type=content_type,
        headers=headers,
    )
# 单个聚合响应最多携带的节点数。有的机场单条订阅就有 17 万节点，
# 全量聚合会让请求直接超时（实测 60s 无响应），客户端也消化不了。
# 2026-12-26：Sub-Store ClashMeta 与本地 to_clash 都不认的协议类型（ninja / mieru），
# 先剔除再计数/重编号，保证 X-Node-Count 与正文 proxies 条数一致。
_CLASH_DROP_TYPES = ("ninja", "mieru")
AGG_NODE_LIMIT = 2000
# 超过这个节点数的订阅，点击格式按钮时跳过"能否产出内容"的预检，
# 避免在回调里做一次全量转换。
FORMAT_PRECHECK_LIMIT = 5000
_BACKGROUND_TASKS: set[asyncio.Task] = set()


async def http_agg(request: web.Request) -> web.Response:
    # SEC-02：路径携带 per-user token 而非 TG 数字 ID；无效 token 一律 404（不泄露存在性）
    user_id = await store.user_id_by_agg_token(request.match_info.get("token", ""))
    if user_id is None:
        return web.Response(status=404, text="not found")
    # 授权检查：管理员 + 已批准用户可下载；被收回授权后其订阅链接立即失效
    if not allowed(user_id):
        return web.Response(status=404, text="not found")
    _blocked = await guardx.gate(user_id, request, what="聚合/合集")
    if _blocked is not None:
        return _blocked
    raw_kind = request.match_info.get("kind", "")
    kind = normalize_format(detect_target_format(request.headers.get("User-Agent", ""), raw_kind))
    cache_key = (user_id, kind)
    warm_request = bool(os.environ.get("AGG_WARM_TOKEN", "")) and request.headers.get("X-Aggregate-Warm", "") == os.environ.get("AGG_WARM_TOKEN")
    cached = _AGG_CACHE.get(cache_key)
    now = time.time()
    if cached and not warm_request:
        ts, body, content_type, headers = cached
        if now - ts <= _AGG_CACHE_TTL:
            response_headers = dict(headers)
            response_headers["x-aggregate-cache"] = "fresh"
            return web.Response(text=body, content_type=content_type, headers=response_headers)
        if now - ts <= _AGG_CACHE_STALE:
            # 过期但还在宽限内：先回旧内容，后台刷新
            if cache_key not in _AGG_REFRESHING:
                # 2026-11-27：不保引用的话事件循环只持弱引用，任务可能被 GC
                # 掉（刷新做到一半消失，缓存一直是 stale）。
                _t = asyncio.create_task(_refresh_agg_cache(user_id, kind))
                _BACKGROUND_TASKS.add(_t)
                _t.add_done_callback(_BACKGROUND_TASKS.discard)
            response_headers = dict(headers)
            response_headers["x-aggregate-cache"] = "stale"
            return web.Response(text=body, content_type=content_type, headers=response_headers)
    # 2026-10-25 行为变更：冷缓存/过期超限一律**同步构建**，不再回 202。
    # 旧行为：只预热 clash/singbox/base64 三种，其余 7 种（surge/qx/egern/
    # loon/surfboard/shadowrocket/uri）首次访问返回 202 + "warming up" 文本，
    # 客户端会把那段文字当配置导入 → 0 节点。实测聚合路径不访问网络
    # （节点全在 SQLite 里），1295 节点全量渲染只需 ~220ms，同步构建完全可行。
    _gen = _CACHE_GEN  # [2026-11-27 P0#3] 聚合渲染前记代次
    nodes = await mapped_nodes_for_user(user_id)
    nodes = filter_anytls(nodes, await anytls_mode_of(user_id))
    # 2026-12-20：ninja 类型引擎 / 本地渲染都不认（会被丢弃），先剔除再重编号，避免编号缺口
    nodes = [n for n in nodes if str(n.get("type", "")).lower() not in _CLASH_DROP_TYPES]
    truncated = False
    if len(nodes) > AGG_NODE_LIMIT:
        nodes = nodes[:AGG_NODE_LIMIT]
        truncated = True
    # 2026-12-20：去 anytls / 截断后再整表重编号，避免某地区编号出现缺口
    nodes = UNIFY.renumber_node_names(nodes)
    # 聚合订阅也要带上名称+流量头，否则客户端显示成 URL/数字
    subs_all = await store.list_subs(user_id, with_nodes=False)
    agg_sub = _aggregate_meta(subs_all)
    headers = sub_meta_headers(agg_sub, kind)
    headers["X-Node-Count"] = str(len(nodes))
    if truncated:
        headers["X-Node-Truncated"] = f"true; limit={AGG_NODE_LIMIT}"
    # 2026-11-22：优先 Sub-Store 引擎渲染（clash/surge/loon/qx/surfboard），
    # 引擎不可用或超时自动降级回本地 render_nodes()（兜底 100% 存在）。
    _route_mode = await route_mode_of(user_id)
    _ad_mode = await ad_mode_of(user_id)
    _base_url = f"{PUBLIC_BASE_URL}{request.path}"
    body = await render_via_engine(nodes, kind, _base_url)
    if body:
        body = await asyncio.to_thread(_inject_only, body, kind, _route_mode, _ad_mode)
    else:
        # ⚠️ 顺序决定规则优先级：分流先注入、去广告后注入 → 去广告排最前。
        body = await asyncio.to_thread(
            _render_and_inject, nodes, kind, _base_url, _route_mode, _ad_mode
        )
    content_type = "application/json" if kind == "singbox" else (
        "text/yaml" if kind == "clash" else "text/plain"
    )
    if warm_request:
        if _gen == _CACHE_GEN:  # [P0#3] 渲染期间失效则旧结果不写回
            _AGG_CACHE[cache_key] = (time.time(), body, content_type, headers)
        return web.Response(text=body, content_type=content_type, headers=headers)
    # 同步构建的结果也入缓存（缓存命中在上面已经提前返回）
    if _gen == _CACHE_GEN:
        _AGG_CACHE[cache_key] = (time.time(), body, content_type, headers)
    response_headers = dict(headers)
    response_headers["x-aggregate-cache"] = "miss"
    return web.Response(text=body, content_type=content_type, headers=response_headers)
async def _refresh_agg_cache(user_id: int, kind: str) -> None:
    key = (int(user_id), kind)
    if key in _AGG_REFRESHING:
        return
    _AGG_REFRESHING.add(key)
    try:
        url = f"http://127.0.0.1:{HTTP_PORT}/agg/{await store.get_or_create_agg_token(user_id)}/{quote(kind, safe='')}"
        # 2026-11-27：改用进程级 shared_http，别每次预热都新建一个连接池。
        session = await shared_http()
        async with session.get(
            url, headers={"X-Aggregate-Warm": os.environ.get("AGG_WARM_TOKEN", "1")},
            timeout=aiohttp.ClientTimeout(total=180),
        ) as resp:
            await resp.read()
            if resp.status >= 400:
                log.warning("聚合缓存预热失败: user=%s kind=%s status=%s", user_id, kind, resp.status)
    except Exception as exc:  # noqa: BLE001
        log.warning("聚合缓存预热失败: user=%s kind=%s %s", user_id, kind, exc)
    finally:
        _AGG_REFRESHING.discard(key)
async def aggregate_warm_loop() -> None:
    """Keep aggregate subscriptions renderable without making clients wait."""
    await asyncio.sleep(5)
    while True:
        try:
            for user_id in await store.list_sub_user_ids():
                if not allowed(int(user_id)):
                    continue
                for kind in _AGG_WARM_KINDS:
                    await _refresh_agg_cache(int(user_id), kind)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("聚合预热循环异常: %s", exc)
        await asyncio.sleep(240)
def _aggregate_meta(subs: list[dict[str, Any]]) -> dict[str, Any]:
    """聚合订阅的汇总元信息：总量=各订阅总和，已用=used 总和，到期取最早。
    含「不限量」订阅时不再累加总量 —— 否则一个哨兵值就把汇总顶成天文数字，
    聚合链接在客户端里也显示不出有用的流量条。
    手动设定值优先（用户设过就按用户说的算）。
    2026-10-25：used 同样拦哨兵 —— 源站假头（upload=31PB 级）会把聚合已用
    顶成数万 TB，客户端流量条完全失真。单个订阅 used 超过 1 PB 视为假头剔除。
    """
    used = 0.0
    total = 0.0
    expire = 0
    has_used = False
    has_total = False
    has_unlimited = False
    sane_used_max_gb = 1024.0 * 1024  # 1 PB，与 UNLIMITED_TOTAL_GB 同量级
    for s in subs:
        if eff_unlimited(s):
            has_unlimited = True
        else:
            t = eff_total(s)
            if t is not None:
                total += float(t)
                has_total = True
        u = eff_used(s)
        if u is not None and float(u) <= sane_used_max_gb:
            used += float(u)
            has_used = True
        e = eff_expire(s)
        if e and (not expire or int(e) < expire):
            expire = int(e)
    return {
        "name": "聚合订阅",
        "traffic_used": used if has_used else None,
        "traffic_total": None if (has_unlimited or not has_total) else total,
        "unlimited": has_unlimited,
        "expire_at": expire or None,
    }
async def http_probe_page(request: web.Request) -> web.Response:
    """可左右滑动的入口/出口表格页（结果由 bot 跑完探测后写入内存）。"""
    code = str(request.match_info.get("code") or "")
    # 2026-11-27：code 已换成 "p" + token_urlsafe(9)（72bit 随机），不再可枚举；
    # 限速保留，防止有人拿着自己的 code 反复抓页面。
    # 只有本机 nginx 转来的请求才采信头信息：优先 X-Real-IP（nginx 用 $remote_addr 覆盖，
    # 客户端伪造无效），没有时取 X-Forwarded-For 的最后一跳（$proxy_add_x_forwarded_for
    # 把真实来源追加在末尾），都不能用第一跳，否则随手写个头就能绕过限速。
    remote = request.remote or ""
    if remote in {"127.0.0.1", "::1", "localhost"}:
        real = (request.headers.get("X-Real-IP") or "").strip()
        chain = [p.strip() for p in (request.headers.get("X-Forwarded-For") or "").split(",") if p.strip()]
        peer = real or (chain[-1] if chain else remote)
    else:
        peer = remote
    if not PROBE_LIMITER.allow(peer or "unknown"):
        return web.Response(status=429, text="too many requests", headers={"retry-after": "60"})
    html_text = PP.get_page(code)
    if not html_text:
        return web.Response(
            status=404, content_type="text/html", charset="utf-8",
            text='<!doctype html><meta charset="utf-8">'
                 '<meta name="viewport" content="width=device-width">'
                 '<body style="font:16px/1.6 -apple-system,PingFang SC,sans-serif;'
                 'padding:24px;color:#374151"><h3>页面已过期</h3>'
                 '<p>探测结果只保留 30 分钟，请回到机器人重新点「🔍 查入口/出口」。</p></body>',
        )
    return web.Response(text=html_text, content_type="text/html", charset="utf-8",
                        headers={"cache-control": "no-store"})
async def http_short(request: web.Request) -> web.Response:
    """短链入口：``/s/{code}`` 按访问者分流；``/s/{code}/{kind}`` 直接下载。
    - 浏览器（Mozilla 系 UA）→ 网页格式选择页（保留原交互）
    - 订阅客户端（clash/shadowrocket/sing-box 等）→ 直接 302 到订阅地址，
      短链本身即客户端可用的订阅链接
    - 未知 UA → 直接 302（保守策略：新客户端不带特征时也能直接用）
    """
    code = request.match_info["code"]
    row = await store.get_short(code)
    if not row:
        return web.Response(status=404, text="not found")
    # 授权检查：短链指向的订阅同样受授权约束
    if not allowed(int(row["user_id"])):
        return web.Response(status=403, text="forbidden")
    _blocked = await guardx.gate(int(row["user_id"]), request, what="短链", page_ok=True)
    if _blocked is not None:
        return _blocked
    target = str(row["target_url"])
    # 兼容旧版聚合短链：aggregate://all -> /agg/{token}（SEC-02）
    if target.startswith("aggregate://"):
        target = f"{PUBLIC_BASE_URL}/agg/{await store.get_or_create_agg_token(int(row['user_id']))}"
    if not target.startswith(("http://", "https://")):
        return web.Response(status=400, text="invalid target")
    raw_kind = request.match_info.get("kind", "")
    if not raw_kind:
        # 客户端 UA 直接跳转：短链粘进客户端就能订阅，不再强制开网页。
        if not wants_html_picker(request.headers.get("User-Agent", "")):
            raise web.HTTPFound(target)
        title, node_count = "订阅", 0
        sub_obj: dict[str, Any] | None = None
        node_names: list[str] = []
        nodes: list = []
        with suppress(Exception):
            parsed = urlparse(target)
            parts = [p for p in parsed.path.split("/") if p]
            uid = int(row["user_id"])
            if len(parts) >= 2 and parts[0] == "sub":
                sub = await store.get_sub_by_token(parts[1])
                if sub:
                    sub_obj = dict(sub)
                    title = str(sub.get("name") or "订阅")
                    nodes = await nodes_with_rules(uid, sub)
                    node_count = len(nodes)
            elif len(parts) >= 2 and parts[0] == "agg":
                title = "聚合订阅"
                nodes = await mapped_nodes_for_user(uid)
                node_count = len(nodes)
            elif len(parts) >= 2 and parts[0] == "collect":
                title = COLLECT_NAME
                nodes = await collect_nodes(uid)
                node_count = len(nodes)
            node_names = [str(n.get("name") or "未命名") for n in nodes[:60]]
        return web.Response(
            text=_short_pick_html(code, title, node_count, sub_obj, node_names),
            content_type="text/html",
            charset="utf-8",
            headers={"cache-control": "no-store"},
        )
    raw_key = _known_format_key(raw_kind)
    if not raw_key:
        return web.Response(status=404, text="unknown format")
    kind = normalize_format(raw_key)
    # 目标地址本身已带格式后缀时替换掉，避免 /sub/token/clash/singbox。
    parsed = urlparse(target)
    path_parts = [p for p in parsed.path.split("/") if p]
    if path_parts and path_parts[0] in ("sub", "agg", "collect"):
        # 只保留 /sub/{token} 或 /agg/{uid} 这类前缀，后面的旧格式一律替换。
        path_parts = path_parts[:2]
    path = "/" + "/".join(path_parts) + f"/{quote(kind, safe='')}"
    location = parsed._replace(path=path, query="", fragment="").geturl()
    raise web.HTTPFound(location)
QR_PNG_CACHE: dict[str, tuple[bytes, float]] = {}
QR_PNG_TTL = 600
QR_MAX_TEXT = 1200
async def _qr_png(text: str) -> bytes | None:
    """调用系统 qrencode 生成 PNG。qrencode 不支持 stdin，走临时文件。"""
    import asyncio, os, tempfile, time
    now = time.time()
    hit = QR_PNG_CACHE.get(text)
    if hit and now - hit[1] < QR_PNG_TTL:
        return hit[0]
    if not text or len(text.encode("utf-8")) > QR_MAX_TEXT:
        return None
    fd_in, path_in = tempfile.mkstemp(suffix=".txt", prefix="qr-")
    fd_out, path_out = tempfile.mkstemp(suffix=".png", prefix="qr-")
    os.close(fd_out)
    try:
        os.write(fd_in, text.encode("utf-8"))
        os.close(fd_in)
        proc = await asyncio.create_subprocess_exec(
            "qrencode", "-t", "PNG", "-s", "8", "-m", "2", "-l", "M",
            "-o", path_out, "-r", path_in,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=5)
        if proc.returncode != 0:
            return None
        with open(path_out, "rb") as f:
            data = f.read()
        QR_PNG_CACHE[text] = (data, now)
        if len(QR_PNG_CACHE) > 512:
            for k in sorted(QR_PNG_CACHE, key=lambda x: QR_PNG_CACHE[x][1])[:256]:
                QR_PNG_CACHE.pop(k, None)
        return data
    finally:
        for p in (path_in, path_out):
            try:
                os.unlink(p)
            except OSError:
                pass
QR_PAGE_CSS = """
*{box-sizing:border-box;margin:0;padding:0}
body{min-height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;
background:#0f1115;color:#e6e8ee;padding:24px 18px 40px;
font:15px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
h1{font-size:17px;font-weight:600;margin:0 0 4px;text-align:center;word-break:break-all;max-width:420px}
.sub{color:#8b93a7;font-size:13px;margin-bottom:18px;text-align:center}
.tabs{display:flex;flex-wrap:wrap;gap:8px;justify-content:center;margin-bottom:18px;max-width:430px}
.tabs a{padding:6px 13px;border-radius:999px;background:#1b1f29;color:#9aa3b8;
text-decoration:none;font-size:13px;border:1px solid #262c3a;white-space:nowrap}
.tabs a.on{background:#2b6cf6;border-color:#2b6cf6;color:#fff}
.card{background:#fff;padding:18px;border-radius:16px;box-shadow:0 8px 40px rgba(0,0,0,.45)}
.card img{display:block;width:min(78vw,320px);height:auto;image-rendering:pixelated}
.act{display:flex;gap:10px;margin-top:20px;flex-wrap:wrap;justify-content:center}
.btn{padding:10px 20px;border-radius:11px;background:#2b6cf6;color:#fff;
text-decoration:none;font-size:14px;font-weight:500}
.btn.ghost{background:#1b1f29;color:#c4cbdb;border:1px solid #262c3a}
.url{margin-top:16px;font-size:12px;color:#6b7488;word-break:break-all;max-width:420px;text-align:center}
"""
def _qr_page_html(title: str, detail: str, code: str, cur: str, tabs: list[tuple[str, str]], link: str) -> str:
    """二维码中转页：大图 + 保存 + 格式切换。tabs 为 (key, label) 列表。"""
    esc = lambda v: html.escape(str(v), quote=True)
    code_q = quote(code, safe="")
    tab_html = "".join(
        f'<a class="t{" on" if key == cur else ""}" href="/q/{code_q}?t={esc(quote(key, safe=""))}">{esc(label)}</a>'
        for key, label in tabs
    )
    img = f"/q/{code_q}/{quote(cur, safe='')}.png"
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="robots" content="noindex,nofollow">'
        f"<title>{esc(title)} · 二维码</title><style>{QR_PAGE_CSS}</style></head><body>"
        f"<h1>{esc(title)}</h1>"
        f'<div class="sub">{esc(detail)}</div>'
        f'<div class="tabs">{tab_html}</div>'
        f'<div class="card"><img src="{esc(img)}" alt="订阅二维码" width="320" height="320"></div>'
        '<div class="act">'
        f'<a class="btn" href="{esc(img)}" download="{esc(code)}-{esc(cur)}.png">保存二维码</a>'
        f'<a class="btn ghost" href="{esc(link)}">直接打开链接</a>'
        "</div>"
        f'<div class="url">{esc(link)}</div>'
        "</body></html>"
    )
async def http_qr(request: web.Request) -> web.Response:
    """``/q/{code}`` 二维码中转页；``/q/{code}/{kind}.png`` 直接返回 PNG。"""
    code = request.match_info["code"]
    raw = request.match_info.get("kind", "") or ""
    want_png = raw.endswith(".png")
    kind = raw[:-4] if want_png else raw
    row = await store.get_short(code)
    if not row:
        return web.Response(status=404, text="not found")
    if not allowed(int(row["user_id"])):
        return web.Response(status=403, text="forbidden")
    _blocked = await guardx.gate(int(row["user_id"]), request, what="二维码", page_ok=True)
    if _blocked is not None:
        return _blocked
    target = str(row["target_url"])
    if target.startswith("aggregate://"):
        target = f"{PUBLIC_BASE_URL}/agg/{await store.get_or_create_agg_token(int(row['user_id']))}"
    if not target.startswith(("http://", "https://")):
        return web.Response(status=400, text="invalid target")
    base = target.rstrip("/")
    if kind:
        # 未知格式明确报错，不回退 Clash，免得用户以为扫的是自己选的客户端
        key = _known_format_key(kind)
        if not key:
            return web.Response(status=400, text=f"不支持的格式：{kind}")
        target = f"{base}/{quote(normalize_format(key), safe='')}"
    png = await _qr_png(target)
    if png is None:
        return web.Response(status=500, text="qr generation failed")
    if want_png:
        return web.Response(body=png, content_type="image/png",
                            headers={"cache-control": "public, max-age=600"})
    title = "订阅"
    with suppress(Exception):
        parsed = urlparse(target)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] == "sub":
            sub = await store.get_sub_by_token(parts[1])
            if sub:
                title = str(sub.get("name") or "订阅")
        elif len(parts) >= 2 and parts[0] == "agg":
            title = "聚合订阅"
        elif len(parts) >= 2 and parts[0] == "collect":
            title = COLLECT_NAME
    # 格式页：?t=key 切换二维码指向的格式，默认 Clash Meta
    tabs = [(format_key(k), label) for k, label, _desc, _g in _short_format_rows()]
    known = {k for k, _ in tabs}
    want = format_key(request.query.get("t", "")) or "clash"
    if want not in known:
        want = "clash"
    if not kind:
        link = f"{base}/{quote(normalize_format(want), safe='')}"
        label = format_label(want)
        return web.Response(
            text=_qr_page_html(title, f"选择订阅格式，然后用客户端扫码导入 · {label}", code, want, tabs, link),
            content_type="text/html", charset="utf-8",
            headers={"cache-control": "no-store"},
        )
    label = format_label(kind)
    return web.Response(
        text=_qr_page_html(title, f"扫码导入 · {label}", code, format_key(kind), tabs, target),
        content_type="text/html", charset="utf-8",
        headers={"cache-control": "no-store"},
    )
async def http_health(_: web.Request) -> web.Response:
    return web.json_response({"ok": True, "service": "subs-bot"})
async def start_http(app: Application) -> web.AppRunner:
    api = web.Application()
    api.router.add_get("/health", http_health)
    api.router.add_get("/sub/{token}/{kind}", http_sub)
    api.router.add_get("/sub/{token}", http_sub)
    api.router.add_get("/agg/{token}", http_agg)
    api.router.add_get("/agg/{token}/{kind}", http_agg)
    api.router.add_get("/collect/{token}", http_collect)
    api.router.add_get("/collect/{token}/{kind}", http_collect)
    api.router.add_get("/q/{code}", http_qr)
    api.router.add_get("/q/{code}/", http_qr)
    api.router.add_get("/q/{code}/{kind}", http_qr)
    api.router.add_get("/p/{code}", http_probe_page)
    api.router.add_get("/p/{code}/", http_probe_page)
    api.router.add_get("/s/{code}", http_short)
    api.router.add_get("/s/{code}/{kind}", http_short)
    runner = web.AppRunner(api)
    await runner.setup()
    site = web.TCPSite(runner, HTTP_HOST, HTTP_PORT)
    await site.start()
    log.info("HTTP on %s:%s", HTTP_HOST, HTTP_PORT)
    return runner
def parse_share_query(raw: str) -> tuple[int, int | None, int, str] | None:
    """Parse ``Share [x份数] [id用户ID] [s分钟] 内容`` syntax."""
    s = raw.strip()
    if not s.lower().startswith("share"):
        return None
    rest = s[5:].strip()
    if not rest:
        return None
    parts = rest.split()
    max_views = 1
    target_user_id = None
    duration_minutes = 10
    content_parts = []
    for p in parts:
        lower = p.lower()
        if lower.startswith("x") and lower[1:].isdigit():
            max_views = max(1, min(100, int(lower[1:])))
        elif lower.startswith("id") and lower[2:].isdigit():
            target_user_id = int(lower[2:])
        elif lower.startswith("s") and lower[1:].isdigit():
            duration_minutes = max(1, min(10080, int(lower[1:])))
        else:
            content_parts.append(p)
    content = " ".join(content_parts).strip()
    if not content:
        return None
    return max_views, target_user_id, duration_minutes, content
async def on_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """内联查询：@bot 关键词 → 订阅/临时节点；@bot Share ... → 私密分享。"""
    iq = update.inline_query
    if iq is None:
        return
    user_id = iq.from_user.id
    user_name = iq.from_user.first_name or "用户"
    if not allowed(user_id):
        await iq.answer(
            [],
            cache_time=5,
            switch_pm_text="此 Bot 需要授权使用",
            switch_pm_parameter="denied",
        )
        return
    raw_query = (iq.query or "").strip()
    share_parsed = parse_share_query(raw_query)
    if share_parsed:
        max_views, target_user_id, duration_minutes, content = share_parsed
        subs = await store.list_subs(user_id)
        results: list[InlineQueryResultArticle] = []
        # 1. 寻找可能匹配的订阅列表 (候选池)
        candidate_subs: list[tuple[int, dict[str, Any]]] = []
        clean_num = content.lstrip("#").strip()
        if clean_num.isdigit():
            idx = int(clean_num)
            if 1 <= idx <= len(subs):
                candidate_subs.append((idx, subs[idx - 1]))
        content_lower = content.lower()
        for i, s in enumerate(subs, 1):
            s_name_lower = str(s.get("name") or "").lower()
            if content_lower in s_name_lower or s_name_lower in content_lower:
                if not any(c[1]["id"] == s["id"] for c in candidate_subs):
                    candidate_subs.append((i, s))
        # 为每一个匹配到的订阅生成一个专属私密分享卡片 (最多前 5 个最匹配的)
        target_hint = f" | 指定: {target_user_id}" if target_user_id else ""
        for display_idx, sub in candidate_subs[:5]:
            sub_name = sub["name"]
            sub_clash = sub_token_url(sub["token"], "clash")
            real_content = (
                f"🏷️ 订阅名称：{sub_name}\n"
                f"🌐 原始链接：{sub['url']}\n"
                f"⚡ Clash 配置：{sub_clash}"
            )
            code = await store.create_share(
                sender_id=user_id,
                sender_name=user_name,
                content=real_content,
                max_views=max_views,
                target_user_id=target_user_id,
                duration_minutes=duration_minutes,
            )
            card_title = f"🔒 分享订阅: #{display_idx} {sub_name} (限{max_views}份/{duration_minutes}m{target_hint})"
            card_desc = f"原始链接: {sub['url'][:50]}…"
            msg_text = (
                "🔒 <b>私密分享</b>\n\n"
                f"👤 来自: {html.escape(user_name)}\n"
                f"🏷️ 订阅项目: <b>{html.escape(sub_name)}</b>\n"
                f"📦 份数: <code>0/{max_views}</code>\n"
                f"⏳ 有效期: <code>{duration_minutes} 分钟</code>\n"
            )
            if target_user_id:
                msg_text += f"🎯 指定接收人: <code>{target_user_id}</code>\n"
            msg_text += "\n<i>点击下方按钮即可进入 Bot 领取。</i>"
            btn_lbl = f"🎁 领取 (0/{max_views})" if max_views > 1 else "🎁 领取"
            results.append(
                InlineQueryResultArticle(
                    id=f"share_sub_{code}",
                    title=card_title[:64],
                    description=card_desc[:100],
                    input_message_content=InputTextMessageContent(msg_text, parse_mode=ParseMode.HTML),
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton(btn_lbl, callback_data=f"share:c:{code}")],
                    ]),
                )
            )
        # 2. 永远追加一张“按原始文本内容分享”的卡片 (兜底或纯文字分享)
        code_text = await store.create_share(
            sender_id=user_id,
            sender_name=user_name,
            content=content,
            max_views=max_views,
            target_user_id=target_user_id,
            duration_minutes=duration_minutes,
        )
        card_title_text = f"🔒 分享自定义内容 (限{max_views}份/{duration_minutes}m{target_hint})"
        card_desc_text = f"文本: {content[:35]}…" if len(content) > 35 else f"文本: {content}"
        msg_text_custom = (
            "🔒 <b>私密分享</b>\n\n"
            f"👤 来自: {html.escape(user_name)}\n"
            f"📦 份数: <code>0/{max_views}</code>\n"
            f"⏳ 有效期: <code>{duration_minutes} 分钟</code>\n"
        )
        if target_user_id:
            msg_text_custom += f"🎯 指定接收人: <code>{target_user_id}</code>\n"
        msg_text_custom += "\n<i>点击下方按钮即可进入 Bot 领取。</i>"
        btn_lbl_txt = f"🎁 领取 (0/{max_views})" if max_views > 1 else "🎁 领取"
        results.append(
            InlineQueryResultArticle(
                id=f"share_txt_{code_text}",
                title=card_title_text[:64],
                description=card_desc_text[:100],
                input_message_content=InputTextMessageContent(msg_text_custom, parse_mode=ParseMode.HTML),
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(btn_lbl_txt, callback_data=f"share:c:{code_text}")],
                ]),
            )
        )
        await iq.answer(results, cache_time=1, is_personal=True)
        return
    q = raw_query.lower()
    sort_mode = (context.user_data or {}).get("sort_mode", "默认")
    subs = await store.list_subs(user_id)
    if sort_mode == "流量":
        subs.sort(key=sort_key_remain, reverse=True)
    elif sort_mode == "到期":
        subs.sort(key=lambda s: s.get("expire_at") or 99999999999)
    elif sort_mode == "名称":
        subs.sort(key=lambda s: str(s.get("name") or ""))
    results: list[InlineQueryResultArticle] = []
    for sub in subs:
        blob = f"{sub['name']} {sub['url']}".lower()
        if q and q not in blob:
            continue
        remain = remain_traffic_gb(sub)
        if is_unlimited_total(sub.get("traffic_total")):
            remain_s = "不限量"
        elif remain is not None:
            remain_s = hum_gb(remain, compact=True)
        else:
            remain_s = flow_hint_text(sub, brief=True) or "?GB"
        days = remain_text(sub.get("expire_at"))
        if days == "长期有效":
            days = "长期"
        title = f"#{int(sub['id'])} {sub['name']} [{remain_s}] {days}"
        results.append(
            InlineQueryResultArticle(
                id=f"s{int(sub['id'])}",
                title=title[:64],
                description=sub["url"][:100],
                input_message_content=InputTextMessageContent(sub["url"]),
            )
        )
    for t in await store.list_temp(user_id):
        blob = f"{t['name']} {t['url']}".lower()
        if q and q not in blob:
            continue
        results.append(
            InlineQueryResultArticle(
                id=f"t{int(t['id'])}",
                title=f"🧪 {t['name']}"[:64],
                description=t["url"][:100],
                input_message_content=InputTextMessageContent(t["url"]),
            )
        )
    await iq.answer(results[:50], cache_time=10, is_personal=True)
async def on_chosen_inline_result(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """当用户把内联私密卡片发送到聊天中时，记录其 inline_message_id，以便核销后原地更新群消息。"""
    cir = update.chosen_inline_result
    if not cir or not cir.inline_message_id:
        return
    res_id = cir.result_id or ""
    # 我们生成的 id 形如 share_sub_{code} 或 share_txt_{code}
    if res_id.startswith("share_sub_") or res_id.startswith("share_txt_"):
        code = res_id.split("_", 2)[-1]
        await store.bind_inline_message_id(code, cir.inline_message_id)
# ☰ 菜单里展示的命令。Telegram 只接受 ^[a-z0-9_]{1,32}$ 的命令名，
# 描述上限 256 字符。
BOT_COMMANDS: list[tuple[str, str]] = [
    ("start", "开始使用 / 主菜单"),
    ("list", "订阅列表：流量进度与到期时间"),
    ("soon", "查看临期订阅（同 /expire）"),
    ("agg", "聚合订阅链接（同 /export）"),
    ("refresh", "刷新订阅：/refresh 编号 或 /refresh all"),
    ("nodes", "节点查询：按关键词搜索全部节点"),
    ("ad", "去广告：lite 精简 / full 全量 / off 关闭"),
    ("lock", "订阅防盗用（UA/IP 绑定）"),
    ("auth", "授权管理：批准/拒绝使用申请（管理员）"),
    ("undo", "撤销最近一次删除"),
    ("route", "分流规则：on 开启 / off 关闭"),
    ("formats", "查看全部可用格式（按系统分类）"),
    ("speed", "订阅节点国内真实延迟测试"),
    ("token", "重置订阅访问令牌：让旧链接立即失效"),
    ("rule", "管理订阅过滤、重命名和排序规则"),
    ("help", "查看完整帮助"),
    ("expire", "订阅到期：临期与已过期"),
    ("export", "导出全部订阅的聚合链接"),
    ("short", "把长链接转成短链"),
    ("s", "按关键词搜索订阅"),
    ("g", "搜索 GitHub 公开代码"),
    ("o", "导出搜索结果"),
    ("d", "按关键词或链接删除订阅"),
    ("i", "切换内联结果排序方式"),
    ("ai", "批量测试 AI API 地址和 Key 可用性"),
    ("ping", "国内真实延迟测试（国内目标，同 /speed）"),
    ("auto", "配置自动刷新和变化提醒"),
    ("collect", "单节点合集：一键取聚合链接"),
    ("anytls", "anytls 兼容：keep 保留 / hide 隐藏（旧内核）"),
    ("temp", "查看/清空临时节点"),
    ("path", "路径关键词 → 配置名称对应"),
    ("renumber", "重排订阅编号"),
    ("share", "按编号/关键词取单个订阅链接"),
    ("sort", "切换订阅列表排序：默认/流量/到期/名称"),
    ("rename", "重命名订阅：/rename 编号 新名称"),
    ("del", "删除单个订阅（30 天内可撤销）"),
    ("merge", "把小订阅节点并入单节点合集"),
    ("menu", "回到主菜单"),
    ("panel", "查看 Web 面板地址"),
    ("find", "搜索订阅（名称/链接关键词，同 /s）"),
    ("probe", "查入口/出口（直连/中转/CDN，同 /exit）"),
    ("pshare", "私密分享：限次领取的订阅链接"),
    ("delnode", "移除合集内节点：/delnode 编号"),
    ("deadnodes", "失效节点清单：逐节点列出测不通的"),
]
def check_command_table(app: Application) -> list[str]:
    """☰ 菜单（BOT_COMMANDS）里的每条命令都必须有 handler，否则就是死命令。

    2026-11-27：菜单、help 文本、handler 注册三处各写一份，没有任何交叉校验。
    返回缺失的命令名列表（空列表=一致），同时把告警打进日志。
    """
    registered: set[str] = set()
    for group in getattr(app, "handlers", {}).values():
        for handler in group:
            names = getattr(handler, "commands", None)
            if names:
                registered |= {str(name).lower() for name in names}
    menu = [str(name).lower() for name, _desc in BOT_COMMANDS]
    missing = [name for name in menu if name not in registered]
    # 这三条是历史别名/内部命令，故意不在 ☰ 里出现
    internal = {"nf", "exit", "badnodes"}
    extra = sorted(registered - set(menu) - internal)
    if missing:
        log.error("命令菜单漂移：%s 在 ☰ 里但没有 handler（点了没反应）", missing)
    if extra:
        log.info("未在 ☰ 登记但可用的命令: %s", extra)
    return missing


async def register_commands(app: Application) -> None:
    """Register the ☰ menu. Failures must never block startup."""
    missing = menu_texts_missing()
    if missing:
        logging.getLogger(__name__).error("菜单按钮漂移（handle_text 未收录）: %s", missing)
    cmds = [BotCommand(name, desc) for name, desc in BOT_COMMANDS]
    # 2026-10-28：handler 没有限制 chat_type，群组里命令照样能用，但菜单只注册了私聊作用域，
    # 群组里点 ☰ 看不到任何命令。私聊与全部群组各注册一次，互不影响。
    scopes = [BotCommandScopeAllPrivateChats(), BotCommandScopeAllGroupChats()]
    for scope in scopes:
        try:
            await app.bot.set_my_commands(cmds, scope=scope)
        except Exception as exc:  # noqa: BLE001
            log.warning("注册命令菜单失败（%s）: %s", type(scope).__name__, exc)
            continue
        log.info("☰ 命令菜单已注册（%d 条，%s）", len(cmds), type(scope).__name__)
# ── 自动刷新循环 ──
# 2026-10-25：自动删除逻辑已移除（源站短时 403/限流会误删订阅与短码）。
# 同步清理了自动删除用的常量与通知函数（已无调用方）。
# fail_streak 计数仍保留：仅用于日志诊断，不驱动任何删除。
async def weekly_update_due(user_id: int, now: float) -> bool:
    raw = await store.get_feature_setting(user_id, "auto_metadata_completed_at", "")
    if not raw:
        await store.set_feature_setting(user_id, "auto_metadata_completed_at", str(int(now)))
        return False
    return now >= float(raw) + AUTO_FLOW_REFRESH_MINUTES * 60
async def weekly_update_notice(subs: list[dict[str, Any]], updated_count: int) -> tuple[str, InlineKeyboardMarkup]:
    invalid = []
    pending = []
    for index, sub in enumerate(subs, 1):
        if not str(sub.get("url") or "").startswith(("http://", "https://")):
            continue
        category, reason, confirmed = subscription_health_full(sub)
        if category == "valid":
            continue
        row = (index, sub, reason)
        (invalid if confirmed else pending).append(row)
    # 2026-12-25：拉取失败但存量节点还有能连的 → 不用管，不列进「可检查后删除 / 需要检查」
    alive_ids = await sub_alive_ids([r[1] for r in invalid + pending])
    if alive_ids:
        invalid = [r for r in invalid if int(r[1].get("id") or 0) not in alive_ids]
        pending = [r for r in pending if int(r[1].get("id") or 0) not in alive_ids]
    lines = ["🔄 <b>每周订阅更新完成</b>", f"已检查 {updated_count} 条远程订阅"]
    rows = []
    for title, entries in [("🗑 以下订阅可检查后删除", invalid), ("⚠️ 以下订阅需要检查", pending)]:
        if not entries:
            continue
        lines.extend(["", f"<b>{title} · {len(entries)} 条</b>"])
        for index, sub, reason in entries[:12]:
            name = html.escape(str(sub.get("name") or "未命名")[:40])
            lines.append(f"#{index} <b>{name}</b> · {html.escape(reason[:100])}")
            rows.append([InlineKeyboardButton(f"📋 #{index} {str(sub.get('name') or '未命名')[:18]}", callback_data=f"sub:open:{int(sub['id'])}:{(index - 1) // 8}")])
        if len(entries) > 12:
            lines.append(f"其余 {len(entries) - 12} 条请进入订阅列表查看。")
    if alive_ids:
        lines.extend(["", f"<i>另有 {len(alive_ids)} 条拉取失败，但存量节点仍可连接，已忽略（不用管）。</i>"])
    if invalid or pending:
        lines.extend(["", "需要删除时，进入详情点击「删除订阅」确认。暂时超时或源站故障会保留旧数据，不自动删除。"])
    else:
        lines.extend(["", "✅ 本轮没有发现失效订阅。"])
    rows.append([InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)
async def run_weekly_metadata_updates(app: Application, now: float) -> None:
    semaphore = asyncio.Semaphore(2)
    for raw_uid in await store.list_sub_user_ids():
        user_id = int(raw_uid)
        if not allowed(user_id) or not await weekly_update_due(user_id, now):
            continue
        subs = await store.list_subs(user_id)
        remote = [sub for sub in subs if str(sub.get("url") or "").startswith(("http://", "https://"))]
        async def refresh_one(sub):
            async with semaphore:
                return await refresh_sub(user_id, sub, rename=True)
        # 2026-11-27：return_exceptions —— 单个订阅炸掉不该中止这个用户的整批刷新。
        await asyncio.gather(*(refresh_one(sub) for sub in remote), return_exceptions=True)
        current = await store.list_subs(user_id)
        text, keyboard = await weekly_update_notice(current, len(remote))
        # 通知发不出去（拉黑/退群）只记日志；completed_at 必须无条件推进，
        # 否则每周都会重新撞这一个人，把后面的用户全部饿死。
        try:
            await app.bot.send_message(chat_id=user_id, text=text, parse_mode=ParseMode.HTML,
                                       reply_markup=keyboard, disable_web_page_preview=True)
        except Exception as exc:  # noqa: BLE001
            log.info("周更通知发送失败（user=%s）：%s", user_id, exc)
        finally:
            await store.set_feature_setting(user_id, "auto_metadata_completed_at", str(int(time.time())))
async def auto_refresh_loop(app: Application) -> None:
    """Refresh all subscriptions' metadata and notify opted-in changes."""
    while True:
        try:
            now = time.time()
            if AUTO_FLOW_REFRESH:
                await run_weekly_metadata_updates(app, now)
            due = await store.list_due_subscriptions(limit=30)
            for row in due:
                user_id = int(row["user_id"])
                sub_id = int(row["sub_id"])
                sub = await store.get_sub(user_id, sub_id)
                if not sub:
                    continue
                try:
                    previous_snapshot: dict[str, str] | None = None
                    try:
                        previous_snapshot = json.loads(row.get("last_snapshot") or "null")
                    except (TypeError, ValueError):
                        previous_snapshot = None
                    if not isinstance(previous_snapshot, dict):
                        previous_snapshot = None
                    summary, changed = await auto_refresh_summary(
                        sub, previous_snapshot
                    )
                    # 2026-10-25 修复：这里原来读的是**刷新前**的 sub.last_error，
                    # 成功/失败方向刚好相反（刚修好的被当失败计数，刚挂的被清零）。
                    # refresh_sub 返回的是新 dict，不原地修改 sub，必须重新取。
                    latest = await store.get_sub(user_id, sub_id) or sub
                    checked_at = int(time.time())
                    await store.mark_subscription_checked(
                        sub_id,
                        checked_at,
                        json.dumps(
                            _snapshot(strip_placeholder_nodes(
                                await nodes_for_probe(user_id, latest)
                            )),
                            ensure_ascii=False,
                        ),
                        latest.get("last_error"),
                    )
                except Exception as exc:  # noqa: BLE001
                    summary = (
                        f"⚠️ <b>{html.escape(str(row.get('name') or '订阅'))}</b> "
                        f"自动刷新失败：{html.escape(str(exc)[:140])}"
                    )
                    changed = True
                    streak = int(row.get("fail_streak") or 0) + 1
                    if streak < REFRESH_RETRY_MAX_STREAK:
                        _REFRESH_RETRY_AT[sub_id] = time.time() + REFRESH_RETRY_DELAY
                    await store.mark_subscription_checked(
                        sub_id,
                        int(time.time()),
                        None,
                        str(exc)[:200],
                    )
                # 2026-12-07：上次因限流失败、到点了 -> 把 last_checked_at 拉回去让它马上重跑
                if sub_id in _REFRESH_RETRY_AT:
                    if time.time() >= _REFRESH_RETRY_AT.pop(sub_id):
                        try:
                            await store.mark_subscription_checked(
                                sub_id,
                                int(time.time()) - int(row.get("interval_minutes") or 60) * 60,
                                row.get("last_snapshot"),
                                row.get("last_error"),
                            )
                            log.info("自动刷新重试已排入 sub_id=%s", sub_id)
                        except Exception:  # noqa: BLE001
                            pass
                if changed and int(row.get("notify_changes", 1)):
                    try:
                        await app.bot.send_message(
                            chat_id=user_id,
                            text=summary,
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )
                    except Exception as exc:  # noqa: BLE001
                        log.warning(
                            "自动刷新通知失败 sub_id=%s error_type=%s",
                            sub_id,
                            type(exc).__name__,
                        )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("自动刷新循环异常: %s", exc)
        await asyncio.sleep(60)
async def _answer_quiet(q, *args, **kwargs) -> None:
    """answerCallbackQuery 只允许应答一次。刷新最长 25s，前面已经应答过「正在刷新」，
    末尾的结果提示会得到 BadRequest: QUERY_ID_INVALID，这里吞掉不影响主流程。"""
    try:
        await __answer_cb(q, *args, **kwargs)
    except Exception:  # noqa: BLE001
        pass


def _is_not_modified(exc: BaseException) -> bool:
    """Telegram 对「内容和当前消息完全一致」的编辑会报 BadRequest: message is not modified。
    重复点同一个按钮、或刷新后数据没变化都会触发，属于正常现象，不该当失败报给用户。
    Node 版 bot 侧一直是这么处理的（benign message），这里对齐。
    """
    return "message is not modified" in str(exc).lower()
# ────────── 故障可观测性（2026-11-27）──────────
# 用户看到的「⚠️ 操作失败」以前不带任何可追踪信息：截图发过来也对不上日志行。
# 现在每次故障算一个稳定错误码（同一类型 + 同一消息 → 同一码，重启不变）：
# 日志带码、用户提示带码、首条推给管理员（同码 10 分钟一次，进程内最多 30 条，
# 避免一个高频故障把管理员私聊刷爆）。
_ERR_LAST_SEEN: dict[str, float] = {}
_ERR_NOTIFY_WINDOW = 600.0
_ERR_NOTIFY_BUDGET = [30]


def err_code(err: BaseException) -> str:
    """稳定错误码 E-XXXXXX：同类型同消息恒等，方便用户报码、运维 grep。"""
    sig = f"{type(err).__name__}|{err}"[:400]
    return "E-%06X" % (zlib.crc32(sig.encode("utf-8", "replace")) & 0xFFFFFF)


async def _report_error(context: ContextTypes.DEFAULT_TYPE, update: object, err: BaseException) -> str:
    """记录错误码并按节流推送给管理员，返回错误码供用户提示使用。"""
    code = err_code(err)
    now = time.time()
    user_id = 0
    payload = ""
    with suppress(Exception):
        if update is not None:
            if update.effective_user is not None:
                user_id = int(update.effective_user.id)
            q = getattr(update, "callback_query", None)
            if q is not None and q.data:
                payload = str(q.data)[:80]
            elif update.effective_message is not None and update.effective_message.text:
                payload = str(update.effective_message.text)[:80]
    last = _ERR_LAST_SEEN.get(code)
    _ERR_LAST_SEEN[code] = now
    if len(_ERR_LAST_SEEN) > 500:     # 长期运行防字典膨胀
        for k, ts in list(_ERR_LAST_SEEN.items()):
            if now - ts > 86400:
                _ERR_LAST_SEEN.pop(k, None)
    if last is not None and now - last < _ERR_NOTIFY_WINDOW:
        return code
    if _ERR_NOTIFY_BUDGET[0] <= 0:
        return code
    _ERR_NOTIFY_BUDGET[0] -= 1
    tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))
    text = (
        f"🐞 <b>运行错误</b> <code>{code}</code>\n"
        f"<b>{html.escape(type(err).__name__)}</b>: {html.escape(str(err))[:300]}\n"
        f"用户 <code>{user_id}</code> · 载荷 <code>{html.escape(payload)}</code>\n"
        f"<pre>{html.escape(tb[-1500:])}</pre>"
    )
    with suppress(Exception):
        await _auth_notify_admins(context, text)
    return code


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Surface handler failures instead of swallowing them.
    Before this existed, any exception inside a handler vanished: the log
    stayed clean and the user just saw a button that did nothing.
    2026-11-27：加错误码 + 管理员推送，用户报「操作失败」时能直接定位到行。
    """
    err = context.error
    if _is_not_modified(err):
        log.debug("忽略 not-modified（内容无变化）: %s", err)
        return
    code = await _report_error(context, update, err)
    log.error("处理更新时出错 [%s] %s: %s", code, type(err).__name__, err, exc_info=err)
    msg = None
    if isinstance(update, Update):
        msg = update.effective_message
    if msg is None:
        return
    with suppress(Exception):
        await msg.reply_text(
            f"⚠️ 操作失败，请稍后重试。（错误码 {code}）若反复出现请把这条消息发给管理员。"
        )
# ────────── 订阅访问守卫（/lock）──────────
async def cmd_lock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    text, kb = await guardx.panel(update.effective_user.id)
    await update.effective_message.reply_html(text, reply_markup=kb)
# ────────── 拆分模块依赖自检（2026-11-27）──────────
# 六个被切出的模块用 `_b.<name>` 惰性向 bot 顶层借符号。少一个，程序照样启动，
# 直到用户点到那个按钮才 NameError —— 用户看到的永远是「⚠️ 操作失败」。
# 这里把清单显式化，并在导入时就校验：宁可不启动，也不要让用户替我们发现。
def _verify_module_deps(mods: Any = None) -> None:
    targets = tuple(mods) if mods is not None else (SA, SR, SG, SAD, SS, subs_list)
    here = sys.modules[__name__]
    missing: list[str] = []
    for mod in targets:
        for name in getattr(mod, "REQUIRES_BOT", ()):
            if not hasattr(here, name):
                missing.append(f"{getattr(mod, '__name__', type(mod).__name__)}.{name}")
    if missing:
        raise RuntimeError("拆分模块依赖缺失（会导致用户侧「操作失败」）: " + ", ".join(sorted(missing)))


_verify_module_deps()


def build_app() -> Application:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("ad", cmd_ad))
    app.add_handler(CommandHandler("route", cmd_route))
    app.add_handler(CommandHandler("nf", cmd_nf))
    app.add_handler(CommandHandler("anytls", cmd_anytls))
    app.add_handler(CommandHandler("formats", cmd_formats))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("expire", cmd_expire))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CommandHandler("short", cmd_short))
    app.add_handler(CommandHandler("path", cmd_path))
    app.add_handler(CommandHandler("renumber", cmd_renumber))
    app.add_handler(CommandHandler("s", cmd_search))
    app.add_handler(CommandHandler("g", cmd_github_search))
    app.add_handler(CommandHandler("o", cmd_search_export))
    app.add_handler(CommandHandler("d", cmd_delete_match))
    app.add_handler(CommandHandler("i", cmd_inline_sort))
    app.add_handler(CommandHandler("ai", cmd_api_test))
    app.add_handler(CommandHandler("rule", cmd_rule))
    app.add_handler(CommandHandler("ping", cmd_ping))
    app.add_handler(CommandHandler("exit", cmd_exit))
    # 2026-12-01：/cancel 之前没有 handler，斜杠形式被 ~filters.COMMAND 挡在 handle_text 外。
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    # 2026-11-27：☰ 里的历史别名，之前只有菜单项没有 handler（点了没反应）
    app.add_handler(CommandHandler("agg", cmd_export))
    app.add_handler(CommandHandler("find", cmd_search))
    app.add_handler(CommandHandler("probe", cmd_exit))
    app.add_handler(CommandHandler("auto", cmd_auto))
    app.add_handler(CommandHandler("lock", cmd_lock))
    app.add_handler(CommandHandler("nodes", cmd_nodes))
    app.add_handler(CommandHandler("token", cmd_token))
    app.add_handler(CommandHandler("temp", cmd_temp))
    app.add_handler(CommandHandler("pshare", cmd_pshare))
    app.add_handler(CommandHandler("delnode", cmd_delnode))
    app.add_handler(CommandHandler("deadnodes", cmd_deadnodes))
    app.add_handler(CommandHandler("badnodes", cmd_deadnodes))
    app.add_handler(CommandHandler("collect", cmd_collect))
    app.add_handler(CommandHandler("auth", cmd_auth))
    app.add_handler(InlineQueryHandler(on_inline_query))
    app.add_handler(ChosenInlineResultHandler(on_chosen_inline_result))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    # Node 端独有功能补齐（/sort /share /refresh /rename /del /undo /menu /soon /speed /panel /merge）
    SA.set_deps(store=store, allowed=allowed)
    SS.set_deps(store=store, get_bot_username=get_bot_username)
    SR.set_deps(store=store, allowed=allowed, invalidate=invalidate_sub_cache)
    SG.set_deps(store=store, allowed=allowed)
    SAD.set_deps(store=store, allowed=allowed)
    import compat_ext as CE
    CE.attach(app)
    app.add_error_handler(on_error)
    return app
async def _startup_retry(step: str, factory, *, attempts: int = 5,
                         base_delay: float = 2.0, _sleep=None):
    """跑一个启动步骤，遇到「网络没通」退避重试。

    判据是「这不是 Telegram 的 API 错误」而不是「这是某个网络异常类」：
    实测不同 PTB 版本里 BadRequest / Conflict 的继承链会把 isinstance(NetworkError)
    命中，按类名判会白等 30 秒才报一个本来立刻就该报的错（比如 409：另一个实例
    正在 getUpdates）。API 错误一律立即抛出，让 journal 直接说真相。
    """
    from telegram.error import NetworkError

    sleeper = _sleep or asyncio.sleep

    # 实测这个 PTB 版本的继承链是反的：BadRequest < NetworkError < TelegramError，
    # 于是 isinstance(exc, NetworkError) 对参数错也成立，按继承判必然误伤。
    # 改成沿 MRO 比类名：API 错误（4xx/权限/冲突/限流）立即抛出，其余才算网络抖动。
    API_ERRORS = frozenset({
        "BadRequest", "Forbidden", "InvalidToken", "RetryAfter", "Conflict",
        "ChatMigrated", "PassportDecryptionError", "EndPointNotFound",
    })

    def transient(exc: BaseException) -> bool:
        if any(k.__name__ in API_ERRORS for k in type(exc).__mro__):
            return False
        return isinstance(exc, (NetworkError, asyncio.TimeoutError,
                                ConnectionError, OSError))

    for attempt in range(1, attempts + 1):
        try:
            return await factory()
        except BaseException as exc:  # noqa: BLE001 —— 分类在 transient 里做
            if isinstance(exc, asyncio.CancelledError) or not transient(exc):
                raise
            if attempt == attempts:
                log.error("启动步骤「%s」重试 %d 次仍失败: %s", step, attempts, exc)
                raise
            delay = base_delay * (2 ** (attempt - 1))
            log.warning("启动步骤「%s」第 %d/%d 次失败（%s: %s），%.0fs 后重试",
                        step, attempt, attempts, type(exc).__name__, exc, delay)
            await sleeper(delay)
    return None  # pragma: no cover


async def amain() -> None:
    app = build_app()
    runner = await start_http(app)
    refresh_task: asyncio.Task[None] | None = None
    warm_task: asyncio.Task[None] | None = None
    try:
        log.info("Bot starting...")
        await _startup_retry("initialize", app.initialize)
        await _startup_retry("start", app.start)
        await _startup_retry("register_commands", lambda: register_commands(app))
        check_command_table(app)
        # 加载授权名单（auth_users 表 → 内存镜像，供同步的 allowed() 使用）
        await reload_approved()
        log.info("授权名单已加载：%d 人（管理员 %d 人）", len(APPROVED_IDS), len(ADMIN_IDS))
        # 启动自愈：旧备份恢复/并发脚本会造出重复的 collect:// 指针，开服就收敛掉
        for _uid in sorted(set(ADMIN_IDS) | set(APPROVED_IDS)):
            try:
                _n = await collapse_collect_rows(int(_uid))
                if _n:
                    log.info("启动自愈：收敛 %d 条重复合集指针（user=%s）", _n, _uid)
            except Exception as _e:  # noqa: BLE001
                log.warning("启动自愈收敛合集指针失败（user=%s）: %s", _uid, _e)
        # 2026-11-27：fail-closed 的最后一道闸。既没管理员也没已审批用户时，
        # allowed() 对所有人返回 False，deny() 会给申请页但没人能批 ——
        # 与其线上静默变成「谁都不能用」，不如启动即失败并在 journal 里说清原因。
        if not ADMIN_IDS and not APPROVED_IDS:
            raise RuntimeError(
                "拒绝启动：ADMIN_IDS/ALLOWED_USER_IDS 为空，且库里没有任何已审批用户。"
                "请先在 .env 配置管理员 Telegram user id。"
            )
        refresh_task = asyncio.create_task(auto_refresh_loop(app))
        warm_task = asyncio.create_task(aggregate_warm_loop())
        # 启动后从官方自动校准真实 Bot Username，彻底杜绝跳错频道
        try:
            me = await app.bot.get_me()
            if me and me.username:
                get_bot_username(me)
                log.info("Bot username calibrated: @%s", CURRENT_BOT_USERNAME)
        except Exception as e:
            log.warning("Failed to calibrate bot username from API: %s", e)
        # 2026-11-27：起动阶段最后一次外部调用，网络抖动同样重试；
        # 409（另一个实例在 getUpdates）属于 API 错误，_startup_retry 会立刻抛。
        await _startup_retry(
            "start_polling",
            lambda: app.updater.start_polling(drop_pending_updates=True,
                                              allowed_updates=Update.ALL_TYPES),
        )
        # 2026-11-27：systemd stop/restart 会发 SIGTERM，原来没有 handler，
        # asyncio.run 被直接打断，finally 里的 updater.stop / store.close 都不执行。
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for _sig in (signal.SIGTERM, signal.SIGINT):
            with suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(_sig, stop_event.set)
        await stop_event.wait()
        log.info("收到停机信号，开始优雅退出…")
    finally:
        if refresh_task is not None:
            refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await refresh_task
        if warm_task is not None:
            warm_task.cancel()
            with suppress(asyncio.CancelledError):
                await warm_task
        # 2026-11-27：updater.stop() 原来缩进在上面那个 if 里，warm_task 正常时
        # 根本停不了轮询；store.close() 则从来没有调用过（连接池/线程不收）。
        with suppress(Exception):
            await app.updater.stop()
        with suppress(Exception):
            await app.stop()
        with suppress(Exception):
            await app.shutdown()
        with suppress(Exception):
            await close_shared_http()
        with suppress(Exception):
            await store.close()
        with suppress(Exception):
            await runner.cleanup()
if __name__ == "__main__":
    asyncio.run(amain())
