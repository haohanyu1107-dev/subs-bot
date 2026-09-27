from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import re
import time
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, quote_plus, urlparse

import aiohttp
from aiohttp import web
from telegram import (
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
    ALLOWED_USER_IDS,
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
)
from convert import (
    MAX_NODES_PER_SUB,
    apply_path_maps,
    apply_rules_to_nodes,
    detect_target_format,
    diff_snapshots,
    extract_share_links,
    fetch_subscription,
    format_bytes_gb,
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
    to_base64_sub,
    to_clash,
    to_egern,
    to_qx,
    to_share_links,
    to_singbox,
    to_surge,
)
from db import Store, nodes_of
import adblock_ext as AB
import routing_ext as RT
import auth_ext as AE
from subs_features import (
    ProbeResult,
    format_probe_report,
    parse_rule_command,
    probe_nodes,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("subs-bot")

store = Store()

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
_AGG_WARM_KINDS = ("clash", "singbox", "base64")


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
        ["🔢 重置编号", "♻️ 撤销删除"],
        ["🧩 单节点合集", "🧭 路径对应"],
        ["⚙️ 规则管理", "📶 延迟测试"],
        ["🔄 自动刷新", "🔑 重置令牌"],
        ["🛡 去广告", "🚦 分流规则"],
        ["🧩 格式列表", "👥 授权管理"],
        ["❓ 帮助菜单"],
    ],
    resize_keyboard=True,
)

HELP_TEXT = (
    "📌 支持直接发送任意数量的订阅链接\n"
    "📄 支持上传 <code>.txt</code> / <code>.log</code> / <code>.yaml</code> / <code>.yml</code> 文本文档自动识别订阅链接和节点\n"
    "♻️ 支持在回收站中恢复最近 30 天删除的订阅\n"
    "🤖 支持直接发送 <code>API 地址 + KEY</code> 测试 OpenAI 兼容接口可用性\n\n"
    "/s &lt;关键词&gt; 搜索订阅\n"
    "/g &lt;关键词或链接&gt; 搜索 GitHub 公开代码\n"
    "/o &lt;关键词&gt; 导出搜索结果\n"
    "/d &lt;关键词或链接&gt; 删除名称或链接匹配的订阅\n"
    "/i &lt;排序方式&gt; 切换内联排序\n"
    "/ai 批量测试 API 地址和 Key\n\n"
    "/rule - 管理订阅处理规则\n"
    "/ping - 测试订阅节点延迟\n"
    "/auto - 配置自动刷新和变化提醒\n"
    "/token - 重新生成订阅访问令牌\n"
    "/ad - 去广告开关（lite 精简 / full 全量 / off 关闭）\n"
    "/route - 分流规则开关（on 开启 / off 关闭）\n"
    "/anytls - anytls 兼容开关（keep 保留 / hide 隐藏，旧内核用 hide）\n"
    "/formats - 查看全部可用格式（按系统分类）\n"
    "/auth - 授权管理：谁能使用本机器人（管理员）\n\n"
    "主菜单可直接使用：规则管理、延迟测试、自动刷新、重置令牌。\n\n"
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


def allowed(user_id: int | None) -> bool:
    # 管理员（ALLOWED_USER_IDS）天然放行；其余看数据库里是否已获授权。
    # APPROVED_IDS 是 auth_users 表的内存镜像，启动时加载、审批时同步更新，
    # 这样 allowed() 保持同步调用（它被几十处业务代码依赖），无需改成 async。
    return bool(user_id) and (
        not ALLOWED_USER_IDS
        or int(user_id) in ALLOWED_USER_IDS
        or int(user_id) in APPROVED_IDS
    )


def is_admin(user_id: int | None) -> bool:
    """只有环境变量里指定的管理员能审批授权。"""
    return bool(user_id) and (not ALLOWED_USER_IDS or int(user_id) in ALLOWED_USER_IDS)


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
            await update.callback_query.answer("此 Bot 需要授权使用", show_alert=True)
        return True
    if update.effective_message:
        await update.effective_message.reply_html(text, reply_markup=kb, disable_web_page_preview=True)
    return True


def sub_token_url(token: str, kind: str = "clash") -> str:
    return f"{PUBLIC_BASE_URL}/sub/{token}/{kind}"


def sub_smart_url(token: str) -> str:
    """按客户端 UA 自动选择格式的单订阅地址。"""
    return f"{PUBLIC_BASE_URL}/sub/{token}"


def agg_url(user_id: int, kind: str = "clash") -> str:
    """聚合订阅地址：该用户全部订阅的节点合集，格式与单条订阅一致。"""
    return f"{PUBLIC_BASE_URL}/agg/{user_id}/{kind}"


def agg_smart_url(user_id: int) -> str:
    """按客户端 UA 自动选择格式的聚合订阅地址。"""
    return f"{PUBLIC_BASE_URL}/agg/{user_id}"


def collect_smart_url(user_id: int) -> str:
    """按客户端 UA 自动选择格式的单节点合集地址。"""
    return f"{PUBLIC_BASE_URL}/collect/{user_id}"


# 客户端格式别名：按钮、URL 和用户输入可能写 ClashMeta、sing-box、
# Quantumult X 等。后端渲染只认一组稳定的 kind；不归一化就会落进
# Clash 兜底，客户端导入后出现 0 节点或格式错误。
FORMAT_ALIASES: dict[str, str] = {
    "clash": "clash",
    "clashmeta": "clash",
    "clash-meta": "clash",
    "meta": "clash",
    "mihomo": "clash",
    "stash": "clash",
    "singbox": "singbox",
    "sing-box": "singbox",
    "sbox": "singbox",
    "base64": "base64",
    "v2ray": "base64",
    "v2rayng": "base64",
    "v2rayn": "base64",
    "nekobox": "base64",
    "shadowrocket": "shadowrocket",
    "sr": "shadowrocket",
    "rocket": "shadowrocket",
    "surge": "surge",
    "surgemac": "surge",
    "surge-mac": "surge",
    "surfboard": "surfboard",
    "loon": "loon",
    "qx": "qx",
    "quantumult": "qx",
    "quantumultx": "qx",
    "quantumult-x": "qx",
    "egern": "egern",
    "hiddify": "singbox",
    "karing": "clash",
    "cmfa": "clash",
    "flclash": "clash",
    "bettbox": "clash",
    "clashverge": "clash",
    "mihomoparty": "clash",
    "flclashpc": "clash",
    "uri": "base64",
    "anywhere": "singbox",
    "json": "singbox",
}


def normalize_format(kind: str | None, default: str = "clash") -> str:
    """把格式名归一化为 render_nodes / http_* 能稳定处理的 kind。"""
    key = re.sub(r"[\s_]+", "-", (kind or "").strip().lower()).strip("-")
    return FORMAT_ALIASES.get(key, FORMAT_ALIASES.get(key.replace("-", ""), default))


def format_key(kind: str | None) -> str:
    """规范化客户端 key，但保留 CMFA / Hiddify / v2rayNG 等客户端身份。"""
    return re.sub(r"[\s_]+", "-", (kind or "").strip().lower()).strip("-")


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


def format_label(kind: str) -> str:
    key = format_key(kind)
    for _group, items in AB.FORMAT_GROUPS:
        for item_key, label, _desc in items:
            if format_key(item_key) == key:
                return label
    return FORMAT_LABELS.get(normalize_format(key), kind)


def format_deeplink(kind: str, url: str, name: str = "订阅") -> str:
    """生成客户端一键导入深链；没有对应 scheme 时返回空串。"""
    key = format_key(kind)
    if key == "smart":
        return ""
    if key == "base64":
        return ""
    direct = AB.client_deeplink(key, url, name)
    if direct:
        return direct
    normalized = normalize_format(key)
    if normalized == "base64":
        return ""
    return AB.client_deeplink(normalized, url, name)


def short_open_markup(client: str, short: str) -> InlineKeyboardMarkup | None:
    """仅智能适配显示打开按钮；具体客户端链接只供复制或一键导入。"""
    if client != "smart":
        return None
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🌐 打开短链", url=short)],
    ])


def format_picker(
    *,
    title: str,
    action: str,
    target_id: int | str,
    back_action: str,
) -> tuple[str, InlineKeyboardMarkup]:
    """第一级菜单：先选设备平台，避免客户端平铺成一长列。"""
    lines = [
        f"🎯 <b>{html.escape(title)}</b>",
        "<i>先选择设备类型，再选择客户端。</i>",
    ]
    rows: list[list[InlineKeyboardButton]] = [[
        InlineKeyboardButton(
            "✨ 智能适配（推荐）",
            callback_data=f"{action}:{target_id}:smart",
        )
    ]]
    for platform, (group_name, items) in AB.FORMAT_PLATFORMS.items():
        lines.append("")
        lines.append(f"<b>{group_name}</b>")
        labels = " · ".join(html.escape(label) for _key, label, _desc in items)
        lines.append(f"<i>{labels}</i>")
        rows.append([
            InlineKeyboardButton(
                group_name,
                callback_data=f"{action}:{target_id}:platform:{platform}",
            )
        ])
    rows.append([InlineKeyboardButton("⬅️ 返回", callback_data=back_action)])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def format_platform_picker(
    *,
    title: str,
    action: str,
    target_id: int | str,
    platform: str,
    back_action: str,
) -> tuple[str, InlineKeyboardMarkup]:
    """第二级菜单：列出某平台的客户端。"""
    group_name, items = AB.FORMAT_PLATFORMS.get(
        platform,
        ("🧩 通用格式", AB.FORMAT_PLATFORMS["generic"][1]),
    )
    lines = [
        f"🎯 <b>{html.escape(title)}</b>",
        f"<b>{html.escape(group_name)}</b>",
        "<i>选择客户端，点一下即生成对应格式的链接。</i>",
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for key, label, desc in items:
        lines.append(f"· <b>{html.escape(label)}</b> <i>{html.escape(desc)}</i>")
        rows.append([
            InlineKeyboardButton(
                label,
                callback_data=f"{action}:{target_id}:{format_key(key)}",
            )
        ])
    rows.append([
        InlineKeyboardButton("⬅️ 返回平台", callback_data=back_action),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def progress_bar(used: float | None, total: float | None) -> str:
    if used is None or total is None or total <= 0:
        return "未知"
    # 「不限量」哨兵值下百分比没有意义（永远是 0%），交给调用方改写文案
    if is_unlimited_total(total):
        return "不限量"
    pct = max(0, min(100, int(used * 100 / total)))
    filled = pct // 10
    return f"[{'█' * filled}{'░' * (10 - filled)}] {pct}%"


def remain_traffic_gb(sub: dict[str, Any]) -> float | None:
    used = eff_used(sub)
    total = eff_total(sub)
    if used is None or total is None:
        return None
    # 「不限量」哨兵值（如 9999999999 GB）不能拿来做减法，否则剩下多少全失真
    if is_unlimited_total(total):
        return None
    return max(float(total) - float(used), 0.0)


def sort_key_remain(sub: dict[str, Any]) -> float:
    """列表按「剩余流量」排序的键。

    不限量的订阅排最前（返回正无穷），而不是被 9999999999 这种哨兵值顶到榜首
    却显示错误数字。
    """
    if eff_unlimited(sub):
        return float("inf")
    remain = remain_traffic_gb(sub)
    return remain if remain is not None else -1.0


# ── 手动覆盖（源站不给流量/到期时的兜底）────────────────────────
# 很多自建/分享类订阅根本没有 subscription-userinfo 头，也没有正文线索，
# 列表里只能显示「源站未提供流量与到期」。用户自己知道套餐额度，
# 允许手动设定总量/到期，并可用「不限量 / 不限时间」表示无限制。
MANUAL_UNLIMITED = -1.0  # manual_total 的哨兵：不限量


def manual_total_of(sub: dict[str, Any]) -> float | None:
    """用户手动设定的总量（GB）。返回 MANUAL_UNLIMITED 表示不限量。"""
    v = sub.get("manual_total")
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def manual_is_unlimited(sub: dict[str, Any]) -> bool:
    return manual_total_of(sub) == MANUAL_UNLIMITED


def manual_expire_of(sub: dict[str, Any]) -> int | None:
    """用户手动设定的到期时间戳。返回 -1 表示「不限时间」。"""
    v = sub.get("manual_expire")
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def manual_expire_unlimited(sub: dict[str, Any]) -> bool:
    return manual_expire_of(sub) == -1


def eff_total(sub: dict[str, Any]) -> float | None:
    """生效的总量：手动值优先于源站值。不限量时返回 None（由 *is_unlimited 判断）。"""
    m = manual_total_of(sub)
    if m == MANUAL_UNLIMITED:
        return None
    if m is not None:
        return m
    t = sub.get("traffic_total")
    return float(t) if t else None


def eff_unlimited(sub: dict[str, Any]) -> bool:
    """是否「不限量」：用户手动设的优先，其次是源站哨兵值。"""
    if manual_is_unlimited(sub):
        return True
    return is_unlimited_total(sub.get("traffic_total"))


def eff_used(sub: dict[str, Any]) -> float | None:
    """生效的已用量：手动值优先。"""
    m = sub.get("manual_used")
    if m is not None:
        try:
            return float(m)
        except (TypeError, ValueError):
            pass
    u = sub.get("traffic_used")
    return float(u) if u is not None else None


def eff_expire(sub: dict[str, Any]) -> int | None:
    """生效的到期时间戳：手动值优先。不限时间返回 None。"""
    m = manual_expire_of(sub)
    if m == -1:
        return None
    if m is not None and m > 0:
        return m
    e = sub.get("expire_at")
    return int(e) if e else None


def eff_expire_unlimited(sub: dict[str, Any]) -> bool:
    """是否「不限时间」：用户手动设的优先。"""
    if manual_expire_unlimited(sub):
        return True
    return False


def manual_badge(sub: dict[str, Any]) -> str:
    """手动设定项的提示标记，避免用户误以为是源站数据。"""
    if sub.get("manual_total") is not None or sub.get("manual_expire") is not None:
        return "✍️ "
    return ""


# ── 手动输入解析 ────────────────────────────────
_SIZE_UNITS = {
    "K": 1 / (1024 * 1024), "KB": 1 / (1024 * 1024),
    "M": 1 / 1024, "MB": 1 / 1024,
    "G": 1.0, "GB": 1.0, "GIB": 1.0,
    "T": 1024.0, "TB": 1024.0, "TIB": 1024.0,
    "P": 1024.0 * 1024, "PB": 1024.0 * 1024,
}


def parse_size_to_gb(text: str) -> float | None:
    """把 '500GB' / '1.5TB' / '2T' / '800' 解析成 GB 数值。"""
    m = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]{0,3})\s*", text or "")
    if not m:
        return None
    num = float(m.group(1))
    unit = (m.group(2) or "GB").upper()
    if unit not in _SIZE_UNITS:
        return None
    return num * _SIZE_UNITS[unit]


def parse_flow_input(text: str) -> dict[str, float] | None:
    """解析流量设定输入。

    支持：
      - ``500GB`` / ``1.5TB``          → 只设总量
      - ``已用 100GB`` / ``used 100G`` → 只设已用量
      - ``1TB 已用 100GB``             → 同时设两者
      - ``不限量`` / ``无限`` / ``unlimited`` → 不限量
    """
    raw = (text or "").strip()
    if not raw:
        return None
    if re.fullmatch(r"(不限量?|无限|无限制|unlimited|∞)", raw, re.I):
        return {"total": MANUAL_UNLIMITED}
    used_m = re.search(r"(?:已用|used)\s*[:：]?\s*([0-9.]+\s*[A-Za-z]{0,3})", raw, re.I)
    out: dict[str, float] = {}
    if used_m:
        used_gb = parse_size_to_gb(used_m.group(1))
        if used_gb is not None:
            out["used"] = used_gb
        rest = (raw[:used_m.start()] + raw[used_m.end():]).strip()
    else:
        rest = raw
    if rest:
        total_gb = parse_size_to_gb(rest)
        if total_gb is not None:
            out["total"] = total_gb
    return out or None


def parse_expire_input(text: str) -> int | None:
    """解析到期设定输入。

    支持：
      - ``2027-01-01`` / ``2027/1/1``   → 具体日期（当天 23:59:59 到期）
      - ``30天`` / ``30d`` / ``90 天``  → 从现在起算的天数
      - ``不限时间`` / ``长期`` / ``永久`` → 不限时间（返回 -1）

    注意：日期按**服务器本地时区**解释，与 format_expire() 的展示口径一致，
    否则用户填 2027-01-01 会显示成 2027-01-02（UTC 与本地差 5.5 小时时尤其明显）。
    """
    raw = (text or "").strip()
    if not raw:
        return None
    if re.fullmatch(r"(不限时间|不限|长期|长期有效|永久|永不过期|∞|unlimited)", raw, re.I):
        return -1
    m = re.fullmatch(r"([0-9]+)\s*(?:天|d|day|days)?", raw, re.I)
    if m and len(m.group(1)) <= 4:
        days = int(m.group(1))
        if 0 < days <= 36500:
            return int(time.time()) + days * 86400
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y年%m月%d日"):
        try:
            # 按本地时区解释（naive datetime 的 timestamp() 即为本地口径）
            dt = datetime.strptime(raw, fmt)
            # 到期时间取当天结束，符合机场惯例
            return int(dt.timestamp()) + 86399
        except ValueError:
            continue
    return None


def _expire_display(sub: dict[str, Any]) -> str:
    """到期展示文案，含「不限时间」与手动值提示。"""
    if eff_expire_unlimited(sub):
        return "不限时间"
    exp = eff_expire(sub)
    if not exp:
        return _expire_hint_of(sub) or "未知"
    return remain_text(exp)


def expire_line(sub: dict[str, Any]) -> str:
    """详情页「过期时间」一行的完整文案。"""
    if eff_expire_unlimited(sub):
        return "不限时间（手动设定）"
    exp = eff_expire(sub)
    if not exp:
        hint = _expire_hint_of(sub)
        return f"{hint}（取自订阅正文）" if hint else "未知（源站未提供）"
    prefix = "✍️ 手动设定: " if manual_expire_of(sub) else ""
    return f"{prefix}{format_expire(exp)}"


def _manual_flow_desc(sub: dict[str, Any]) -> str:
    """设置流量面板里的「当前值」说明。"""
    if manual_is_unlimited(sub):
        return "♾ 不限流量（手动设定）"
    m = manual_total_of(sub)
    if m is not None:
        used = eff_used(sub)
        used_txt = f"，已用 {hum_gb(used)}" if used else ""
        return f"{hum_gb(m)}{used_txt}（手动设定）"
    t = sub.get("traffic_total")
    if is_unlimited_total(t):
        return "不限量（机场哨兵值）"
    if t:
        used = eff_used(sub)
        used_txt = f"，已用 {hum_gb(used)}" if used else ""
        return f"{hum_gb(t)}{used_txt}（源站数据）"
    hint = flow_hint_text(sub, brief=True)
    if hint:
        return f"{hint}（取自订阅正文）"
    return "无（源站未提供）"


def total_display(sub: dict[str, Any]) -> str:
    """总量展示文案：哨兵值显示为「不限量」，其余显示实际额度。"""
    total = sub.get("traffic_total")
    if total is None:
        return "?"
    if is_unlimited_total(total):
        return "不限量"
    return hum_gb(total)


def hum_gb(val: float | None, compact: bool = False) -> str:
    """把 GB 数值按量级转成好读的单位（GB / TB / PB）。

    ``compact=True`` 去掉数字与单位间的空格，供内联搜索结果这类窄标题使用。
    """
    if val is None:
        return "?"
    v = float(val)
    if v >= 1024 * 1024:
        out = f"{v / 1024 / 1024:.2f} PB"
    elif v >= 1024:
        out = f"{v / 1024:.2f} TB"
    else:
        out = f"{v:.2f} GB"
    return out.replace(" ", "") if compact else out


def _hints_map(sub: dict[str, Any]) -> dict[str, Any]:
    raw = sub.get("hints_json")
    if not raw:
        return {}
    try:
        data = json.loads(raw) if isinstance(raw, str) else dict(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _expire_hint_of(sub: dict[str, Any]) -> str:
    """正文里提到的到期说法（「长期有效」等），标准头缺失时用。"""
    h = _hints_map(sub).get("expire_hint")
    return str(h).strip() if h else ""


def flow_hint_text(sub: dict[str, Any], brief: bool = False) -> str:
    """正文线索的简短描述：标准头缺失时用来替代「? GB」。

    ``brief=True`` 只给流量部分（按钮标题用，避免和第二段的到期信息重复）。
    """
    hints = _hints_map(sub)
    if not hints:
        return ""
    bits = []
    if hints.get("remain_hint"):
        bits.append(f"剩{hints['remain_hint']}")
    elif hints.get("total_hint"):
        bits.append(f"共{hints['total_hint']}")
    elif hints.get("used_hint"):
        bits.append(f"已用{hints['used_hint']}")
    if brief:
        return " · ".join(bits)
    if hints.get("expire_hint"):
        bits.append(f"至{hints['expire_hint']}")
    if hints.get("reset_days") is not None:
        bits.append(f"{hints['reset_days']}天后重置")
    return " · ".join(bits)


def list_button_label(idx: int, sub: dict[str, Any]) -> str:
    total = eff_total(sub)
    remain = remain_traffic_gb(sub)
    badge = manual_badge(sub)
    if eff_unlimited(sub):
        # 用户手动设的「不限量」，或机场用哨兵值表示不限量：显示已用（若有）而不是天文数字
        used = eff_used(sub)
        if used:
            remain_s = f"不限量·已用{hum_gb(used)}"
        else:
            remain_s = "不限量"
    elif remain is not None:
        remain_s = hum_gb(remain)
    else:
        # 标准头缺失时用正文线索，别让用户看到「? GB」这种无信息量标签
        hint = flow_hint_text(sub, brief=True)
        remain_s = hint or "? GB"
    exp = eff_expire(sub)
    now = int(time.time())
    if eff_expire_unlimited(sub):
        days = "不限时间"
        is_expired = False
        is_soon = False
    elif exp is None or exp <= 0:
        # 没有标准到期时间时，看正文线索里有没有「长期有效」之类
        hint_exp = _expire_hint_of(sub)
        days = hint_exp or "未知"
        is_expired = False
        is_soon = False
    else:
        delta = exp - now
        if delta < 0:
            days = "已过期"
            is_expired = True
            is_soon = False
        elif delta > 10 * 365 * 86400:
            days = "长期"
            is_expired = False
            is_soon = False
        else:
            days_num = max(0, delta // 86400)
            days = f"{days_num}天"
            is_expired = False
            is_soon = 0 <= delta <= 14 * 86400

    is_drained = remain is not None and remain <= 0.001
    if is_expired or is_drained:
        status_icon = "🔴"
    elif is_soon:
        status_icon = "🟠"
    else:
        status_icon = "🟢"

    name = str(sub.get("name") or "未命名").strip()
    label = f"{status_icon}#{idx} {badge}{name} [{remain_s}] {days}"
    return label[:64]


def sub_summary_line(idx: int, sub: dict[str, Any]) -> str:
    if eff_unlimited(sub):
        used = eff_used(sub)
        expire = _expire_display(sub)
        used_txt = f"已用 {hum_gb(used)} · " if used else ""
        why = "手动设定" if manual_is_unlimited(sub) else "机场未设流量上限"
        return (
            f"#{idx} <b>{html.escape(sub['name'])}</b>\n"
            f"{used_txt}不限量<i>（{why}）</i> · {html.escape(expire)}"
        )
    remain = remain_traffic_gb(sub)
    remain_s = hum_gb(remain)
    hint = flow_hint_text(sub)
    if remain is None and hint:
        exp = _expire_hint_of(sub)
        exp_txt = f" · {exp}" if exp else ""
        # 标准头缺失：显式说明数据来自正文，避免看起来像解析失败
        return (
            f"#{idx} <b>{html.escape(sub['name'])}</b>\n"
            f"流量：{html.escape(hint)}{html.escape(exp_txt)}<i>（取自订阅正文）</i>"
        )
    expire = remain_text(sub.get("expire_at"))
    return (
        f"#{idx} <b>{html.escape(sub['name'])}</b>\n"
        f"剩余流量 {html.escape(remain_s)} · {html.escape(expire)}"
    )


def detail_text(
    sub: dict[str, Any],
    idx: int,
    nodes: list[dict[str, Any]] | None = None,
) -> str:
    if nodes is None:
        nodes = nodes_of(sub)
    used = eff_used(sub)
    total = eff_total(sub)
    unlimited = eff_unlimited(sub)
    remain_traffic = None
    if used is not None and total is not None:
        remain_traffic = max(total - used, 0)

    # 采用可展开的引用块 (expandable blockquote)，直接展示全量节点，客户端可原生点击下拉展开
    # 为防极端大库（例如上千节点）撑爆 Telegram 单消息 4096 字符硬限制，安全展示前 60 个
    display_limit = 60
    display_nodes = nodes[:display_limit]
    node_lines = [
        f"• {html.escape(str(n.get('name') or '未命名'))}" for n in display_nodes
    ]
    if not node_lines:
        node_preview = "未解析到节点"
    else:
        if len(nodes) > display_limit:
            node_lines.append(f"\n<i>（前 {display_limit} 个已展示，点击下方按钮可翻页浏览全量 {len(nodes)} 个节点）</i>")
        node_preview = "\n".join(node_lines)

    err = sub.get("last_error")
    err_line = f"\n⚠️ 刷新错误: {html.escape(err)}" if err else ""
    hint = flow_hint_text(sub)
    hint_line = f"\n📝 正文线索: {html.escape(hint)}" if hint else ""
    lock_line = "\n🔒 名称已锁定（重命名后不会被源站标题覆盖）" if sub.get("name_locked") else ""
    manual_line = "\n✍️ 含手动设定值（不会被刷新覆盖）" if manual_badge(sub) else ""
    if unlimited:
        # 不限量：机场哨兵值或用户手动设定，别把 9999999999 GB 当真额度报出来
        why = "手动设定" if manual_is_unlimited(sub) else "机场未设流量上限"
        flow_line = f"流量详情: 已用 {html.escape(hum_gb(used))} / 不限量\n"
        prog_line = f"使用进度: 不限量（{why}）\n"
        remain_line = "剩余可用: 不限量\n"
    else:
        flow_line = f"流量详情: {html.escape(hum_gb(used))} / {html.escape(hum_gb(total))}\n"
        prog_line = f"使用进度: {html.escape(progress_bar(used, total))}\n"
        remain_line = f"剩余可用: {html.escape(hum_gb(remain_traffic))}\n"
    return (
        f"配置名称: {html.escape(sub['name'])}\n"
        f"订阅链接: {html.escape(sub['url'])}\n"
        f"{flow_line}"
        f"{prog_line}"
        f"{remain_line}"
        f"过期时间: {html.escape(expire_line(sub))}\n"
        f"剩余时间: {html.escape(_expire_display(sub))}\n"
        f"📡 节点列表 ({len(nodes)} 个，支持下拉展开):\n<blockquote expandable>{node_preview}</blockquote>"
        f"{hint_line}{manual_line}{lock_line}"
        f"{err_line}"
    )


def detail_keyboard(sub_id: int, page: int = 0, node_count: int = 0) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("🔗 本条订阅取短链", callback_data=f"sub:short:{sub_id}"),
        ],
        [
            InlineKeyboardButton("🔄 刷新订阅", callback_data=f"sub:refresh:{sub_id}:{page}"),
            InlineKeyboardButton("✏️ 重命名", callback_data=f"sub:rename:{sub_id}:{page}"),
        ],
        [
            InlineKeyboardButton("✍️ 设置流量", callback_data=f"sub:setflow:{sub_id}:{page}"),
            InlineKeyboardButton("📅 设置到期", callback_data=f"sub:setexp:{sub_id}:{page}"),
        ],
        [
            InlineKeyboardButton("📶 延迟测试", callback_data=f"sub:ping:{sub_id}"),
            InlineKeyboardButton("🔑 重置令牌", callback_data=f"sub:tokenask:{sub_id}"),
        ],
    ]
    if node_count > 0:
        rows.append([
            InlineKeyboardButton(f"📡 浏览全部节点 ({node_count}个)", callback_data=f"sub:vn:{sub_id}:{page}:0")
        ])
    rows.append([
        InlineKeyboardButton("🗑 删除订阅", callback_data=f"sub:delask:{sub_id}:{page}"),
        InlineKeyboardButton("⬅️ 返回列表", callback_data=f"sub:back:{page}"),
    ])
    return InlineKeyboardMarkup(rows)


def list_keyboard(page: int, total: int, page_size: int = 8, items: list[tuple[int, dict[str, Any]]] | None = None) -> InlineKeyboardMarkup:
    pages = max(1, (total + page_size - 1) // page_size)
    rows: list[list[InlineKeyboardButton]] = []
    if items:
        for display_idx, sub in items:
            rows.append([
                InlineKeyboardButton(
                    list_button_label(display_idx, sub),
                    callback_data=f"sub:open:{int(sub['id'])}:{page}",
                )
            ])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"list:page:{page-1}"))
    nav.append(InlineKeyboardButton(f"📄 {page+1}/{pages}", callback_data="noop"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"list:page:{page+1}"))
    rows.append(nav)
    rows.append([
        InlineKeyboardButton("🔢 跳转页", callback_data="list:jump"),
        InlineKeyboardButton("🔄 更新所有", callback_data="list:updateall"),
    ])
    rows.append([InlineKeyboardButton("🏠 主菜单", callback_data="list:home")])
    return InlineKeyboardMarkup(rows)


def pretty_host_name(url: str) -> str:
    """源站没给配置名时的兜底名称。

    直接拿 netloc 当名字会出现 ``cool.wa828324.workers.dev`` 这类无辨识度的
    长域名。这里去掉 www / 端口 / 通用子域前缀，保留最有辨识度的一段；
    机器生成的域名（含长数字串）则保留完整域名，否则无从区分是哪一个。
    """
    try:
        netloc = urlparse(url).netloc or ""
    except Exception:
        return "订阅"
    host = netloc.split("@")[-1].split(":")[0].strip().lower()
    if not host:
        return "订阅"
    host = re.sub(r"^www\.", "", host)
    labels = [x for x in host.split(".") if x]
    if not labels:
        return "订阅"
    # 纯 IP：保留完整地址（否则无从辨认）
    if re.fullmatch(r"[0-9.]+", host):
        return host
    generic = {
        "sub", "api", "app", "node", "cdn", "link", "share", "dl",
        "proxy", "www", "cool", "clash", "v2", "v1", "ss", "panel",
    }

    def _meaningless(lab: str) -> bool:
        # 通用前缀 / 单字符 / 纯数字段（8.8888.indevs.in）/ 长 hex，都不适合做名字
        return (
            lab in generic
            or len(lab) <= 1
            or re.fullmatch(r"[0-9]+", lab) is not None
            or re.fullmatch(r"[0-9a-f]{16,}", lab) is not None
        )

    # 去掉开头的无意义前缀（至少保留两段），供机器域名兜底使用
    stripped = list(labels)
    while len(stripped) > 2 and _meaningless(stripped[0]):
        stripped = stripped[1:]
    base = ".".join(stripped)[:24]
    picked = ""
    for lab in labels:
        if not _meaningless(lab):
            picked = lab
            break
    if not picked:
        return base
    # 机器生成的名字（长数字串 / 纯 hex）保留完整域名，否则区分不开
    if re.search(r"[0-9]{4,}", picked) or re.fullmatch(r"[0-9a-f]{8,}", picked):
        return base
    # 最左段本身就是主域时，连上顶级域更清楚（mxlsub.com）
    if labels[0] == picked and len(labels) >= 2 and len(labels[1]) <= 6 and not _meaningless(labels[1]):
        return f"{picked}.{labels[1]}"[:24]
    return picked[:24]


def looks_like_host_name(name: str | None) -> bool:
    if not name:
        return True
    n = name.strip().lower()
    if n in {"订阅", "sub", "subscription"}:
        return True
    if "." in n and " " not in n and not any("\u4e00" <= ch <= "\u9fff" for ch in n):
        return True
    return False


HINT_KEYS = ("remain_hint", "used_hint", "total_hint", "expire_hint", "reset_days")


def _hints_of(meta: dict[str, Any]) -> str:
    """把正文线索序列化后存进 DB（刷新失败时也能保留上次的线索）。"""
    picked = {k: meta.get(k) for k in HINT_KEYS if meta.get(k) not in (None, "")}
    return json.dumps(picked, ensure_ascii=False) if picked else ""


async def refresh_sub(user_id: int, sub: dict[str, Any], rename: bool = False) -> dict[str, Any]:
    nodes, meta, err = await fetch_subscription(sub["url"])
    fields: dict[str, Any] = {"last_error": err}
    if err:
        # 抓取失败只记录错误：节点、流量、到期和短码绑定都沿用上次成功结果。
        # with_nodes=False 的列表行没有 nodes_json，此时不要回写空值。
        if "nodes_json" in sub:
            fields["nodes_json"] = sub.get("nodes_json") or "[]"
    else:
        fields["nodes_json"] = json.dumps(nodes, ensure_ascii=False)
    # 手动设定过流量/到期的订阅：源站值不再覆盖（用户明确知道自己套餐）
    # 注意：仍要更新 traffic_* 作为「源站原始值」保留，展示层用 eff_* 优先取手动值，
    # 这样清除手动值时能立刻回退到源站数据，不需要再刷新一次。
    #
    # 失败时保留上次已知值：403/429/超时/500 只代表本次抓取失败，不能把
    # 客户端里的流量和到期时间清空。成功但源站确实没给字段时仍写入 None，
    # 允许元数据从「有」变成「无」，不会永久锁住旧套餐。
    if err:
        fields["traffic_used"] = sub.get("traffic_used")
        fields["traffic_total"] = sub.get("traffic_total")
        fields["expire_at"] = sub.get("expire_at")
    else:
        fields["traffic_used"] = meta.get("traffic_used")
        fields["traffic_total"] = meta.get("traffic_total")
        fields["expire_at"] = meta.get("expire_at")
    hints = _hints_of(meta)
    if hints:
        fields["hints_json"] = hints
    # 名称规则：
    #  1) 用户手动改名后锁定(name_locked)，任何来源都不再覆盖；
    #  2) 源站给了配置名 → 用于「刚添加」或「当前是域名兜底名」的情况；
    #  3) 源站没给配置名 → 把当前的域名兜底名美化成短名（cool.xxx.workers.dev → xxx）。
    profile_name = (meta.get("profile_name") or "").strip()
    cur_name = str(sub.get("name") or "").strip()
    if not sub.get("name_locked"):
        if profile_name and (rename or looks_like_host_name(cur_name)):
            fields["name"] = profile_name
        elif not profile_name and looks_like_host_name(cur_name):
            pretty = pretty_host_name(sub.get("url") or "")
            if pretty and pretty != cur_name:
                fields["name"] = pretty
    updated = await store.update_sub(user_id, int(sub["id"]), **fields)
    return updated or sub


async def nodes_with_rules(user_id: int, sub: dict[str, Any]) -> list[dict[str, Any]]:
    """Return stored nodes after this subscription's ordered rule pipeline."""

    rules = await store.list_subscription_rules(user_id, int(sub["id"]))
    return apply_rules_to_nodes(nodes_of(sub), rules)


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


async def run_latency_test(
    nodes: list[dict[str, Any]],
    timeout: float = 2.5,
) -> list[ProbeResult]:
    return await probe_nodes(nodes, timeout=timeout)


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
    old_snapshot = (
        previous_snapshot
        if previous_snapshot is not None
        else _snapshot(await nodes_with_rules(user_id, sub))
    )
    refreshed = await refresh_sub(user_id, sub)
    new_nodes = nodes_with_rules(user_id, refreshed)
    added, removed, renamed = diff_snapshots(old_snapshot, _snapshot(new_nodes))
    changed = bool(added or removed or renamed)
    lines = [f"🔄 <b>{html.escape(str(refreshed['name']))}</b> 已自动刷新"]
    if refreshed.get("last_error"):
        lines.append(f"⚠️ 错误：{html.escape(str(refreshed['last_error'])[:120])}")
    else:
        lines.append(f"节点数：{len(new_nodes)}")
    if changed:
        if added:
            lines.append(f"＋ 新增：{', '.join(added[:8])}")
        if removed:
            lines.append(f"－ 删除：{', '.join(removed[:8])}")
        if renamed:
            lines.append(f"✏️ 改名：{', '.join(renamed[:8])}")
    else:
        lines.append("节点没有变化。")
    return "\n".join(lines), changed


async def render_list(user_id: int, page: int = 0, sort_mode: str = "默认") -> tuple[str, InlineKeyboardMarkup]:
    subs = await store.list_subs(user_id, with_nodes=False)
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
    if mode == "hide":
        msg = (
            "🧬 <b>已隐藏 anytls 节点</b>\n\n"
            "<i>订阅里不再包含 anytls。旧内核（sing-box 1.11 及更早）"
            "现在可以正常导入整份配置。</i>"
        )
    else:
        msg = "🔬 <b>已恢复保留 anytls 节点</b>\n\n<i>需要 sing-box 1.12+ 或较新的 mihomo。</i>"
    await update.effective_message.reply_html(msg, reply_markup=MAIN_KB, disable_web_page_preview=True)


def anytls_panel_text(mode: str) -> str:
    """anytls 兼容面板（HTML）。"""
    hide = mode == "hide"
    return (
        "🧬 <b>anytls 节点兼容</b>\n"
        f"当前：<b>{'已隐藏 anytls' if hide else '保留 anytls（默认）'}</b>\n\n"
        "<b>为什么需要这个开关</b>\n"
        "<blockquote>anytls 是较新的协议，只有 <b>sing-box 1.12+</b> 或"
        "较新版本的 mihomo 支持。旧内核遇到它会直接报\n"
        "<code>unknown outbound type: anytls</code>\n"
        "并<b>拒绝加载整份配置</b> —— 一个节点拖垮整条订阅。</blockquote>\n\n"
        "<b>怎么选</b>\n"
        "· 客户端能正常导入 → <b>保持默认</b>（保留 anytls）\n"
        "· 导入报错 / 提示 unknown outbound type → 点下面的按钮<b>隐藏 anytls</b>\n\n"
        "<i>改完到客户端里「更新」一下订阅即可生效。你的其它节点不受影响。</i>"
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

async def cmd_formats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """格式清单：/formats"""
    if await deny(update):
        return
    await update.effective_message.reply_html(
        AB.formats_text(), reply_markup=MAIN_KB, disable_web_page_preview=True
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
        exp = sub.get("expire_at")
        if not exp:
            continue
        if 0 <= exp - now <= 14 * 86400:
            soon.append((i, sub))
    if not soon:
        nav = [[
            InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
            InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
        ]]
        await update.effective_message.reply_text(
            "🟠 临期列表为空，当前没有 14 天内到期的订阅。",
            reply_markup=InlineKeyboardMarkup(nav),
        )
        return
    text = f"🟠 <b>临期列表 共{len(soon)}个 | 第1/1页</b>"
    kb = list_keyboard(0, len(soon), 8, soon)
    await update.effective_message.reply_html(text, reply_markup=kb)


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
            InlineKeyboardButton("✅ 确认更新", callback_data="upd:run"),
            InlineKeyboardButton("❌ 取消", callback_data="upd:cancel"),
        ]
    ])
    await update.effective_message.reply_text(
        f"您是否要更新 {n} 条订阅？",
        reply_markup=keyboard,
    )


async def run_update_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """执行批量更新，发送结果文件并统计失效订阅。"""
    user_id = update.effective_user.id
    subs = await store.list_subs(user_id)
    valid, drained, expired, failed = [], [], [], []
    for sub in subs:
        updated = await refresh_sub(user_id, sub, rename=True)
        if updated.get("last_error"):
            failed.append(updated)
        elif updated.get("traffic_total") and remain_traffic_gb(updated) == 0:
            drained.append(updated)
        elif updated.get("expire_at") and int(updated["expire_at"]) < int(time.time()):
            expired.append(updated)
        else:
            valid.append(updated)
    # 生成结果文件
    def _fmt_rows(rows: list[dict[str, Any]]) -> str:
        out = []
        for s in rows:
            out.append(f"#{s['id']} {s['name']} {s['url']}")
        return "\n".join(out) or "(无)"
    files = [
        ("valid_subs.txt", f"有效订阅 ({len(valid)})\n{_fmt_rows(valid)}"),
        ("failed_subs.txt", f"失效订阅 ({len(failed)})\n{_fmt_rows(failed)}"),
        ("update_report.txt", (
            f"更新完成\n有效: {len(valid)}\n耗尽: {len(drained)}\n"
            f"过期: {len(expired)}\n失败: {len(failed)}"
        )),
    ]
    for name, content in files:
        doc = InputFile(content.encode("utf-8"), filename=name)
        await context.bot.send_document(chat_id=user_id, document=doc)
    stats = f"有效:{len(valid)} | 耗尽:{len(drained)} | 过期:{len(expired)} | 失败:{len(failed)}"
    if failed:
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🗑 删除失效订阅", callback_data="upd:delfailed"),
                InlineKeyboardButton("↩️ 暂不删除", callback_data="upd:keepfailed"),
            ],
            [
                InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
                InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
            ],
        ])
        await context.bot.send_message(
            chat_id=user_id,
            text=f"{stats}\n\n检测到 {len(failed)} 条失效订阅，是否从订阅列表中删除？",
            reply_markup=keyboard,
        )
    else:
        await context.bot.send_message(chat_id=user_id, text=stats, reply_markup=MAIN_KB)
        text_list, kb_list = await render_list(user_id, 0)
        await context.bot.send_message(chat_id=user_id, text=text_list, reply_markup=kb_list, parse_mode=ParseMode.HTML)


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
    """聚合订阅面板：按系统给出该用户全部订阅的合并链接。

    原先这里只丢 Clash + Base64 两条链接，末尾还给一个裸短链码（`/s/<code>`
    的 code 部分），用户拿到没法直接用 —— 现在改为按系统分类的完整链接，
    且每条都带客户端深链，点一下直接唤起 App 导入。
    """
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

    total = len(nodes)

    # 各系统的推荐格式：同一份节点，不同客户端吃不同格式
    # （安卓/iOS 段优先给对应客户端原生格式，电脑段给 Clash / sing-box / Base64）
    lines = [
        "📦 <b>聚合订阅</b>",
        f"<i>你全部订阅的合并节点 · 共 {total} 个</i>",
        "",
        "<i>同一条链接始终指向最新合集，新增订阅后无需换链接。</i>",
    ]

    systems = [
        ("📱 安卓 · 手机 / 平板", [
            ("clash", "Clash Meta", "Mihomo 内核 · 协议最全"),
            ("singbox", "Sing-box", "SFA · 官方配置"),
            ("base64", "V2Ray / Base64", "v2rayNG · NekoBox"),
            ("surfboard", "Surfboard", "Surge 兼容 · 支持自动更新"),
        ]),
        ("🍎 苹果 · iPhone / iPad", [
            ("shadowrocket", "小火箭", "Shadowrocket · base64 订阅"),
            ("surge", "Surge", "分段配置"),
            ("qx", "Quantumult X", "圈X 分段配置"),
            ("loon", "Loon", "分段配置"),
            ("stash", "Stash", "Clash 系"),
            ("egern", "Egern", "高级客户端"),
        ]),
        ("💻 电脑 · Windows / macOS / Linux", [
            ("clash", "Clash Meta", "Clash Verge · Mihomo Party"),
            ("singbox", "Sing-box", "JSON 结构"),
            ("base64", "V2Ray / Base64", "v2rayN"),
        ]),
    ]

    # 短链统一指向聚合地址；同格式复用同一条短链，避免每次点按钮都塞一条新记录
    seen: dict[str, str] = {}
    for group_name, items in systems:
        lines.append("")
        lines.append(f"<b>{group_name}</b>")
        for kind, label, desc in items:
            target = agg_url(user_id, kind)
            if kind not in seen:
                code = await store.create_short(user_id, target)
                seen[kind] = f"{PUBLIC_BASE_URL}/s/{code}"
            url = seen[kind]
            lines.append(f"· <b>{label}</b> <i>{desc}</i>")
            lines.append(f"<code>{html.escape(url)}</code>")
            dl = AB.client_deeplink(kind, url, "聚合订阅")
            if dl:
                lines.append(f'<a href="{html.escape(dl, quote=True)}">　📲 打开 {html.escape(label)} 导入</a>')

    lines.append("")
    lines.append("<i>💡 点上面的「📲 打开 … 导入」会直接唤起客户端；"
                 "也可以复制链接手动添加。</i>")

    kb_rows = []
    seen_urls: set[str] = set()
    for group_name, items in systems:
        for kind, label, desc in items:
            url = seen.get(kind)
            if url and url not in seen_urls:
                seen_urls.add(url)
                kb_rows.append([InlineKeyboardButton(f"🌐 打开 {label}", url=url)])

    await update.effective_message.reply_html(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(kb_rows) if kb_rows else MAIN_KB,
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
        await update.effective_message.reply_text(f"✅ 内联排序已切换为：{args}", reply_markup=MAIN_KB)
        return
    if context.user_data is not None:
        context.user_data["await"] = "inline_sort"
    current = (context.user_data or {}).get("sort_mode", "默认")
    await update.effective_message.reply_text(
        f"当前排序：{current}\n请发送新的排序方式（默认 / 流量 / 到期 / 名称）。",
        reply_markup=MAIN_KB,
    )


async def cmd_api_test(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    if context.user_data is not None:
        context.user_data["await"] = "api_test"
    await update.effective_message.reply_text(
        "🧪 API 批量测试\n请发送要测试的 API 地址和 Key，每行一组：\n地址|Key",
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
        context.user_data["await"] = "rule_sub"
    await update.effective_message.reply_html(
        _rule_help()
        + "\n\n请先发送要配置的订阅编号，例如：<code>1</code>",
        reply_markup=MAIN_KB,
    )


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
        nodes = await nodes_with_rules(user_id, target)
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
                format_probe_report(results),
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
            if not args[2].isdigit():
                await update.effective_message.reply_text(
                    "间隔必须是 15 到 10080 之间的整数分钟。",
                    reply_markup=MAIN_KB,
                )
                return
            interval = int(args[2])
        if interval < 15 or interval > 10080:
            await update.effective_message.reply_text(
                "间隔必须是 15 到 10080 之间的整数分钟。",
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
    subs = await store.list_subs(user_id, with_nodes=False)
    lines = ["🔄 <b>自动刷新</b>", "默认关闭，避免产生额外流量。", ""]
    if not subs:
        lines.append("暂无订阅。")
    for index, sub in enumerate(subs[:30], start=1):
        refresh = await store.get_subscription_refresh(user_id, int(sub["id"]))
        state = "已开启" if refresh and refresh.get("enabled") else "已关闭"
        interval = int(refresh.get("interval_minutes") or 60) if refresh else 60
        lines.append(f"{index}. {html.escape(str(sub['name']))} · {state} · {interval} 分钟")
    lines.extend(
        [
            "",
            "用法：<code>/auto 1 on 60</code>",
            "即订阅 1，开启自动刷新，每 60 分钟检查一次。",
            "关闭：<code>/auto 1 off</code>",
        ]
    )
    await update.effective_message.reply_html(
        "\n".join(lines), reply_markup=MAIN_KB, disable_web_page_preview=True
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
            context.user_data["await"] = "token_sub"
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
        f"旧链接已失效。\n\n"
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
    await update.effective_message.reply_text(
        f"📦 搜索导出完成：{len(hits)} 个订阅，{len(nodes)} 个节点\\n"
        f"{PUBLIC_BASE_URL}/agg/{update.effective_user.id}/clash",
        reply_markup=MAIN_KB,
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


def _collect_placeholder(user_id: int) -> dict[str, Any]:
    """合集是一个「本地订阅」占位记录，节点存在 temp_nodes 里。"""
    now = int(time.time())
    return {
        "id": 0, "user_id": user_id, "name": COLLECT_NAME,
        "url": COLLECT_URL, "token": "collect", "expire_at": None,
        "traffic_used": None, "traffic_total": None,
        "nodes_json": "[]", "last_error": None,
        "created_at": now, "updated_at": now,
    }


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
        else:
            skipped += 1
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
    return dedup_nodes(out)


async def ensure_collect_sub(user_id: int) -> dict[str, Any] | None:
    """确保合集在订阅列表里存在；没有节点时返回 None。"""
    rows = await store.list_temp(user_id)
    if not rows:
        return None
    subs = await store.list_subs(user_id, with_nodes=False)
    for s in subs:
        if s["url"] == COLLECT_URL:
            return s
    return await store.add_sub(user_id, COLLECT_NAME, COLLECT_URL)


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
    lines = [
        f"🧩 <b>{COLLECT_NAME}</b>",
        f"<i>共 {len(nodes)} 个节点（原始 {len(rows)} 条，已自动去重）</i>\n",
        "<i>选择客户端后生成对应格式的固定链接；新增节点后无需换链接。</i>",
    ]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎯 选择客户端格式", callback_data="collect:pick")],
        [InlineKeyboardButton("📋 节点清单", callback_data="collect:list"),
         InlineKeyboardButton("🗑 清空合集", callback_data="collect:clear")],
        [InlineKeyboardButton("🏠 主菜单", callback_data="list:home")],
    ])
    await update.effective_message.reply_html("\n".join(lines), reply_markup=kb, disable_web_page_preview=True)
    _ = sub


async def http_collect(request: web.Request) -> web.Response:
    """合集下载入口：/collect/<user_id>/<kind>"""
    user_id = int(request.match_info["user_id"])
    # 授权检查：管理员 + 已批准用户可下载；被收回授权后其订阅链接立即失效
    if not allowed(user_id):
        return web.Response(status=403, text="forbidden")
    raw_kind = request.match_info.get("kind", "")
    kind = normalize_format(detect_target_format(request.headers.get("User-Agent", ""), raw_kind))
    nodes = await collect_nodes(user_id)
    nodes = filter_anytls(nodes, await anytls_mode_of(user_id))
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
    body = render_nodes(nodes, kind, f"{PUBLIC_BASE_URL}{request.path}")
    # ⚠️ 顺序决定规则优先级：分流先注入、去广告后注入 → 去广告排最前。
    #    反过来会让国内广告域（也在 route-cn 名单里）先命中直连，广告拦不住。
    body = apply_route(body, kind, await route_mode_of(user_id))
    body = apply_ad(body, kind, await ad_mode_of(user_id))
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
    if not nodes_of(sub):
        sub = await refresh_sub(user_id, sub)
    nodes = await nodes_with_rules(user_id, sub)
    await update.effective_message.reply_html(
        detail_text(sub, idx, nodes),
        reply_markup=detail_keyboard(int(sub["id"]), page, len(nodes)),
        disable_web_page_preview=True,
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    text = (update.effective_message.text or "").strip()
    user_id = update.effective_user.id
    if not text:
        return

    # ── 交互状态机 ─────────────────────────────────
    state = context.user_data.get("await") if context.user_data else None
    # ReplyKeyboard 菜单按钮优先级最高：点击菜单时取消正在等待的输入。
    menu_texts = {
        "📦 订阅列表", "📋 订阅列表", "订阅列表", "⏳ 临期列表", "🟠 临期列表",
        "临期列表", "🔗 短链", "短链", "📦 导出", "📤 导出链接", "导出", "导出链接",
        "📦 聚合订阅", "聚合订阅",
        "🔄 更新所有", "更新所有", "🔢 重置编号", "重置编号", "♻️ 撤销删除", "撤销删除",
        "🧭 路径对应", "路径对应", "❓ 帮助菜单", "帮助菜单", "帮助",
        "🧩 单节点合集", "单节点合集", "合集", "⚙️ 规则管理", "规则管理",
        "📶 延迟测试", "延迟测试", "🔄 自动刷新", "自动刷新",
        "🔑 重置令牌", "重置令牌",
        "🛡 去广告", "去广告",
        "🚦 分流规则", "分流规则", "分流",
        "🧩 格式列表", "格式列表", "格式",
        "👥 授权管理", "授权管理", "授权",
    }
    if state and text in menu_texts and context.user_data is not None:
        context.user_data.pop("await", None)
        state = None

    if text.lower() in ("取消", "/cancel", "cancel", "退出"):
        if state and context.user_data is not None:
            context.user_data.pop("await", None)
            await update.effective_message.reply_text("已取消当前操作。", reply_markup=MAIN_KB)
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
            + detail_text(updated, idx, nodes),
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
        updated = await store.update_sub(user_id, sub_id, **fields)
        if not updated:
            await update.effective_message.reply_text("❌ 订阅不存在或已被删除。", reply_markup=MAIN_KB)
            return
        nodes = await nodes_with_rules(user_id, updated)
        subs = await store.list_subs(user_id)
        idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == sub_id), sub_id)
        await update.effective_message.reply_html(
            f"✅ <b>流量已设定</b>\n\n" + detail_text(updated, idx, nodes),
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
            f"✅ <b>到期时间已设定</b>\n\n" + detail_text(updated, idx, nodes),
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
        results = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if "|" in line:
                api_url, _, key = line.partition("|")
            else:
                parts = line.split()
                api_url, key = (parts[0], parts[1]) if len(parts) >= 2 else ("", "")
            api_url = api_url.strip().rstrip("/")
            key = key.strip()
            if not re.match(r"^https?://", api_url) or not key:
                results.append("⚠️ 格式错误：请用 API地址|Key（每行一组）")
                continue
            # 兼容 OpenAI 兼容服务：优先探测 /v1/models，根地址则自动补路径。
            probe_url = api_url if api_url.rstrip("/").endswith(("/models", "/chat/completions")) else api_url + "/v1/models"
            t0 = time.time()
            try:
                timeout = aiohttp.ClientTimeout(total=15)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(
                        probe_url,
                        headers={"Authorization": f"Bearer {key}", "X-API-Key": key},
                    ) as resp:
                        elapsed = time.time() - t0
                        status = resp.status
                        body = (await resp.text())[:120].replace("\n", " ")
                # 不回显 Key；只展示状态、延迟和有限响应摘要。
                mark = "✅" if 200 <= status < 300 else "❌"
                results.append(f"{mark} {api_url} → HTTP {status} ({elapsed:.1f}s) {body}")
            except Exception as exc:
                elapsed = time.time() - t0
                results.append(f"❌ {api_url} → {type(exc).__name__} ({elapsed:.1f}s)")
        if not results:
            await update.effective_message.reply_text("未解析到任何 API 地址和 Key。", reply_markup=MAIN_KB)
            return
        await update.effective_message.reply_text("\n".join(results[:20]), reply_markup=MAIN_KB)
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
        context.user_data["await"] = "rule_edit"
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
            f"✅ 短链已生成\n<code>{html.escape(short)}</code>\n\n"
            f'<a href="{html.escape(short, quote=True)}">🌐 点击打开短链</a>',
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🌐 打开短链", url=short)],
                [InlineKeyboardButton("🏠 主菜单", callback_data="list:home")],
            ]),
            disable_web_page_preview=True,
        )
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
                    await store.update_sub(user_id, int(sub["id"]), name=name)
                sub = await refresh_sub(user_id, sub, rename=not bool(name))
                subs = await store.list_subs(user_id)
                idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == int(sub["id"])), 1)
                await update.effective_message.reply_html(
                    f"🔄 <b>订阅已存在，已为您自动更新！</b>\n\n#{idx} <b>{html.escape(sub['name'])}</b>\n节点数: {len(nodes_of(sub))}",
                    reply_markup=MAIN_KB,
                )
                return

            sub = await store.add_sub(user_id, name or pretty_host_name(url), url)
            sub = await refresh_sub(user_id, sub, rename=not bool(name))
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
        existing_subs = await store.list_subs(user_id, with_nodes=False)
        existing_url_map = {s["url"].rstrip("/"): s for s in existing_subs}

        for url in urls:
            clean_url = url.rstrip("/")
            if clean_url in existing_url_map:
                old_sub = existing_url_map[clean_url]
                refreshed = await refresh_sub(user_id, old_sub, rename=True)
                updated_list.append(f"{refreshed['name']} ({len(nodes_of(refreshed))} 节点)")
            else:
                name = pretty_host_name(url)
                sub = await store.add_sub(user_id, name, url)
                sub = await refresh_sub(user_id, sub, rename=True)
                added.append(f"{sub['name']} ({len(nodes_of(sub))} 节点)")

        msg_lines = []
        if added:
            msg_lines.append("✅ 已添加新增订阅:\n" + "\n".join(added))
        if updated_list:
            msg_lines.append("🔄 检测到重复订阅，已为您自动更新:\n" + "\n".join(updated_list))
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
        lines.append(f"<b>Clash</b>\n<code>{html.escape(PUBLIC_BASE_URL + '/collect/' + str(user_id) + '/clash')}</code>\n")
        lines.append(f"<b>Base64</b>\n<code>{html.escape(PUBLIC_BASE_URL + '/collect/' + str(user_id) + '/base64')}</code>\n")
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

    user_id = update.effective_user.id
    existing_urls = {sub["url"] for sub in await store.list_subs(user_id, with_nodes=False)}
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
            fields: dict[str, Any] = {"nodes_json": json.dumps(parsed_nodes[:MAX_IMPORTED_NODES], ensure_ascii=False)}
            if json_meta.get("traffic_total"):
                fields["traffic_total"] = json_meta["traffic_total"]
                fields["traffic_used"] = json_meta.get("traffic_used")
            if json_meta.get("expire"):
                fields["expire_at"] = json_meta["expire"]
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
                    created.append((f"{updated['name']} (已更新)", len(nodes_of(updated))))
                except Exception:
                    skipped += 1
                continue
            name = pretty_host_name(url)
            try:
                sub = await store.add_sub(user_id, name, url)
                updated = await refresh_sub(user_id, sub, rename=True)
                if updated.get("last_error"):
                    failures.append(f"{name}: {updated["last_error"]}")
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
            f"<code>{html.escape(PUBLIC_BASE_URL + '/collect/' + str(user_id) + '/clash')}</code>"
        )
    if skipped:
        lines.append(f"已跳过重复订阅：{skipped} 条")
    if failures:
        lines.append("失败：" + "；".join(html.escape(item) for item in failures[:8]))
    if not created and not temp_count and not failures and not skipped:
        lines.append("未识别到订阅或节点内容。")
    await status.edit_text("\n".join(lines), reply_markup=MAIN_KB, parse_mode=ParseMode.HTML)


async def _auth_notify_admins(context: ContextTypes.DEFAULT_TYPE, text: str, kb=None) -> None:
    for admin_id in sorted(ALLOWED_USER_IDS):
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
            await q.answer("你已经有使用权限了", show_alert=True)
            return
        fresh = False
        if act == "req":
            name, username = AE.display_name(update_user_of(q))
            try:
                fresh = await store.auth_request(user_id, name, username)
            except Exception as exc:  # noqa: BLE001
                log.warning("登记申请失败: %s", exc)
        rec = await store.auth_get(user_id)
        await q.answer("申请已提交，请等待管理员处理" if fresh else ("申请已在队列中" if act == "req" else "状态已刷新"))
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
        await q.answer("仅管理员可操作", show_alert=True)
        return

    if act in ("ok", "no") and target:
        rec = await store.auth_decide(target, act == "ok", user_id)
        if not rec:
            await q.answer("该申请已处理过了", show_alert=True)
            return
        await reload_approved()
        if act == "ok":
            await _auth_notify_user(context, target, AE.approved_notice())
            await q.answer("已批准")
        else:
            await _auth_notify_user(context, target, AE.rejected_notice())
            await q.answer("已拒绝")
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
            await q.answer("该用户不在授权列表", show_alert=True)
            return
        await reload_approved()
        await _auth_notify_user(context, target, AE.revoked_notice())
        await q.answer("已收回授权")
        pending = await store.auth_list("pending")
        approved = await store.auth_list("approved")
        with suppress(Exception):
            await q.edit_message_text(
                AE.panel_text(pending, approved), parse_mode=ParseMode.HTML,
                reply_markup=AE.panel_markup(pending, approved), disable_web_page_preview=True,
            )
        return

    if act == "re":
        await q.answer("已刷新")
        await _auth_send_panel(context, q.message.chat_id if q.message else user_id)
        return

    await q.answer("未知操作", show_alert=True)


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
    q = update.callback_query
    if not q:
        return
    data = q.data or ""
    user_id = update.effective_user.id if update.effective_user else 0

    # ── 授权认证：申请人（尚未授权）也要能点「申请使用 / 刷新状态」，
    #    所以必须排在下面的白名单拦截之前 ──────────────────────────────────────
    if data.startswith("auth:"):
        await handle_auth_callback(q, context, data, user_id)
        return

    # ── 公开私密分享领取：任何人均可参与，不受管理员白名单拦截 ─────────────────────
    if data.startswith("share:c:"):
        code = data.split(":")[-1]
        ok, msg, share = await store.claim_share(code, user_id)
        if not ok:
            await q.answer(msg, show_alert=True)
            if share and (share["claimed_count"] >= share["max_views"] or share["expire_at"] < int(time.time())):
                with suppress(Exception):
                    await q.edit_message_text(
                        f"🔒 <b>私密分享已失效</b>\n\n原因: {msg}\n来自: {html.escape(share.get('sender_name') or '用户')}",
                        parse_mode=ParseMode.HTML,
                    )
            return

        # 成功：尝试通过私聊把内容发给他 (各字段独立隔离灰框，轻触即可单独复制)
        sent_pm = False
        pm_err = ""
        split_body = format_split_share_content(share["content"])
        pm_text = (
            "🎁 <b>您领取的私密分享内容如下：</b>\n"
            f"👤 来自: {html.escape(share.get('sender_name') or '用户')}\n\n"
            f"{split_body}\n\n"
            "<i>💡 轻触上方灰底内容即可直接复制。</i>"
        )
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=pm_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            sent_pm = True
        except Exception as e:
            pm_err = str(e)

        bot_user = get_bot_username(context.bot)
        if sent_pm:
            alert_msg = (
                f"🎁 领取成功！\n\n"
                f"内容已私信送达 @{bot_user}，轻触私信灰底框即可一键复制！\n\n"
                f"预览：\n{share['content']}"
            )
        else:
            alert_msg = (
                f"🎁 领取成功！\n\n"
                f"{share['content']}\n\n"
                f"💡 建议先去 @{bot_user} 发送 /start 启用私聊，以后领取自动送达私聊可直接复制！"
            )

        # 截断防超过 Telegram 弹窗字数限制
        await q.answer(alert_msg[:190], show_alert=True)

        # 原地更新卡片进度
        claimed = share["claimed_count"]
        max_v = share["max_views"]
        sender = share.get("sender_name") or "用户"
        target_uid = share.get("target_user_id")

        if claimed >= max_v:
            new_text = (
                "🔒 <b>私密分享 (已领完)</b>\n\n"
                f"👤 来自: {html.escape(sender)}\n"
                f"📦 份数: <code>{claimed}/{max_v}</code> (已满)\n"
                "<i>此分享已全部被领取。</i>"
            )
            with suppress(Exception):
                await q.edit_message_text(
                    new_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔒 已领完", callback_data="noop")]
                    ]),
                )
        else:
            new_text = (
                "🔒 <b>私密分享</b>\n\n"
                f"👤 来自: {html.escape(sender)}\n"
                f"📦 份数: <code>{claimed}/{max_v}</code>\n"
            )
            if target_uid:
                new_text += f"🎯 指定接收人: <code>{target_uid}</code>\n"
            new_text += "\n<i>点击下方按钮即可进入 Bot 领取。</i>"
            with suppress(Exception):
                await q.edit_message_text(
                    new_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton(f"🎁 领取 ({claimed}/{max_v})", callback_data=f"share:c:{code}")]
                    ]),
                )
        return

    # 管理员白名单拦截（其余管理指令如删除、刷新、导出必须经过授权）
    if await deny(update):
        return

    await q.answer()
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
            context.user_data["await"] = "list_jump"
        await q.message.reply_text("🔢 请输入要跳转的页码数字（如 2）。")
        return
    if data == "path:add":
        if context.user_data is not None:
            context.user_data["await"] = "path_add"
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
    if data.startswith("rule:open:"):
        sub_id = int(data.split(":")[-1])
        text_out, keyboard = await render_rules(user_id, sub_id)
        with suppress(Exception):
            await q.edit_message_text(
                text_out,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        return
    if data.startswith("rule:preview:"):
        sub_id = int(data.split(":")[-1])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.answer("订阅不存在", show_alert=True)
            return
        nodes = await nodes_with_rules(user_id, sub)
        names = [str(node.get("name") or "未命名") for node in nodes[:30]]
        preview = "\n".join(f"• {html.escape(name)}" for name in names) or "规则过滤后没有剩余节点。"
        with suppress(Exception):
            await q.edit_message_text(
                f"🧪 <b>规则预览</b> · {len(nodes)} 个节点\n\n{preview}",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ 返回规则", callback_data=f"rule:open:{sub_id}")]]
                ),
            )
        return
    if data.startswith("rule:clear:"):
        sub_id = int(data.split(":")[-1])
        await store.clear_subscription_rules(user_id, sub_id)
        text_out, keyboard = await render_rules(user_id, sub_id)
        with suppress(Exception):
            await q.edit_message_text(
                text_out,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        return
    if data.startswith("rule:del:"):
        _, _, sub_raw, rule_raw = data.split(":", 3)
        sub_id = int(sub_raw)
        await store.delete_subscription_rule(user_id, sub_id, int(rule_raw))
        text_out, keyboard = await render_rules(user_id, sub_id)
        with suppress(Exception):
            await q.edit_message_text(
                text_out,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        return
    if data.startswith("sub:ping:"):
        sub_id = int(data.split(":")[-1])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.answer("订阅不存在", show_alert=True)
            return
        nodes = await nodes_with_rules(user_id, sub)
        if not nodes:
            await q.answer("没有可测试节点", show_alert=True)
            return
        await q.edit_message_text("📶 正在测试节点延迟，请稍候…")
        try:
            results = await run_latency_test(nodes)
            await q.edit_message_text(
                format_probe_report(results),
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ 返回订阅", callback_data=f"sub:open:{sub_id}:0")]]
                ),
                disable_web_page_preview=True,
            )
        except Exception as exc:
            await q.edit_message_text(f"测试失败：{html.escape(str(exc))}")
        return
    if data.startswith("sub:auto:"):
        sub_id = int(data.split(":")[-1])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.answer("订阅不存在", show_alert=True)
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
        await q.answer("已开启自动刷新" if not enabled else "已关闭自动刷新")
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
    if data.startswith("sub:tokenask:"):
        sub_id = int(data.split(":")[-1])
        sub = await store.get_sub(user_id, sub_id)
        if not sub:
            await q.answer("订阅不存在", show_alert=True)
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
            await q.answer("订阅不存在", show_alert=True)
            return
        await reset_subscription_token(q.message, user_id, sub)
        await q.answer("令牌已重置")
        return
    if data == "list:updateall":
        subs = await store.list_subs(user_id)
        n = len(subs)
        if not n:
            await q.message.reply_text("暂无订阅可更新。", reply_markup=MAIN_KB)
            return
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ 确认更新", callback_data="upd:run"),
                InlineKeyboardButton("❌ 取消", callback_data="upd:cancel"),
            ]
        ])
        await q.message.reply_text(f"您是否要更新 {n} 条订阅？", reply_markup=keyboard)
        return
    if data == "upd:cancel":
        cancel_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
                InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
            ]
        ])
        with suppress(Exception):
            await q.edit_message_text("已取消更新。", reply_markup=cancel_kb)
        return
    if data == "upd:run":
        await q.edit_message_text("🔄 开始更新所有订阅…")
        await run_update_all(update, context)
        return
    if data == "upd:keepfailed":
        keep_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
                InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
            ]
        ])
        with suppress(Exception):
            await q.edit_message_text("已保留失效订阅。", reply_markup=keep_kb)
        return
    if data == "upd:delfailed":
        subs = await store.list_subs(user_id)
        removed = 0
        for sub in subs:
            if sub.get("last_error"):
                if await store.delete_sub(user_id, int(sub["id"])):
                    removed += 1
        done_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📦 订阅列表", callback_data="list:page:0"),
                InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
            ]
        ])
        with suppress(Exception):
            await q.edit_message_text(f"✅ 已删除 {removed} 条失效订阅。", reply_markup=done_kb)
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
                await q.answer("合集为空", show_alert=True)
                return
            page_size = 30
            lines = [f"🧩 <b>{COLLECT_NAME}</b> — {len(nodes)} 个节点\n"]
            for i, n in enumerate(nodes[:page_size], start=1):
                typ = html.escape(str(n.get("type") or "?").upper())
                nm = html.escape(str(n.get("name") or "未命名")[:26])
                addr = html.escape(f"{n.get('server') or '?'}:{n.get('port') or '?'}")
                lines.append(f"<code>{i:02d}</code> [{typ}] {nm} · {addr}")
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
            kind = normalize_format(client)
            nodes = await collect_nodes(user_id)
            if not nodes:
                await q.answer("合集为空", show_alert=True)
                return
            size = len(render_nodes(nodes, kind)) if client != "smart" else 1
            title = format_label(client)
            if not size:
                await q.answer(f"{title} 无可用节点", show_alert=True)
                return
            url = collect_smart_url(user_id) if client == "smart" else f"{PUBLIC_BASE_URL}/collect/{user_id}/{kind}"
            with suppress(Exception):
                await q.message.reply_html(
                    f"🔗 <b>{html.escape(title)}</b> · {len(nodes)} 节点\n"
                    f"<code>{html.escape(url)}</code>",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🌐 打开链接", url=url)],
                    ]),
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
        if not nodes_of(sub):
            sub = await refresh_sub(user_id, sub, rename=True)
        nodes = await nodes_with_rules(user_id, sub)
        subs = await store.list_subs(user_id)
        idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == sub_id), sub_id)
        await q.edit_message_text(
            detail_text(sub, idx, nodes),
            parse_mode=ParseMode.HTML,
            reply_markup=detail_keyboard(sub_id, page, len(nodes)),
            disable_web_page_preview=True,
        )
        return
    if data.startswith("recycle:restore:"):
        deleted_id = int(data.split(":")[-1])
        restored = await store.restore_deleted(user_id, deleted_id)
        if restored:
            await q.edit_message_text(f"✅ 已恢复：{restored['name']}")
        else:
            await q.edit_message_text("恢复失败，记录可能已过期。")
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
        nodes = nodes_of(sub)
        if not nodes:
            await q.answer("该订阅当前未解析到节点", show_alert=True)
            return

        node_page_size = 15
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
        if not nodes_of(sub):
            sub = await refresh_sub(user_id, sub, rename=True)
        title = format_label(client)
        # 单条订阅取链：只输出当前订阅的节点，不能混入同账号其它订阅。
        # 聚合订阅保留在「📦 聚合订阅」入口（cmd_export），两边互不替代。
        target = sub_smart_url(sub["token"]) if client == "smart" else sub_token_url(sub["token"], kind)
        sub_name = str(sub.get("name") or "订阅")
        sub_nodes = await nodes_with_rules(user_id, sub)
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
        # 客户端一键导入深链（各客户端官方写法），点了直接唤起 App 导入
        # ⚠️ Telegram 只允许按钮 url 用 http/https/tg 协议，clash:// surge:// 等
        #    一律被拒（BadRequest: unsupported url protocol），会让整条消息发送失败。
        #    因此深链只能作为「可点击文本」发出（<a href="clash://...">），
        #    用户点文本时系统会唤起对应 App。
        dl = format_deeplink(client, target, sub_name)
        code = await store.create_short(user_id, target)
        if client == "smart":
            short = f"{PUBLIC_BASE_URL}/s/{code}"
            import_url = target
        else:
            short = f"{PUBLIC_BASE_URL}/s/{code}/{format_key(client)}"
            import_url = short
        dl = format_deeplink(client, import_url, sub_name)

        lines = [
            f"🔗 <b>{html.escape(title)}</b> · <i>本条订阅</i>",
            f"🏷️ 订阅：{html.escape(sub_name)}",
            f"🎯 默认格式：<b>{html.escape(title)}</b>",
            "",
            f"<code>{html.escape(short)}</code>",
            "",
            f"<i>此链接只包含本条订阅的 {node_count} 个节点，"
            "不会混入其它订阅；打开后会直接下载该格式文件。</i>",
        ]
        if dl:
            lines.append("")
            lines.append(
                f"<i>点这里直接唤起客户端：</i>\n"
                f'<a href="{html.escape(dl, quote=True)}">📲 打开 {html.escape(title)} 导入</a>'
            )
        await q.message.reply_html(
            "\n".join(lines),
            reply_markup=short_open_markup(client, short),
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
        sub = await refresh_sub(user_id, sub, rename=True)
        nodes = await nodes_with_rules(user_id, sub)
        # find display index
        subs = await store.list_subs(user_id)
        idx = next((i for i, s in enumerate(subs, 1) if int(s["id"]) == sub_id), sub_id)
        await q.edit_message_text(
            detail_text(sub, idx, nodes),
            parse_mode=ParseMode.HTML,
            reply_markup=detail_keyboard(sub_id, page, len(nodes)),
            disable_web_page_preview=True,
        )
        return
    if data.startswith("ad:toggle:"):
        parts = data.split(":")
        mode = parts[2] if len(parts) > 2 else "lite"
        mode = mode if mode in ("lite", "full") else "off"
        await store.set_feature_setting(user_id, "adblock", mode)
        if mode == "off":
            label, nxt = "🛡 一键开启去广告（精简版）", "lite"
        else:
            label, nxt = "🚫 关闭去广告", "off"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(label, callback_data=f"ad:toggle:{nxt}"),
        ]])
        try:
            await q.edit_message_text(
                AB.ad_panel_text(mode), parse_mode=ParseMode.HTML,
                reply_markup=kb, disable_web_page_preview=True,
            )
        except Exception:  # noqa: BLE001
            await q.message.reply_html(
                AB.ad_panel_text(mode), reply_markup=kb, disable_web_page_preview=True
            )
        await q.answer("已" + ("开启" if mode != "off" else "关闭") + "去广告")
        return
    if data.startswith("anytls:toggle:"):
        parts = data.split(":")
        mode = parts[2] if len(parts) > 2 else "keep"
        mode = "hide" if mode == "hide" else "keep"
        await store.set_feature_setting(user_id, "anytls", mode)
        nxt = "keep" if mode == "hide" else "hide"
        label = "🔬 保留 anytls（恢复默认）" if mode == "hide" else "🧬 隐藏 anytls（兼容旧内核）"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(label, callback_data=f"anytls:toggle:{nxt}"),
        ]])
        try:
            await q.edit_message_text(
                anytls_panel_text(mode), parse_mode=ParseMode.HTML,
                reply_markup=kb, disable_web_page_preview=True,
            )
        except Exception:  # noqa: BLE001
            await q.message.reply_html(
                anytls_panel_text(mode), reply_markup=kb, disable_web_page_preview=True
            )
        await q.answer("已" + ("隐藏 anytls" if mode == "hide" else "保留 anytls"))
        return
    if data.startswith("route:toggle:"):
        parts = data.split(":")
        mode = parts[2] if len(parts) > 2 else "on"
        mode = "on" if mode == "on" else "off"
        await store.set_feature_setting(user_id, "routing", mode)
        nxt = "off" if mode == "on" else "on"
        label = "🔴 关闭分流规则" if mode == "on" else "🟢 一键开启分流规则"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(label, callback_data=f"route:toggle:{nxt}"),
        ]])
        try:
            await q.edit_message_text(
                RT.route_panel_text(mode), parse_mode=ParseMode.HTML,
                reply_markup=kb, disable_web_page_preview=True,
            )
        except Exception:  # noqa: BLE001
            await q.message.reply_html(
                RT.route_panel_text(mode), reply_markup=kb, disable_web_page_preview=True
            )
        await q.answer("已" + ("开启" if mode == "on" else "关闭") + "分流规则")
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
            context.user_data["await"] = "sub_rename"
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
            context.user_data["await"] = "sub_setflow"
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
            detail_text(sub, idx, nodes),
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
            context.user_data["await"] = "sub_setexp"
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
            detail_text(sub, idx, nodes),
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
        if client == "smart":
            short = f"{PUBLIC_BASE_URL}/s/{code}"
        else:
            short = f"{PUBLIC_BASE_URL}/s/{code}/{format_key(client)}"
        label = format_label(client)
        dl = format_deeplink(client, short if client != "smart" else target, sub["name"])
        lines = [
            "🔗 <b>本条订阅短链已生成</b>",
            f"🏷️ 订阅：{html.escape(sub['name'])}",
            f"🎯 格式：<b>{html.escape(label)}</b>",
            f"🌟 短链：<code>{html.escape(short)}</code>",
            "📦 此短链只代理当前订阅，并直接下载所选客户端格式；"
            "聚合订阅请用「📦 聚合订阅」入口。",
        ]
        if dl:
            lines.append("")
            lines.append(f'<a href="{html.escape(dl, quote=True)}">📲 一键导入 {html.escape(label)}</a>')
        await q.message.reply_html(
            "\n".join(lines),
            reply_markup=short_open_markup(client, short),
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
        nodes = apply_path_maps(await nodes_with_rules(user_id, sub), maps)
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
    if kind in ("base64", "v2ray", "mixed",
                "shadowrocket", "sr", "rocket", "小火箭", "火箭"):
        return to_base64_sub(nodes)
    # 转换类格式（clash/singbox/surge/qx）必须先把畸形节点修掉：
    # server/port 缺失会让客户端拒绝加载整份配置，或生成一行空节点。
    # base64 直接输出原始链接，无需此步（保留源站原样）。
    nodes = sanitize_nodes(nodes)
    if kind in ("singbox", "sing-box"):
        return to_singbox(nodes)
    # ⚠️ Surge 族（surge/loon/surfboard/surgemac）共用同一分段结构；
    #    此前 loon/surfboard 会掉进下面的 to_clash() 兜底，产出 Clash YAML，
    #    而这两个客户端根本不吃 YAML —— 导入后 0 节点。
    if kind in ("surge", "loon", "surfboard", "surgemac"):
        # 仅 Surfboard 需要托管配置头（靠它长按更新）
        return to_surge(nodes, self_url if kind == "surfboard" else "")
    if kind in ("qx", "quantumult", "quantumultx"):
        return to_qx(nodes)
    # ⚠️ Egern 不是 Clash 系（段名/字段名/组类型都不同），必须单独渲染，
    #    否则会掉进 to_clash() 兜底产出 Clash YAML，导入后 0 节点。
    if kind == "egern":
        return to_egern(nodes)
    # Stash 是 Clash 系，读 YAML 没问题；其余未知格式仍按 Clash 兜底
    return to_clash(nodes)


async def render_sub_content(user_id: int, sub: dict[str, Any], kind: str) -> str:
    """Render one subscription in the requested format (mirrors http_sub)."""
    maps = {m["node_name"]: m["remark"] for m in await store.list_path_maps(user_id)}
    nodes = apply_path_maps(await nodes_with_rules(user_id, sub), maps)
    if not nodes:
        sub = await refresh_sub(user_id, sub)
        nodes = apply_path_maps(await nodes_with_rules(user_id, sub), maps)
    return render_nodes(nodes, kind)


async def mapped_nodes_for_user(user_id: int) -> list[dict[str, Any]]:
    maps = {m["node_name"]: m["remark"] for m in await store.list_path_maps(user_id)}
    nodes: list[dict[str, Any]] = []
    for sub in await store.list_subs(user_id):
        nodes.extend(apply_path_maps(await nodes_with_rules(user_id, sub), maps))
    for t in await store.list_temp(user_id):
        # ⚠️ 临时节点也必须解析成与订阅节点同构的结构，否则：
        #    base64 能输出（直接给 share 链接），但 clash/singbox 等配置类格式
        #    会因为缺 server/port 而被 sanitize_nodes 丢弃 —— 同一个合集，
        #    在 /collect/ 里能导出、在 /agg/ 里却少几个节点。
        parsed = parse_share_link(t["url"])
        if not parsed:
            parsed = {"name": t["name"], "type": "unknown", "share": t["url"]}
        else:
            parsed = dict(parsed)
            if not parsed.get("share"):
                parsed["share"] = t["url"]
            if t.get("name"):
                parsed["name"] = t["name"]
        nodes.append(parsed)
    # 按连接身份去重，并保证名称唯一 —— Clash Meta 遇到同名节点会直接拒绝加载
    # （实测「proxy 🇯🇵 日本 Oracle 01 is the duplicate name」导致整份聚合配置失效）
    nodes = dedup_nodes(nodes)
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
    kind = normalize_format(detect_target_format(user_agent, requested_kind))
    user_id = int(sub["user_id"])
    # 授权检查：订阅归属者被收回授权后，其订阅链接立即失效
    if not allowed(user_id):
        return web.Response(status=403, text="forbidden")
    maps = {m["node_name"]: m["remark"] for m in await store.list_path_maps(user_id)}
    nodes = apply_path_maps(await nodes_with_rules(user_id, sub), maps)
    if not nodes:
        sub = await refresh_sub(user_id, sub)
        nodes = apply_path_maps(await nodes_with_rules(user_id, sub), maps)
    nodes = filter_anytls(nodes, await anytls_mode_of(user_id))
    body = render_nodes(nodes, kind, f"{PUBLIC_BASE_URL}{request.path}")
    # ⚠️ 顺序决定规则优先级：分流先注入、去广告后注入 → 去广告排最前。
    #    反过来会让国内广告域（也在 route-cn 名单里）先命中直连，广告拦不住。
    body = apply_route(body, kind, await route_mode_of(user_id))
    body = apply_ad(body, kind, await ad_mode_of(user_id))
    content_type = "application/json" if kind == "singbox" else (
        "text/yaml" if kind == "clash" else "text/plain"
    )
    headers = sub_meta_headers(sub, kind)
    headers["X-Node-Count"] = str(len(_capped(nodes)))
    return web.Response(
        text=body,
        content_type=content_type,
        headers=headers,
    )


# 单个聚合响应最多携带的节点数。有的机场单条订阅就有 17 万节点，
# 全量聚合会让请求直接超时（实测 60s 无响应），客户端也消化不了。
AGG_NODE_LIMIT = 2000

# 超过这个节点数的订阅，点击格式按钮时跳过"能否产出内容"的预检，
# 避免在回调里做一次全量转换。
FORMAT_PRECHECK_LIMIT = 5000


async def http_agg(request: web.Request) -> web.Response:
    user_id = int(request.match_info["user_id"])
    # 授权检查：管理员 + 已批准用户可下载；被收回授权后其订阅链接立即失效
    if not allowed(user_id):
        return web.Response(status=403, text="forbidden")
    raw_kind = request.match_info.get("kind", "")
    kind = normalize_format(detect_target_format(request.headers.get("User-Agent", ""), raw_kind))
    cache_key = (user_id, kind)
    warm_request = request.headers.get("X-Aggregate-Warm", "") == "1"
    cached = _AGG_CACHE.get(cache_key)
    now = time.time()
    if cached and not warm_request:
        ts, body, content_type, headers = cached
        if now - ts <= _AGG_CACHE_TTL:
            response_headers = dict(headers)
            response_headers["x-aggregate-cache"] = "fresh"
            return web.Response(text=body, content_type=content_type, headers=response_headers)
        if now - ts <= _AGG_CACHE_STALE and cache_key not in _AGG_REFRESHING:
            asyncio.create_task(_refresh_agg_cache(user_id, kind))
            response_headers = dict(headers)
            response_headers["x-aggregate-cache"] = "stale"
            return web.Response(text=body, content_type=content_type, headers=response_headers)
        if now - ts > _AGG_CACHE_STALE and cache_key not in _AGG_REFRESHING:
            asyncio.create_task(_refresh_agg_cache(user_id, kind))
            return web.Response(
                status=202,
                text="Aggregate subscription is warming up. Retry in 10 seconds.\n",
                content_type="text/plain",
                headers={"cache-control": "no-store", "retry-after": "10", "x-aggregate-cache": "warming"},
            )
    if not cached and not warm_request:
        asyncio.create_task(_refresh_agg_cache(user_id, kind))
        return web.Response(
            status=202,
            text="Aggregate subscription is warming up. Retry in 10 seconds.\n",
            content_type="text/plain",
            headers={"cache-control": "no-store", "retry-after": "10", "x-aggregate-cache": "warming"},
        )
    nodes = await mapped_nodes_for_user(user_id)
    nodes = filter_anytls(nodes, await anytls_mode_of(user_id))
    truncated = False
    if len(nodes) > AGG_NODE_LIMIT:
        nodes = nodes[:AGG_NODE_LIMIT]
        truncated = True
    # 聚合订阅也要带上名称+流量头，否则客户端显示成 URL/数字
    subs_all = await store.list_subs(user_id, with_nodes=False)
    agg_sub = _aggregate_meta(subs_all)
    headers = sub_meta_headers(agg_sub, kind)
    headers["X-Node-Count"] = str(len(nodes))
    if truncated:
        headers["X-Node-Truncated"] = f"true; limit={AGG_NODE_LIMIT}"
    body = render_nodes(nodes, kind, f"{PUBLIC_BASE_URL}{request.path}")
    # ⚠️ 顺序决定规则优先级：分流先注入、去广告后注入 → 去广告排最前。
    #    反过来会让国内广告域（也在 route-cn 名单里）先命中直连，广告拦不住。
    body = apply_route(body, kind, await route_mode_of(user_id))
    body = apply_ad(body, kind, await ad_mode_of(user_id))
    content_type = "application/json" if kind == "singbox" else (
        "text/yaml" if kind == "clash" else "text/plain"
    )
    if warm_request:
        _AGG_CACHE[cache_key] = (time.time(), body, content_type, headers)
    return web.Response(text=body, content_type=content_type, headers=headers)


async def _refresh_agg_cache(user_id: int, kind: str) -> None:
    key = (int(user_id), kind)
    if key in _AGG_REFRESHING:
        return
    _AGG_REFRESHING.add(key)
    try:
        url = f"http://127.0.0.1:{HTTP_PORT}/agg/{int(user_id)}/{quote(kind, safe='')}"
        timeout = aiohttp.ClientTimeout(total=180)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers={"X-Aggregate-Warm": "1"}) as resp:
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
    """
    used = 0.0
    total = 0.0
    expire = 0
    has_used = False
    has_total = False
    has_unlimited = False
    for s in subs:
        if eff_unlimited(s):
            has_unlimited = True
        else:
            t = eff_total(s)
            if t is not None:
                total += float(t)
                has_total = True
        u = eff_used(s)
        if u is not None:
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


def _short_format_rows() -> list[tuple[str, str, str, str]]:
    """短链格式选择页使用的 (kind, label, description, group) 列表。

    与客户端深链保持同一套 FORMAT_GROUPS，但排除“智能适配”：
    短链页面本身由浏览器打开，无法替用户决定客户端 UA。
    """
    rows: list[tuple[str, str, str, str]] = []
    seen: set[str] = set()
    for group_name, items in AB.FORMAT_GROUPS:
        for key, label, desc in items:
            key_norm = format_key(key)
            if key_norm in seen:
                continue
            seen.add(key_norm)
            rows.append((key_norm, label, desc, group_name))
    return rows


def _known_format_key(raw: str) -> str:
    """校验 URL 里的格式名，未知格式返回空串而不是悄悄回退 Clash。"""
    key = format_key(raw)
    if key in FORMAT_ALIASES:
        return key
    compact = key.replace("-", "")
    return compact if compact in FORMAT_ALIASES else ""


def _short_pick_html(code: str, title: str, node_count: int) -> str:
    """格式选择网页：点格式后进入 /s/{code}/{kind} 下载文件。"""
    rows = _short_format_rows()
    groups: dict[str, list[tuple[str, str, str]]] = {}
    for kind, label, desc, group_name in rows:
        groups.setdefault(group_name, []).append((kind, label, desc))

    cards: list[str] = []
    for group_name, items in groups.items():
        cards.append(f'<div class="sec">{html.escape(group_name)}</div>')
        for key, label, desc in items:
            href = f"/s/{quote(code, safe='')}/{quote(key, safe='')}"
            cards.append(
                f'<a class="fmt" href="{html.escape(href, quote=True)}">'
                f'<span class="fbody"><span class="fname">{html.escape(label)}</span>'
                f'<span class="fdesc">{html.escape(desc)}</span></span>'
                f'<span class="fopen">下载</span></a>'
            )

    return f"""<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="robots" content="noindex,nofollow">
<title>{html.escape(title)} · 选择格式</title>
<style>
:root{{--bg:#f4f6fa;--card:#fff;--fg:#0f1319;--mut:#69737f;--line:#e5e9f0;--ac:#3b73f0}}
@media(prefers-color-scheme:dark){{:root{{--bg:#0e1014;--card:#181c23;--fg:#eceef2;--mut:#8b94a3;--line:#262b35;--ac:#5b8cff}}}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:var(--bg);color:var(--fg);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,"PingFang SC","Microsoft YaHei",sans-serif;padding:22px 15px 40px;line-height:1.55}}
.wrap{{max-width:560px;margin:0 auto}}
h1{{font-size:21px;font-weight:700;word-break:break-word}}
.meta{{color:var(--mut);font-size:13px;margin-top:5px}}
.sec{{color:var(--mut);font-size:12px;font-weight:600;margin:24px 2px 10px}}
.fmt{{display:flex;align-items:center;gap:12px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 15px;margin-bottom:9px;color:var(--fg);text-decoration:none}}
.fbody{{flex:1;min-width:0}}
.fname{{display:block;font-size:16px;font-weight:650;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.fdesc{{display:block;font-size:12px;color:var(--mut);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.fopen{{flex-shrink:0;font-size:12px;font-weight:600;color:var(--ac);border:1px solid var(--ac);border-radius:16px;padding:6px 12px}}
</style>
</head>
<body><div class="wrap">
<h1>{html.escape(title)}</h1>
<div class="meta">共 {node_count} 个节点 · 选择要下载的客户端格式</div>
{''.join(cards)}
</div></body></html>"""


async def http_short(request: web.Request) -> web.Response:
    """短链入口：``/s/{code}`` 显示格式选择页；``/s/{code}/{kind}`` 下载文件。"""
    code = request.match_info["code"]
    row = await store.get_short(code)
    if not row:
        return web.Response(status=404, text="not found")
    # 授权检查：短链指向的订阅同样受授权约束
    if not allowed(int(row["user_id"])):
        return web.Response(status=403, text="forbidden")
    target = str(row["target_url"])
    # 兼容旧版聚合短链：aggregate://all -> /agg/{uid}
    if target.startswith("aggregate://"):
        target = f"{PUBLIC_BASE_URL}/agg/{int(row['user_id'])}"
    if not target.startswith(("http://", "https://")):
        return web.Response(status=400, text="invalid target")

    raw_kind = request.match_info.get("kind", "")
    if not raw_kind:
        title, node_count = "订阅", 0
        with suppress(Exception):
            parsed = urlparse(target)
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) >= 2 and parts[0] == "sub":
                sub = await store.get_sub_by_token(parts[1])
                if sub:
                    title = str(sub.get("name") or "订阅")
                    node_count = len(await nodes_with_rules(int(row["user_id"]), sub))
            elif len(parts) >= 2 and parts[0] == "agg":
                title = "聚合订阅"
                node_count = len(await mapped_nodes_for_user(int(row["user_id"])))
            elif len(parts) >= 2 and parts[0] == "collect":
                title = COLLECT_NAME
                node_count = len(await collect_nodes(int(row["user_id"])))
        return web.Response(
            text=_short_pick_html(code, title, node_count),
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


async def http_health(_: web.Request) -> web.Response:
    return web.json_response({"ok": True, "service": "subs-bot"})


async def start_http(app: Application) -> web.AppRunner:
    api = web.Application()
    api.router.add_get("/health", http_health)
    api.router.add_get("/sub/{token}/{kind}", http_sub)
    api.router.add_get("/sub/{token}", http_sub)
    api.router.add_get("/agg/{user_id}", http_agg)
    api.router.add_get("/agg/{user_id}/{kind}", http_agg)
    api.router.add_get("/collect/{user_id}", http_collect)
    api.router.add_get("/collect/{user_id}/{kind}", http_collect)
    api.router.add_get("/s/{code}", http_short)
    api.router.add_get("/s/{code}/{kind}", http_short)
    runner = web.AppRunner(api)
    await runner.setup()
    site = web.TCPSite(runner, HTTP_HOST, HTTP_PORT)
    await site.start()
    log.info("HTTP on %s:%s", HTTP_HOST, HTTP_PORT)
    return runner


def format_split_share_content(raw_content: str) -> str:
    """把私密分享内容格式化为彼此隔离的独立代码框，轻触即可单独复制，防止连带全选。"""
    lines = [line.strip() for line in raw_content.splitlines() if line.strip()]
    body_parts: list[str] = []

    # 1. 检测是否为格式化的订阅包（含名称、原链、Clash配置等）
    is_sub_pack = any("原始链接" in l or "Clash 配置" in l for l in lines)
    if is_sub_pack:
        for l in lines:
            if "：" in l:
                label, _, val = l.partition("：")
            elif ":" in l:
                label, _, val = l.partition(":")
            else:
                label, val = "内容", l
            label = label.strip()
            val = val.strip()
            if not val:
                continue

            # 每一项单独使用代码框包裹，并且中间空一行做物理隔离
            body_parts.append(f"<b>{html.escape(label)}：</b>\n<code>{html.escape(val)}</code>")

        return "\n\n".join(body_parts)

    # 2. 检测是否为多行节点或多条链接
    if len(lines) > 1:
        for i, l in enumerate(lines, 1):
            body_parts.append(f"<b>片段 #{i}：</b>\n<code>{html.escape(l)}</code>")
        return "\n\n".join(body_parts)

    # 3. 单条内容：单一隔离框
    single_val = raw_content.strip()
    return f"<b>内容如下：</b>\n<code>{html.escape(single_val)}</code>"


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

        bot_username = get_bot_username(context.bot)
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
    ("list", "订阅列表：流量进度与到期时间"),
    ("expire", "临期提醒：14 天内到期的订阅"),
    ("export", "导出全部订阅的聚合链接"),
    ("short", "把长链接转成短链"),
    ("s", "按关键词搜索订阅"),
    ("g", "搜索 GitHub 公开代码"),
    ("o", "导出搜索结果"),
    ("d", "按关键词或链接删除订阅"),
    ("i", "切换内联结果排序方式"),
    ("ai", "批量测试 OpenAI 兼容 API 可用性"),
    ("rule", "管理订阅过滤、重命名和排序规则"),
    ("ping", "测试订阅节点 TCP 延迟"),
    ("auto", "配置自动刷新和变化提醒"),
    ("token", "重置订阅访问令牌：让旧链接立即失效"),
    ("collect", "单节点合集：一键取聚合链接"),
    ("ad", "去广告：lite 精简 / full 全量 / off 关闭"),
    ("route", "分流规则：on 开启 / off 关闭"),
    ("anytls", "anytls 兼容：keep 保留 / hide 隐藏（旧内核）"),
    ("formats", "查看全部可用格式（按系统分类）"),
    ("auth", "授权管理：批准/拒绝使用申请（管理员）"),
    ("temp", "查看/清空临时节点"),
    ("path", "路径关键词 → 配置名称对应"),
    ("renumber", "重排订阅编号"),
    ("help", "查看完整帮助"),
    ("start", "开始使用 / 主菜单"),
]


async def register_commands(app: Application) -> None:
    """Register the ☰ menu. Failures must never block startup."""
    try:
        await app.bot.set_my_commands(
            [BotCommand(name, desc) for name, desc in BOT_COMMANDS],
            scope=BotCommandScopeAllPrivateChats(),
        )
        log.info("☰ 命令菜单已注册（%d 条）", len(BOT_COMMANDS))
    except Exception as exc:  # noqa: BLE001
        log.warning("注册命令菜单失败: %s", exc)


async def auto_refresh_loop(app: Application) -> None:
    """Refresh all subscriptions' metadata and notify opted-in changes."""

    next_metadata_at = 0.0
    while True:
        try:
            now = time.time()
            if AUTO_FLOW_REFRESH and now >= next_metadata_at:
                next_metadata_at = now + AUTO_FLOW_REFRESH_MINUTES * 60
                # 元数据刷新只走 refresh_sub：成功更新流量/到期，失败保留旧值。
                # 不调用任何删除、清理或短码解绑逻辑。
                semaphore = asyncio.Semaphore(2)

                async def refresh_metadata(user_id: int, sub_id: int) -> None:
                    async with semaphore:
                        latest = await store.get_sub(user_id, sub_id)
                        if latest and latest.get("url"):
                            await refresh_sub(user_id, latest)

                metadata_jobs = []
                for user_id in await store.list_sub_user_ids():
                    if not allowed(int(user_id)):
                        continue
                    for sub in await store.list_subs(int(user_id), with_nodes=False):
                        if not sub.get("url"):
                            continue
                        metadata_jobs.append(
                            asyncio.create_task(
                                refresh_metadata(int(user_id), int(sub["id"]))
                            )
                        )
                if metadata_jobs:
                    await asyncio.gather(*metadata_jobs, return_exceptions=True)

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
                    checked_at = int(time.time())
                    latest = await store.get_sub(user_id, sub_id) or sub
                    await store.mark_subscription_checked(
                        sub_id,
                        checked_at,
                        json.dumps(
                            _snapshot(await nodes_with_rules(user_id, latest)),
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
                    await store.mark_subscription_checked(
                        sub_id,
                        int(time.time()),
                        None,
                        str(exc)[:200],
                    )
                if changed and int(row.get("notify_changes", 1)):
                    with suppress(Exception):
                        await app.bot.send_message(
                            chat_id=user_id,
                            text=summary,
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("自动刷新循环异常: %s", exc)
        await asyncio.sleep(60)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Surface handler failures instead of swallowing them.

    Before this existed, any exception inside a handler vanished: the log
    stayed clean and the user just saw a button that did nothing.
    """
    err = context.error
    log.error("处理更新时出错: %s: %s", type(err).__name__, err, exc_info=err)
    msg = None
    if isinstance(update, Update):
        msg = update.effective_message
    if msg is None:
        return
    with suppress(Exception):
        await msg.reply_text("⚠️ 操作失败，请稍后重试。若反复出现请把这条消息发给管理员。")


def build_app() -> Application:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("ad", cmd_ad))
    app.add_handler(CommandHandler("route", cmd_route))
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
    app.add_handler(CommandHandler("auto", cmd_auto))
    app.add_handler(CommandHandler("token", cmd_token))
    app.add_handler(CommandHandler("temp", cmd_temp))
    app.add_handler(CommandHandler("collect", cmd_collect))
    app.add_handler(CommandHandler("auth", cmd_auth))
    app.add_handler(InlineQueryHandler(on_inline_query))
    app.add_handler(ChosenInlineResultHandler(on_chosen_inline_result))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(on_error)
    return app


async def amain() -> None:
    app = build_app()
    runner = await start_http(app)
    refresh_task: asyncio.Task[None] | None = None
    warm_task: asyncio.Task[None] | None = None
    try:
        log.info("Bot starting...")
        await app.initialize()
        await app.start()

        await register_commands(app)
        # 加载授权名单（auth_users 表 → 内存镜像，供同步的 allowed() 使用）
        await reload_approved()
        log.info("授权名单已加载：%d 人", len(APPROVED_IDS))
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

        await app.updater.start_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)
        # run forever
        while True:
            await asyncio.sleep(3600)
    finally:
        if refresh_task is not None:
            refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await refresh_task
        if warm_task is not None:
            warm_task.cancel()
            with suppress(asyncio.CancelledError):
                await warm_task
        with suppress(Exception):
            await app.updater.stop()
        with suppress(Exception):
            await app.stop()
        with suppress(Exception):
            await app.shutdown()
        with suppress(Exception):
            await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(amain())
