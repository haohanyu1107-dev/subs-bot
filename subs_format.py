"""格式化 / 用量计算 —— 纯函数层（2026-11-27 从 bot.py 切出）。

这些函数只做字符串与数值换算，没有任何 I/O、没有全局状态、不改数据库：
  - 格式名归一化（normalize_format / format_key）与客户端深链
  - 短链访问者判别（wants_html_picker，UA 特征表）
  - 流量/到期生效值（manual_* 手动覆盖优先于源站值）
  - 人类可读格式化（hum_gb / flow_hint_text / _expire_hint_of）

切出的目的是把 7300 行的单文件拆成可单测的小模块；行为零改动。
bot.py 用显式 `from subs_format import (...)` 引入——2026-11-27 起星号导入
已全部替换：星号导入让 pyflakes 退化成一片 may-be-undefined 噪音，正是
「/list 少搬一个符号 → 线上 NameError」那次故障的遮掩物。漏符号现在由
audit_names.py + tests/test_static_names.py 在提交前拦下。

切出前做过依赖闭包分析：21 个符号对 bot.py 其余部分零引用，
只依赖标准库 re / typing / json 与 convert.is_unlimited_total。
"""
import json
import re
from typing import Any

import adblock_ext as AB
from convert import is_unlimited_total

__all_check__ = "subs_format/v1"

__all__ = [
    "FORMAT_ALIASES", "MANUAL_UNLIMITED",
    "normalize_format", "format_key", "format_deeplink", "wants_html_picker",
    "remain_traffic_gb", "eff_total", "eff_unlimited", "eff_used", "eff_expire",
    "eff_expire_unlimited", "manual_total_of", "manual_is_unlimited",
    "manual_expire_of", "manual_expire_unlimited", "hum_gb",
    "_expire_hint_of", "_hints_map", "flow_hint_text",
    "_BROWSER_UA_TOKENS", "_SUB_CLIENT_UA_TOKENS",
]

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
    "uri": "uri",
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
# 短链访问者识别：浏览器 → 网页选择页；订阅客户端 → 直接跳转订阅内容。
# 判据保守：只有明确浏览器特征（Mozilla 系）且非客户端特征时才给网页；
# 未知 UA 一律跳转，保证不带特征 UA 的新客户端也能直接订阅。
_BROWSER_UA_TOKENS = (
    "mozilla", "applewebkit", "chrome/", "safari/", "firefox/",
    "gecko/", "edg/", "opr/", "opera/", "vivaldi", "micromessenger",
)
_SUB_CLIENT_UA_TOKENS = (
    "clash", "mihomo", "flclash", "stash", "bettbox", "karing",
    "sing-box", "singbox", "sfa/", "sfi/", "sfm/", "hiddify",
    "shadowrocket", "surge", "loon", "quantumult", "surfboard",
    "egern", "nekobox", "v2rayng", "v2rayn", "v2ray",
    "sub-store", "substore", "sublink",
)
def wants_html_picker(user_agent: str) -> bool:
    """短链访问者是否应看到网页选择页（而不是直接跳转订阅内容）。"""
    ua = (user_agent or "").lower()
    if not ua:
        return False
    if any(token in ua for token in _SUB_CLIENT_UA_TOKENS):
        return False
    return any(token in ua for token in _BROWSER_UA_TOKENS)
def remain_traffic_gb(sub: dict[str, Any]) -> float | None:
    """剩余流量（GB）。
    手动设定过总量、但没报已用量时按「已用 0」计，剩余即全额。
    用户手动设总量本来就是告诉 bot 自己套餐额度；若此时还要求再补一条
    「已用 0GB」才能显示，列表会一直停留在「? GB」。
    只在没有手动总量时才沿用源站的 traffic_used——源站订阅拿不到已用量
    就代表信息不全，不能凭空当成 0，否则会显示虚假的满额剩余。
    """
    used = eff_used(sub)
    total = eff_total(sub)
    if manual_total_of(sub) is not None and not manual_is_unlimited(sub):
        if used is None:
            used = 0.0
    if used is None or total is None:
        return None
    # 「不限量」哨兵值（如 9999999999 GB）不能拿来做减法，否则剩下多少全失真
    if is_unlimited_total(total):
        return None
    return max(float(total) - float(used), 0.0)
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
    manual_total = manual_total_of(sub)
    if manual_total is not None:
        return manual_total == MANUAL_UNLIMITED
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
