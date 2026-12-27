"""订阅列表渲染 —— 格式选择器 / 列表与详情键鼠 / 手动输入解析。

2026-11-27 从 bot.py 切出（模块化第八刀）。纯渲染 + 纯解析。

符号解析规则（按顺序）：
  1. 本模块顶层定义（下面的 def）
  2. 本模块全局字典（若有）→ 否则借 bot 顶层的那一份（FORMAT_LABELS / _SIZE_UNITS
     只在 bot 里存在一份，这里绝不复制，避免两份字典各自漂移）
  3. 都不在 → 惰性回 bot 模块顶层取（error_evidence_line 等，仅首次）

注意：不要用模块级 `__getattr__` —— 测试用 spec_from_file_location 造 bot 模块时
不注册进 sys.modules（Python 3.12 下循环导入二次执行会把 subs_list 里的 def 覆盖
成 bot 的空函数），所以本模块必须自带一份 def 与字面量表。
"""
from __future__ import annotations

from datetime import datetime
import html
import re
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import adblock_ext as AB
import time
from urllib.parse import urlparse

from subs_format import (
    MANUAL_UNLIMITED, eff_expire, eff_expire_unlimited, eff_total, eff_unlimited,
    eff_used, flow_hint_text, format_key, hum_gb, manual_expire_of,
    manual_is_unlimited, manual_total_of, normalize_format, remain_traffic_gb,
    _expire_hint_of,
)
from convert import format_expire, is_unlimited_total, remain_text

import subs_unify as UNIFY

# bot 顶层依赖（启动自检用）。这些字典/函数只在 bot 里有一份，本模块只借用。
REQUIRES_BOT = (
    "FORMAT_LABELS",
    "_SIZE_UNITS",
    "nodes_of",
    "error_evidence_line",
    "subscription_health_full",
    "sub_smart_url",  # 2026-12-25: uploaded:// / collect:// 卡片给出本机导出链接
)

_MISSING = object()

def _parent(name: str):
    v = globals().get(name, _MISSING)
    if v is not _MISSING:
        return v
    import _botmod
    _b = _botmod.bot_module()
    v = getattr(_b, name, _MISSING)
    if v is _MISSING:
        raise NameError(f"name '{name}' is not defined")
    return v


def L(name: str):
    """字面量表惰性访问：本地副本 → bot 顶层（缺失时报 NameError，与 _parent 同语义）。"""
    return _parent(name)

def format_label(kind: str) -> str:
    key = format_key(kind)
    # 「智能适配」等逻辑格式不在 FORMAT_GROUPS 里，先查 L("FORMAT_LABELS")；
    # 否则 normalize_format 会把 smart 折叠成 clash → 显示成 "Clash Meta"。
    if key in L("FORMAT_LABELS"):
        return L("FORMAT_LABELS")[key]
    for _group, items in AB.FORMAT_GROUPS:
        for item_key, label, _desc in items:
            if format_key(item_key) == key:
                return label
    return L("FORMAT_LABELS").get(normalize_format(key), kind)
TEMP_FLAG_KEY = "temp"

def _two_col_with_back(flat: list[InlineKeyboardButton], back: InlineKeyboardButton) -> list[list[InlineKeyboardButton]]:
    """两列网格；奇数个时把「返回」补进最后一格，避免出现半行。"""
    rows = [flat[i:i + 2] for i in range(0, len(flat), 2)]
    if rows and len(rows[-1]) == 1:
        rows[-1].append(back)
    else:
        rows.append([back])
    return rows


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
    # 2026-11-28：按钮改成两列网格（此前一行一个平台，和「智能适配」混排后参差）。
    flat: list[InlineKeyboardButton] = [
        InlineKeyboardButton("✨ 智能适配（推荐）", callback_data=f"{action}:{target_id}:smart"),
    ]
    for platform, (group_name, items) in AB.FORMAT_PLATFORMS.items():
        lines.append("")
        lines.append(f"<b>{group_name}</b>")
        labels = " · ".join(html.escape(label) for _key, label, _desc in items)
        lines.append(f"<i>{labels}</i>")
        flat.append(InlineKeyboardButton(
            group_name, callback_data=f"{action}:{target_id}:platform:{platform}",
        ))
    rows = _two_col_with_back(flat, InlineKeyboardButton("⬅️ 返回", callback_data=back_action))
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
    # 2026-11-28：客户端按钮同样两列（安卓 8 个 → 4 行，iOS 7 个 → 4 行）。
    flat: list[InlineKeyboardButton] = []
    for key, label, desc in items:
        lines.append(f"· <b>{html.escape(label)}</b> <i>{html.escape(desc)}</i>")
        flat.append(InlineKeyboardButton(
            label, callback_data=f"{action}:{target_id}:{format_key(key)}",
        ))
    rows = _two_col_with_back(flat, InlineKeyboardButton("⬅️ 返回平台", callback_data=back_action))
    return "\n".join(lines), InlineKeyboardMarkup(rows)

def aggregate_picker() -> tuple[str, InlineKeyboardMarkup]:
    """聚合订阅一级菜单：只显示平台入口，避免一条消息铺满所有客户端。"""
    lines = [
        "📦 <b>聚合订阅</b>",
        "<i>选择设备类型，再选客户端。链接生成后长期有效。</i>",
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for platform, (group_name, items) in AB.FORMAT_PLATFORMS.items():
        lines.append(f"· <b>{html.escape(group_name)}</b> <i>{len(items)} 个客户端</i>")
        rows.append([
            InlineKeyboardButton(
                group_name,
                callback_data=f"agg:platform:{platform}",
            )
        ])
    rows.append([InlineKeyboardButton("🏠 主菜单", callback_data="list:home")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)

def aggregate_platform_picker(
    platform: str,
) -> tuple[str, InlineKeyboardMarkup]:
    """聚合订阅二级菜单：列出某平台客户端，点选后生成该格式链接。"""
    group_name, items = AB.FORMAT_PLATFORMS.get(
        platform,
        ("🧩 通用格式", AB.FORMAT_PLATFORMS["generic"][1]),
    )
    lines = [
        f"📦 <b>聚合订阅 · {html.escape(group_name)}</b>",
        "<i>选择客户端，点一下即生成链接。</i>",
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for key, label, desc in items:
        lines.append(f"· <b>{html.escape(label)}</b> <i>{html.escape(desc)}</i>")
        rows.append([
            InlineKeyboardButton(
                label,
                callback_data=f"agg:fmt:{format_key(key)}",
            )
        ])
    rows.append([InlineKeyboardButton("⬅️ 返回平台", callback_data="agg:home")])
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

def sort_key_remain(sub: dict[str, Any]) -> float:
    """列表按「剩余流量」排序的键。
    不限量的订阅排最前（返回正无穷），而不是被 9999999999 这种哨兵值顶到榜首
    却显示错误数字。
    """
    if eff_unlimited(sub):
        return float("inf")
    remain = remain_traffic_gb(sub)
    return remain if remain is not None else -1.0

def manual_badge(sub: dict[str, Any]) -> str:
    """手动设定项的提示标记，避免用户误以为是源站数据。"""
    if sub.get("manual_total") is not None or sub.get("manual_expire") is not None:
        return "✍️ "
    return ""

def parse_size_to_gb(text: str) -> float | None:
    """把 '500GB' / '1.5TB' / '2T' / '800' 解析成 GB 数值。"""
    m = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]{0,3})\s*", text or "")
    if not m:
        return None
    num = float(m.group(1))
    unit = (m.group(2) or "GB").upper()
    if unit not in L("_SIZE_UNITS"):
        return None
    return num * L("_SIZE_UNITS")[unit]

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
    if m:
        digits = m.group(1)
        value = int(digits)
        # 2026-11-27：`2027` 曾被当成「2027 天后」= 2032 年到期。
        # 4 位且落在年份区间 → 按该年 12-31 结束；≤3 位才是天数。
        if len(digits) == 4 and 1990 <= value <= 2100:
            return int(datetime(value, 12, 31, 23, 59, 59).timestamp())
        if len(digits) <= 3 and 0 < value <= 36500:
            return int(time.time()) + value * 86400
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y年%m月%d日"):
        try:
            # 按本地时区解释（naive datetime 的 timestamp() 即为本地口径）
            dt = datetime.strptime(raw, fmt)
            # 到期时间取当天结束，符合机场惯例
            return int(dt.replace(hour=23, minute=59, second=59).timestamp())
        except ValueError:
            continue
    return None

def _expire_display(sub: dict[str, Any]) -> str:
    """到期展示文案，含「不限时间」与手动值提示。"""
    if eff_expire_unlimited(sub):
        return "不限时间"
    exp = eff_expire(sub)
    if not exp:
        return _expire_hint_of(sub) or "长期有效"  # 2026-12-27 列表同口径
    return remain_text(exp)

def parse_auto_interval(raw: str) -> int | None:
    """把自动刷新间隔解析成分钟，支持纯分钟与 30m / 24h / 1d。"""
    value = str(raw or "").strip().casefold()
    match = re.fullmatch(r"(\d+)\s*(m|min|mins|minute|minutes|h|hour|hours|d|day|days)?", value)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2) or "m"
    if unit in {"m", "min", "mins", "minute", "minutes"}:
        return amount
    if unit in {"h", "hour", "hours"}:
        return amount * 60
    return amount * 1440

def expire_line(sub: dict[str, Any]) -> str:
    """详情页「过期时间」一行的完整文案。"""
    if eff_expire_unlimited(sub):
        return "不限时间（手动设定）"
    exp = eff_expire(sub)
    if not exp:
        hint = _expire_hint_of(sub)
        return f"{hint}（取自订阅正文）" if hint else "长期有效"  # 2026-12-27 列表同口径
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

def list_button_label(idx: int, sub: dict[str, Any]) -> str:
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
        # 2026-12-27 列表同口径：流量不显示就是不限量
        remain_s = hint or "不限量"
    exp = eff_expire(sub)
    now = int(time.time())
    if eff_expire_unlimited(sub):
        days = "不限时间"
        is_expired = False
        is_soon = False
    elif exp is None or exp <= 0:
        # 没有标准到期时间时，看正文线索里有没有「长期有效」之类
        hint_exp = _expire_hint_of(sub)
        # 2026-12-27 列表同口径：日期不显示就是长期有效
        days = hint_exp or "长期有效"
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
    remain_s = hum_gb(remain) if remain is not None else "不限量"  # 2026-12-27 列表同口径
    hint = flow_hint_text(sub)
    if remain is None and hint:
        exp = _expire_hint_of(sub)
        exp_txt = f" · {exp}" if exp else ""
        # 标准头缺失：显式说明数据来自正文，避免看起来像解析失败
        return (
            f"#{idx} <b>{html.escape(sub['name'])}</b>\n"
            f"流量：{html.escape(hint)}{html.escape(exp_txt)}<i>（取自订阅正文）</i>"
        )
    # 与详情页同口径：手动设定的到期日优先（eff_expire）
    _exp_ts = eff_expire(sub)
    expire = remain_text(_exp_ts) if _exp_ts else "长期有效"  # 2026-12-27 列表同口径
    return (
        f"#{idx} <b>{html.escape(sub['name'])}</b>\n"
        f"剩余流量 {html.escape(remain_s)} · {html.escape(expire)}"
    )

def _gb2(val) -> str:
    """GB 两位小数（与 Node bot 的 gbFmt 一致：0.20 GB / 137416.80 GB）。"""
    try:
        return f"{float(val):.2f} GB"
    except Exception:
        return "0.00 GB"


def _fmt_dt_cst(ts) -> str:
    """时间戳 → 北京时间 YYYY-MM-DD HH:MM:SS（服务器 UTC，固定 +8）。"""
    try:
        t = int(ts or 0)
    except Exception:
        return ""
    if t <= 0:
        return ""
    dt = datetime.utcfromtimestamp(t + 8 * 3600)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


_PROTO_LABEL = {
    "vless": "VLESS", "vmess": "VMESS", "trojan": "TROJAN", "ss": "SS", "ssr": "SSR",
    "hysteria": "HYSTERIA", "hysteria2": "HYSTERIA2", "hy2": "HYSTERIA2", "tuic": "TUIC",
    "anytls": "ANYTLS", "socks": "SOCKS", "socks5": "SOCKS5", "http": "HTTP",
}


def _proto_dist(nodes) -> str:
    cnt: dict[str, int] = {}
    for n in nodes or []:
        k = str((n or {}).get("type") or "").lower()
        if k:
            cnt[k] = cnt.get(k, 0) + 1
    if not cnt:
        return ""
    return " · ".join(
        f"{_PROTO_LABEL.get(k, k.upper())}×{v}"
        for k, v in sorted(cnt.items(), key=lambda kv: -kv[1])
    )


_SITE_RX = re.compile(
    r"(?:永久官网|官网地址|官网|发布页|website)\s*[:：]?\s*(https?://[^\s,，;；)）\]】]+)", re.I
)


_REGION_CHIP_TOP = 8


def _region_dist(nodes) -> str:
    """节点按国家/地区聚合 → ``🇩🇪54 🇯🇵38 …``（数量降序，取前 8 个地区）。

    2026-12-27 用户要求：详情卡（图1）增加国家显示 —— 与合集面板的
    ``🌏 🇩🇪54 🇯🇵38 …`` 同一口径（subs_unify.unify_region_key + REGION_FLAG）。
    占位/公告/官网节点（unify_region_key 为空）不参与统计。
    """
    dist: dict[str, int] = {}
    for n in nodes or []:
        if not isinstance(n, dict):
            continue
        key = UNIFY.unify_region_key(str(n.get("name") or ""))
        if not key:
            continue
        dist[key] = dist.get(key, 0) + 1
    if not dist:
        return ""
    top = sorted(dist.items(), key=lambda kv: (-kv[1], kv[0]))[:_REGION_CHIP_TOP]
    return " ".join(f"{UNIFY.REGION_FLAG.get(k, '🌐')}{v}" for k, v in top)


def _site_url_of(nodes) -> str:
    for n in nodes or []:
        m = _SITE_RX.search(str((n or {}).get("name") or ""))
        if m:
            return m.group(1).rstrip(".,;。，；")
    return ""


def _status_label(sub: dict[str, Any]) -> str:
    """详情标题状态文案（🟢 状态正常 / ❌ 已过期 / 🚫 流量耗尽 / …）。"""
    try:
        cat, _why, hard = _parent("subscription_health_full")(sub)
    except Exception:
        cat, hard = "valid", False
    if cat == "valid":
        return "🟢 状态正常"
    if cat == "expired":
        return "❌ 已过期"
    if cat == "drained":
        return "🚫 流量耗尽"
    if cat == "suspect":
        return "⛔ 已失效" if hard else "❌ 无法访问"
    if cat == "temporary":
        return "⚠️ 暂时失败"
    return "⚪ 暂无信息"


def detail_text(
    sub: dict[str, Any],
    idx: int,
    nodes: list[dict[str, Any]] | None = None,
    extra: str = "",
    short_url: str = "",
) -> str:
    """订阅详情正文（2026-12-18 改版，对齐 Node bot「节点订阅库」卡片）：

    📦 名称（🟢 状态正常）
    订阅链接: <code>url</code>
    <blockquote>流量详情 / 使用进度 / 剩余可用 / 过期时间 / 剩余时间 / 协议分布 / 更新时间</blockquote>
    <blockquote expandable>📡 节点列表 + 永久官网 + · 节点名</blockquote>
    """
    if nodes is None:
        nodes = _parent("nodes_of")(sub)
    used = eff_used(sub)
    total = eff_total(sub)
    unlimited = eff_unlimited(sub)
    remain_traffic = remain_traffic_gb(sub)
    display_limit = 60

    lines = [f"📦 <b>{html.escape(str(sub['name']))}</b>（{_status_label(sub)}）"]
    url = str(sub.get("url") or "")
    if url.startswith(("uploaded://", "collect://")):
        # 2026-12-25: uploaded:// / collect:// 是本机内部标记，不是可用的订阅地址。
        # 以前原样打进卡片，用户看到「订阅链接: uploaded://gW4edSGUeHk」找不到链接；
        # 这里直接给本机导出的单订阅地址（/sub/<token>，按 UA 自动适配格式）。
        _token = str(sub.get("token") or "")
        try:
            _export = _parent("sub_smart_url")(_token) if _token else ""
        except Exception:
            _export = ""
        if _export:
            # 2026-12-27 用户要求：链接做成「点一下即复制」→ <code>（TG 里点一下复制整条链接）
            lines.append(f'订阅链接: <code>{html.escape(_export)}</code>')
            lines.append("<i>本地导入（无上游源站）· 要指定客户端点「🧩 格式」</i>")
        else:
            lines.append("订阅链接: <i>本地导入（无上游源站）</i>")
    elif url:
        # 2026-12-27 用户要求：链接做成「点一下即复制」→ <code>（不再用 <a href>，点开是浏览器）
        lines.append(f'订阅链接: <code>{html.escape(url)}</code>')
    else:
        lines.append("订阅链接: <i>本地导入</i>")
    if short_url:
        # 2026-12-27: 对齐 Node bot 详情卡 —— 订阅链接下面补一行可长按复制的入口短链
        lines.append(f'短链: <code>{html.escape(short_url)}</code>')

    fl: list[str] = []
    if unlimited:
        fl.append(f"流量详情: {_gb2(used) if used else '0.00 GB'} / 不限量")
        fl.append(f"使用进度: ♾ 不限量（{'手动设定' if manual_is_unlimited(sub) else '机场未设流量上限'}）")
        fl.append("剩余可用: 不限量")
    elif total is not None:
        remaining = remain_traffic if remain_traffic is not None else 0.0
        fl.append(f"流量详情: {_gb2(used or 0)} / {_gb2(total)}")
        fl.append(f"使用进度: {progress_bar(used or 0, total)}")
        fl.append(f"剩余可用: {_gb2(remaining)}")
    else:
        hint = flow_hint_text(sub)
        if hint:
            fl.append(f"流量详情: {html.escape(hint)}")
            fl.append("使用进度: <i>未知</i>")
            fl.append("剩余可用: <i>未知</i>")
        elif used is not None:
            # 2026-12-27 用户口径：流量不显示（源站没给总量）就是不限量
            fl.append(f"流量详情: {_gb2(used)} / 不限量")
            fl.append("使用进度: ♾ 不限量（机场未设流量上限）")
            fl.append("剩余可用: 不限量")
        else:
            # 2026-12-27 用户口径：流量不显示就是不限量
            fl.append("流量详情: 0.00 GB / 不限量")
            fl.append("使用进度: ♾ 不限量（机场未设流量上限）")
            fl.append("剩余可用: 不限量")

    if eff_expire_unlimited(sub):
        fl.append("过期时间: 长期有效")
        fl.append("剩余时间: 长期有效")
    else:
        exp = eff_expire(sub)
        hint_exp = _expire_hint_of(sub)
        if exp:
            days = int((exp - time.time()) // 86400)
            mark = " ✍️" if manual_expire_of(sub) else ""
            fl.append(f"过期时间: {datetime.fromtimestamp(exp).strftime('%Y-%m-%d')}{mark}")
            if days < 0:
                fl.append(f"剩余时间: 已过期 {-days} 天")
            elif days == 0:
                fl.append("剩余时间: 今天到期")
            else:
                fl.append(f"剩余时间: {days} 天")
        elif hint_exp:
            fl.append(f"过期时间: {html.escape(hint_exp)}")
            fl.append(f"剩余时间: {html.escape(hint_exp)}")
        elif total is not None or used is not None:
            # 源站给了流量但没给到期 → 长期有效（对齐卡片样式）
            fl.append("过期时间: 长期有效")
            fl.append("剩余时间: 长期有效")
        else:
            # 2026-12-27 用户口径：日期不显示就是长期有效
            fl.append("过期时间: 长期有效")
            fl.append("剩余时间: 长期有效")

    proto = _proto_dist(nodes)
    if proto:
        fl.append(f"协议分布: {html.escape(proto)}")
    region = _region_dist(nodes)
    if region:
        fl.append(f"国家分布: 🌏 {region}")
    upd = _fmt_dt_cst(sub.get("last_ok_at") or sub.get("updated_at"))
    if upd:
        fl.append(f"更新时间: {upd}")
    lines.append("<blockquote>" + "\n".join(fl) + "</blockquote>")

    site = _site_url_of(nodes)
    list_nodes = [n for n in (nodes or []) if not _SITE_RX.search(str((n or {}).get("name") or ""))]
    arr = [f"📡 节点列表 ({len(nodes or [])} 个，支持下拉展开):"]
    if site:
        arr.append(f"永久官网: {html.escape(site)}")
    if list_nodes:
        for n in list_nodes[:display_limit]:
            arr.append(f"· {html.escape(str((n or {}).get('name') or '未命名'))}")
        if len(list_nodes) > display_limit:
            arr.append(f"<i>…另有 {len(list_nodes) - display_limit} 个 · 点下方按钮看全部</i>")
    else:
        arr.append("<i>未解析到节点</i>")
    lines.append("<blockquote expandable>" + "\n".join(arr) + "</blockquote>")

    notes = []
    if sub.get("name_locked"):
        notes.append("🔒 名称已锁定")
    if manual_badge(sub):
        notes.append("✍️ 手动值保留")
    if notes:
        lines.extend(["", " · ".join(notes)])
    if sub.get("last_error"):
        lines.extend(["", f"⚠️ 刷新失败：{html.escape(str(sub['last_error']))}"])
        ev_line = _parent("error_evidence_line")(sub)
        if ev_line:
            lines.append(ev_line)
    if extra:
        lines.extend(["", extra])
    return "\n".join(lines)


def detail_keyboard(sub_id: int, page: int = 0, node_count: int = 0) -> InlineKeyboardMarkup:
    """订阅详情面板：6 行动作区（两列）+ 末行整宽「返回列表」。

    排版（见 kbd.py）：动作区每行 2 个按钮，Telegram 行内等分宽度，两列在整张键盘
    里是一条竖线；末行「⬅️ 返回列表」独占整行，手指不会误触到「🗑 删除订阅」。

    2026-11-28：「🧩 格式」与「🔗 短链」并列 —— 前者是这条订阅的格式取链
    （sub:fmt，与 @haohan_subbot 的 linkfmt 同构），后者是通用短链；两者都只代理
    本条订阅，不混入同账号其它订阅的节点。
    """
    node_label = f"📦 节点·{node_count}" if node_count else "📦 节点列表"
    rows = [
        [
            InlineKeyboardButton("🔄 刷新订阅", callback_data=f"sub:refresh:{sub_id}:{page}"),
            InlineKeyboardButton("📶 延迟测试", callback_data=f"sub:ping:{sub_id}"),
        ],
        [
            InlineKeyboardButton(node_label, callback_data=f"sub:vn:{sub_id}:{page}:0"),
            InlineKeyboardButton("🔍 入口/出口", callback_data=f"sub:exit:{sub_id}"),
        ],
        [
            InlineKeyboardButton("🧩 格式", callback_data=f"sub:fmt:{sub_id}"),
            InlineKeyboardButton("🔗 短链", callback_data=f"sub:short:{sub_id}"),
        ],
        [
            InlineKeyboardButton("✏️ 重命名", callback_data=f"sub:rename:{sub_id}:{page}"),
            InlineKeyboardButton("🔑 重置令牌", callback_data=f"sub:tokenask:{sub_id}:{page}"),
        ],
        [
            InlineKeyboardButton("✍️ 设置流量", callback_data=f"sub:setflow:{sub_id}:{page}"),
            InlineKeyboardButton("📅 设置到期", callback_data=f"sub:setexp:{sub_id}:{page}"),
        ],
        [
            InlineKeyboardButton("🔄 换链接", callback_data=f"sub:editurl:{sub_id}:{page}"),
            InlineKeyboardButton("🗑 删除订阅", callback_data=f"sub:delask:{sub_id}:{page}"),
        ],
        [
            InlineKeyboardButton("⬅️ 返回列表", callback_data=f"sub:back:{page}"),
        ],
    ]
    return InlineKeyboardMarkup(rows)


def list_keyboard(page: int, total: int, page_size: int = 8, items: list[tuple[int, dict[str, Any]]] | None = None) -> InlineKeyboardMarkup:
    """订阅列表键盘：列表区每行 1 个全宽按钮，动作区固定 2 列。

    翻页原来是一行 3 个（⬅️ / 页码 / ➡️），夹在 1 列列表与 2 列动作区之间，
    三个宽度都不同，看着最乱。改成固定两格：左「上一页」右「下一页」，
    页码挪到标题里（标题本来就写着 第 n/m 页），越界那侧点了原地不动。
    """
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(int(page or 0), pages - 1))
    rows: list[list[InlineKeyboardButton]] = []
    if items:
        for display_idx, sub in items:
            rows.append([
                InlineKeyboardButton(
                    list_button_label(display_idx, sub),
                    callback_data=f"sub:open:{int(sub['id'])}:{page}",
                )
            ])
    if pages > 1:
        rows.append([
            InlineKeyboardButton("⬅️ 上一页", callback_data=f"list:page:{max(0, page - 1)}"),
            InlineKeyboardButton("下一页 ➡️", callback_data=f"list:page:{min(pages - 1, page + 1)}"),
        ])
    # 2026-10-25：去掉与底部常驻键盘重复的「更新所有」（底部已有），
    # 只保留列表页专属的「跳转页」与「主菜单」。
    rows.append([
        InlineKeyboardButton("🔢 跳转页", callback_data="list:jump"),
        InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
    ])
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

