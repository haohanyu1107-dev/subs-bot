from __future__ import annotations

import base64
import asyncio
import ipaddress
import json
import logging
import os
import re
import time
import socket
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import aiohttp
import yaml
from subs_features import SubscriptionRule, apply_subscription_rules

log = logging.getLogger(__name__)


# ── 2026-10-25：YAML 解析/序列化全局走 libyaml（C 实现）────────────────
# 纯 Python 版 PyYAML 处理 450KB / 1300 节点的配置：load 2.0s + dump 1.5s，
# libyaml 只要 0.33s + 0.31s（约 6 倍）。聚合后处理（apply_route / apply_ad /
# ensure_self_direct）每次都要 load + dump 整份配置，不开 C 加速时 egern
# 聚合要 21s。没有 libyaml 时自动回退纯 Python，不影响功能。
#
# ⚠️ libyaml 的 emitter 会把非 BMP 字符（🚀 🌍 🤖 等 emoji）写成
# "\U0001F680" 转义形式。虽然 YAML 语义等价，但配置难读、部分朴素解析器
# 可能不认，且会让「组名 == 规则引用」的字符串比对失效。
# 这里 dump 后把这类转义还原成原字符（正则开销 ~5ms，可忽略）。
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)

_NONBMP_ESC_RE = re.compile(r"\\U([0-9A-Fa-f]{8})")


def yaml_load(text: str):
    """safe_load 的 libyaml 加速版。"""
    return yaml.load(text, Loader=_YAML_LOADER)


def _restore_nonbmp(text: str) -> str:
    """把 libyaml 写出的 \\Uxxxxxxxx 还原成真实字符（emoji 等）。

    YAML 的 \\U 转义后面跟的是 **8 位** 十六进制码点（如 🚀 = \\U0001F680）。
    """
    if "\\U" not in text:
        return text

    def _sub(m):
        try:
            code = int(m.group(1), 16)
            if code > 0x10FFFF:
                return m.group(0)
            return chr(code)
        except (ValueError, OverflowError):
            return m.group(0)

    return _NONBMP_ESC_RE.sub(_sub, text)


def yaml_dump(data, sort_keys: bool = False) -> str:
    """safe_dump 的 libyaml 加速版（保持原有缩进/unicode 行为）。"""
    out = yaml.dump(data, Dumper=_YAML_DUMPER, allow_unicode=True,
                    sort_keys=sort_keys, default_flow_style=False)
    return _restore_nonbmp(out)


# ── 2026-10-25：Reality short-id 防浮点序列化 ───────────────────────
# 形如 016e4627 / 3206e665 的 hex 串如果写成未加引号的 YAML 标量，
# Go yaml（mihomo）会解析成 float，报 "invalid REALITY short ID" 拒载该节点。
# 订阅刷新后 short-id 内容随机，必须强制字符串标量。
# 注意：链路上 routing_ext / adblock_ext / ensure_self_direct 会反复
# safe_load+dump 整份配置，所以这里提供公共 dump 函数，所有序列化点都必须用它。
class _SidStr(str):
    """带「强制引号」标记的字符串。"""


def _sid_repr(dumper, data):
    return dumper.represent_scalar("tag:yaml.org,2002:str", str(data), style="'")


# 2026-10-25：必须同时注册到 C 加速版 Dumper。
# yaml.add_representer() 只注册到纯 Python 的 Dumper/SafeDumper，
# 而我们现在用 CSafeDumper（libyaml）—— 不注册会报
# "cannot represent an object: '0e41479758'" 直接 500。
for _dumper in {yaml.SafeDumper, getattr(yaml, "CSafeDumper", None), yaml.Dumper}:
    if _dumper is not None:
        _dumper.add_representer(_SidStr, _sid_repr)

# 危险形态 = 可被 YAML 解析器读成数值的串（纯整数被读成 int，科学计数/小数被读成
# float）。实测 mihomo（Go yaml.v3）：short-id 为 int/float 时报
# "invalid REALITY short ID" 拒载；指数大到 ParseFloat 溢出的串 yaml.v3 会
# 保持 string（如 3206e665 实测成功），但为覆盖全部边角，凡数值形态一律加引号。
# e 后带字母（如 89ead4cd/0f78）不是数值形态，无需引号。
_DANGEROUS_SID_RE = re.compile(
    r"^[+-]?[0-9]+$"
    r"|^[+-]?[0-9][0-9]*(\.[0-9]+)?([eE][+-]?[0-9]+)?$"
    r"|^\.[0-9]+([eE][+-]?[0-9]+)?$"
)


def _harden_short_ids(proxies: Any) -> None:
    """就地把 proxies 里所有 reality-opts.short-id 换成带引号标记的字符串。"""
    if not isinstance(proxies, list):
        return
    for p in proxies:
        if not isinstance(p, dict):
            continue
        ro = p.get("reality-opts")
        if isinstance(ro, dict) and isinstance(ro.get("short-id"), str):
            sid = ro["short-id"]
            if sid == "" or _DANGEROUS_SID_RE.match(sid):
                ro["short-id"] = _SidStr(sid)


def yaml_dump_hardened(data: Any) -> str:
    """safe_dump 的 hardened 版：proxygen 里的 Reality short-id 永远不被当成 float。

    所有对「含 proxies 的 Clash 配置」的 YAML 序列化都必须走这里
    （to_clash / routing_ext._inject_clash / adblock_ext._inject_clash /
    bot.ensure_self_direct）。
    """
    if isinstance(data, dict):
        _harden_short_ids(data.get("proxies"))
    return yaml_dump(data)

PROTO_RE = re.compile(
    r"^(?:ss|ssr|vmess|vless|trojan|hysteria2?|hy2|tuic|snell|wireguard|anytls|socks5(?:-tls)?)://\S+",
    re.I,
)


def _norm_inline_ech(raw):
    """2026-11-22：vless/trojan URI query ech= → 合规的 inline ECHConfig。

    对齐 Sub-Store ech-utils.js normalizeInlineEchConfigList：接受 base64
    （标准或 url-safe 字母表）+ 0-2 个 '=' padding；padding 长度按
    (4 - len%4) % 4 校验，为 3 或与声明不符视为无效返回 None。
    """
    cfg = str(raw or "").strip().rstrip(",")
    if not cfg:
        return None
    m = re.match(r"^([A-Za-z0-9+/]+|[A-Za-z0-9_-]+)(={0,2})$", cfg)
    if not m:
        return None
    body, pad = m.group(1), m.group(2)
    expected = (4 - len(body) % 4) % 4
    if len(pad) == 3 or (pad and len(pad) != expected):
        return None
    if expected and not pad:
        pad = "=" * expected
    return body + pad


# ── 机场「不限量」哨兵值 ────────────────────────────────────────────
# 很多机场在 subscription-userinfo 里塞天文数字表示「不限量/无限流量」，
# 而不是留空或给 0。实测：
#   饭饭云     total=10737418238926258000 B → 9999999999 GB (≈9.5 EB)
#   PLS自建内部版 total=1444758278897664 B  → 1314 TB（1314 = 一生一世）
#   Baby分享   total=558345748480 B        → 520 GB（520 = 我爱你，礼包额度，保留）
# 这类值直接显示会得到「[9999999999.00 GB]」这种无意义标签，
# 也会让「剩余可用/百分比」全部失真。超过阈值的总量一律视为「不限量」。
UNLIMITED_TOTAL_GB = 1024 * 1024  # 1 PB：正常机场套餐不会到这个量级


def is_unlimited_total(total_gb: float | None) -> bool:
    """总量是否是机场用来表示「不限量」的哨兵值。"""
    try:
        return float(total_gb) >= UNLIMITED_TOTAL_GB
    except (TypeError, ValueError):
        return False


def _trim_json_tail(text: str) -> str:
    """把「JSON 后面粘着垃圾」的串截断到第一个完整 JSON 对象。

    与 Node bot 的 trimJsonTail 对齐：vmess 原文 base64 解码后常常在
    JSON 结尾后面还挂着 #名称 / 加密流残片，直接 json.loads 会整体失败，
    节点就被静默丢弃。这里按花括号配平找到真正的 JSON 边界。
    """
    if not text:
        return text
    start = text.find("{")
    if start < 0:
        return text
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return text[start:]

def _b64decode(data: str) -> bytes | None:
    # 修复：URL 片段（#名称）不属于 base64 载荷，必须在解码前剥离，
    # 否则带 # 的 vmess 整段解码失败，节点被静默丢弃。
    s = str(data or "").split("#", 1)[0].strip()
    s = s.replace("-", "+").replace("_", "/")
    # 顺带剔除空白和非 base64 字符（对齐 Node 版容错）
    s = re.sub(r"[^A-Za-z0-9+/=]", "", s)
    pad = "=" * ((4 - len(s) % 4) % 4)
    try:
        return base64.b64decode(s + pad)
    except Exception:
        try:
            return base64.b64decode(s + pad, validate=False)
        except Exception:
            return None


def decode_maybe_base64(text: str) -> str:
    raw = _b64decode(text)
    if not raw:
        return text
    try:
        decoded = raw.decode("utf-8")
    except Exception:
        return text
    if "://" in decoded or "proxies:" in decoded or decoded.lstrip().startswith("{"):
        return decoded
    return text


# ── 2026-11-29：节点链接提取改为全文扫描 ─────────────────────────────
# 旧实现 PROTO_RE.match(line) 锚定行首，用户按「① vless://… / ② ss://…」
# 这种带编号的写法发过来时 100% 匹配失败，整条消息被回「未识别内容」；
# 一行贴多条时也只会 append 整行导致下游解析失败。
# PROTO_FIND_RE 去掉 ^ 锚，配合 finditer 全文抠链接。
PROTO_FIND_RE = re.compile(
    r"(?<![A-Za-z0-9+.\-])"
    r"(?:ss|ssr|vmess|vless|trojan|hysteria2?|hy2|tuic|snell|wireguard|anytls|socks5(?:-tls)?)://\S+",
    re.I,
)

# 聊天里粘过来常带的尾部标点/括号，提取后剥掉
_LINK_TAIL_JUNK = "。，、；：）】》」』,.;:)]}>'\"`·…"


def extract_share_links(text: str) -> list[str]:
    links: list[str] = []
    seen: set[str] = set()

    def _push(u: str) -> None:
        u = u.strip().rstrip(_LINK_TAIL_JUNK)
        if u and u not in seen and PROTO_RE.match(u):
            seen.add(u)
            links.append(u)

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        # ① 全文抠链接：容忍「① 」编号前缀、markdown 包裹、一行多条
        found = PROTO_FIND_RE.findall(line)
        if found:
            for u in found:
                _push(u)
            continue
        # ② 整行当 base64（整份订阅内容）
        raw = _b64decode(line)
        if raw:
            try:
                decoded = raw.decode("utf-8")
            except Exception:
                continue
            for sub in decoded.splitlines():
                for u in PROTO_FIND_RE.findall(sub.strip()):
                    _push(u)
    return links


def node_name_from_url(url: str) -> str:
    if "#" in url:
        return unquote(url.split("#", 1)[1]) or "未命名"
    try:
        return urlparse(url).scheme.upper() + " 节点"
    except Exception:
        return "未命名"


def parse_vmess(url: str) -> dict[str, Any] | None:
    try:
        raw = url.split("://", 1)[1]
        decoded = _b64decode(raw)
        if not decoded:
            return None
        text = decoded.decode("utf-8", "replace")
        # 先按 JSON 括号配平截断，再解析；避免尾部粘带的名称/残片导致整体失败
        text = _trim_json_tail(text)
        data = json.loads(text or "{}")
    except Exception:
        return None
    name = data.get("ps") or "vmess"
    node = {
        "name": str(name),
        "type": "vmess",
        "server": data.get("add"),
        "port": int(data.get("port") or 0),
        "uuid": data.get("id"),
        "alterId": int(data.get("aid") or 0),
        "cipher": data.get("scy") or "auto",
        "network": data.get("net") or "tcp",
        "tls": True if data.get("tls") in ("tls", True, "1") else False,
        "share": url,
    }
    if data.get("sni") or data.get("host"):
        node["servername"] = data.get("sni") or data.get("host")
    vmnet = str(data.get("net") or "").lower()
    if vmnet == "xhttp" and data.get("path"):
        # 2026-11-22：vmess JSON 的 XHTTP 传输此前被当普通 ws 落盘，mode
        # （v2rayN 把它放在 type 字段）全丢。对齐 Sub-Store vmess JSON parser。
        node["xhttp-opts"] = {
            "path": data.get("path"),
            "host": data.get("host") or "",
            "mode": data.get("type") or "auto",
        }
    elif data.get("path"):
        node["ws-opts"] = {"path": data.get("path"), "headers": {"Host": data.get("host") or ""}}
    return node


def _b64url_decode(text: str) -> str:
    """SSR 用的是 urlsafe base64 且常被去掉 padding。"""
    s = str(text or "").strip().replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    try:
        return base64.b64decode(s).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""


def parse_ssr(url: str) -> dict[str, Any] | None:
    """解析 ``ssr://`` （ShadowsocksR）。

    2026-10-25：之前完全没有 SSR 分支，SSR URI 会掉进通用 urlparse，
    把整段 base64 当成 hostname、port 归零 → 节点必死（实测 Clash 能写出
    type: ssr 但 server 是 base64 串）。

    格式：``ssr://base64(host:port:protocol:method:obfs:base64url(password)/?params)``
    参数：obfsparam / protoparam / remarks / group，值均为 base64url。
    """
    raw = str(url or "").strip()
    body = raw[len("ssr://"):] if raw.lower().startswith("ssr://") else raw
    body = body.split("#", 1)[0]
    decoded = _b64url_decode(body)
    if not decoded:
        return None
    main, _, query = decoded.partition("/?")
    if not query:
        main, _, query = decoded.partition("?")
    parts = main.split(":")
    if len(parts) < 6:
        return None
    host = parts[0].strip()
    try:
        port = int(parts[1])
    except (TypeError, ValueError):
        return None
    protocol, method, obfs = parts[2], parts[3], parts[4]
    # 密码里可能含冒号，从第 6 段到末尾全部拼回去
    password = _b64url_decode(":".join(parts[5:]))
    qs: dict[str, str] = {}
    if query:
        for kv in query.split("&"):
            if "=" not in kv:
                continue
            k, _, v = kv.partition("=")
            qs[k] = v
    remarks = _b64url_decode(qs.get("remarks", "")) or ""
    node: dict[str, Any] = {
        "name": remarks.strip() or host,
        "type": "ssr",
        "server": host,
        "port": port,
        "cipher": method or "aes-256-cfb",
        "password": password,
        "protocol": protocol or "origin",
        "obfs": obfs or "plain",
        "share": raw,
    }
    if qs.get("obfsparam"):
        node["obfs-param"] = _b64url_decode(qs["obfsparam"])
    if qs.get("protoparam"):
        node["protocol-param"] = _b64url_decode(qs["protoparam"])
    if qs.get("group"):
        node["group"] = _b64url_decode(qs["group"])
    return node


def parse_share_link(url: str) -> dict[str, Any] | None:
    lower = url.lower()
    if lower.startswith("vmess://"):
        return parse_vmess(url)
    if lower.startswith("ssr://"):
        return parse_ssr(url)
    name = node_name_from_url(url)
    try:
        u = urlparse(url.split("#", 1)[0])
        host = u.hostname or ""
        # urlparse defers invalid port errors until this property is read.
        # TUIC's historical ':@:' form is recovered by the branch below.
        try:
            port = u.port or 0
        except ValueError:
            if u.scheme.lower() != "tuic":
                return None
            port = 0
    except (ValueError, TypeError):
        return None
    scheme = (u.scheme or "unknown").lower()
    if scheme == "hy2":
        scheme = "hysteria2"
    username = unquote(u.username or "")
    password = unquote(u.password or "")
    qs = {k: v[0] for k, v in parse_qs(u.query).items()}
    node: dict[str, Any] = {"name": name, "type": scheme, "server": host, "port": port, "share": url}
    if scheme == "vless":
        node.update({
            "uuid": username,
            "encryption": qs.get("encryption") or "none",
            "tls": qs.get("security") in ("tls", "reality"),
            "flow": qs.get("flow") or "",
            "network": qs.get("type") or "tcp",
            "client-fingerprint": qs.get("fp") or "chrome",
            "servername": qs.get("sni") or "",
        })
        if qs.get("security") == "reality":
            node["reality-opts"] = {"public-key": qs.get("pbk") or "", "short-id": qs.get("sid") or ""}
        # 2026-10-18：ws/grpc 传输参数此前没落到结构化字段，导致
        # Surge/Loon/Egern 这些按字段生成的格式把 ws 节点降级成裸 TCP。
        net = (qs.get("type") or "").lower()
        if net == "ws":
            node["ws-opts"] = {
                "path": qs.get("path") or "/",
                "headers": {"Host": qs.get("host") or qs.get("sni") or ""},
            }
        elif net == "grpc":
            node["grpc-opts"] = {"grpc-service-name": qs.get("serviceName") or ""}
        elif net == "xhttp":
            # 2026-11-22：vless URI type=xhttp 此前只留 network 裸值，path/host/mode
            # 全丢（导出 URI / Surge 行同样丢）。对齐 Sub-Store parser 1966 行行为。
            node["xhttp-opts"] = {
                "path": qs.get("path") or "/",
                "host": qs.get("host") or qs.get("sni") or "",
                "mode": qs.get("mode") or "auto",
            }
        elif net == "httpupgrade":
            # 2026-11-22：httpupgrade 落 ws-opts + v2ray-http-upgrade，
            # 复用现有 sing-box ws→httpupgrade 映射与 mihomo 兼容写法。
            node["ws-opts"] = {
                "path": qs.get("path") or "/",
                "headers": {"Host": qs.get("host") or qs.get("sni") or ""},
                "v2ray-http-upgrade": True,
            }
        # 2026-11-22：URI query ech= → ech-opts（对齐 Sub-Store ech-utils）。
        ech_raw = qs.get("ech")
        if ech_raw:
            ech_cfg = _norm_inline_ech(ech_raw)
            if ech_cfg:
                node["ech-opts"] = {"enable": True, "config": ech_cfg}
        if qs.get("alpn"):
            node["alpn"] = qs["alpn"].split(",")
        if qs.get("allowInsecure") in ("1", "true", "True"):
            node["skip-cert-verify"] = True
    elif scheme == "trojan":
        node.update({
            "password": username,
            "sni": qs.get("sni") or host,
            "skip-cert-verify": qs.get("allowInsecure") in ("1", "true", "True"),
        })
        # 2026-11-22：trojan URI 此前只填 password/sni 三字段，type/path/host/mode/
        # serviceName/ech 全丢，ws/grpc/xhttp/httpupgrade 节点全降级裸 TCP。
        # trojan 天生 TLS，tls 布尔不强设；对齐 Sub-Store trojan parser 行为。
        net = (qs.get("type") or "").lower()
        if net == "ws":
            node["network"] = "ws"
            node["ws-opts"] = {
                "path": qs.get("path") or "/",
                "headers": {"Host": qs.get("host") or qs.get("sni") or ""},
            }
        elif net == "grpc":
            node["network"] = "grpc"
            node["grpc-opts"] = {"grpc-service-name": qs.get("serviceName") or ""}
        elif net == "xhttp":
            node["network"] = "xhttp"
            node["xhttp-opts"] = {
                "path": qs.get("path") or "/",
                "host": qs.get("host") or qs.get("sni") or "",
                "mode": qs.get("mode") or "auto",
            }
        elif net == "httpupgrade":
            node["network"] = "httpupgrade"
            node["ws-opts"] = {
                "path": qs.get("path") or "/",
                "headers": {"Host": qs.get("host") or qs.get("sni") or ""},
                "v2ray-http-upgrade": True,
            }
        ech_raw = qs.get("ech")
        if ech_raw:
            ech_cfg = _norm_inline_ech(ech_raw)
            if ech_cfg:
                node["ech-opts"] = {"enable": True, "config": ech_cfg}
        if qs.get("alpn"):
            node["alpn"] = qs["alpn"].split(",")
    elif scheme == "ss":
        # ss://base64(method:pass)@host:port or ss://method:pass@host:port
        method = ""
        pwd = ""
        if username and ":" not in username and not password:
            decoded = _b64decode(username)
            if decoded and b":" in decoded:
                method, pwd = decoded.decode("utf-8", "ignore").split(":", 1)
        elif username and password:
            method, pwd = username, password
        elif "@" not in url:
            body = url.split("://", 1)[1].split("#", 1)[0]
            decoded = _b64decode(body)
            if decoded and b"@" in decoded:
                method_pass, hostport = decoded.decode("utf-8", "ignore").split("@", 1)
                method, pwd = method_pass.split(":", 1)
                if ":" in hostport:
                    host, port_s = hostport.rsplit(":", 1)
                    node["server"], node["port"] = host, int(port_s)
        node.update({"cipher": method or "aes-256-gcm", "password": pwd})
        # 2026-10-28：SIP003 插件参数（obfs / v2ray-plugin）解析回来，
        # 否则带插件的链接当作普通 ss 转出，客户端连不上。
        plugin_raw = qs.get("plugin") or ""
        if plugin_raw:
            segs = plugin_raw.split(";")
            node["plugin"] = segs[0]
            opts: dict[str, Any] = {}
            for seg in segs[1:]:
                if "=" in seg:
                    k, v = seg.split("=", 1)
                    opts[k] = v
                elif seg:
                    opts[seg] = True
            if opts:
                node["plugin-opts"] = opts
    elif scheme == "hysteria2":
        node.update({
            "password": username or password or qs.get("auth") or "",
            "sni": qs.get("sni") or "",
            "skip-cert-verify": qs.get("insecure") in ("1", "true", "True"),
        })
    elif scheme == "tuic":
        # ⚠️ 部分机场的 TUIC 分享链接畸形：端口段为空（`uuid:pass@host:@:`），
        #    且 `uuid:password` 之间的冒号被 URL 编码成 %3A，导致 Python 的
        #    urlparse 整段错位 —— username 吃掉 "uuid:pass@host"、hostname/port 全为 None。
        #    实测 18 个 TUIC 节点里 14 个中招，server/port 变空、uuid 里混进 host。
        #    回退：先 unquote，再按 `uuid:password@host:port` 结构解析。
        if not host or not port:
            body = unquote(url.split("://", 1)[1].split("#", 1)[0].split("?", 1)[0])
            m = re.match(
                r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
                r":([^@]*)@([^:@]+):?(\d*)",
                body,
            )
            if m:
                uid, pwd, hostpart, portstr = m.group(1), m.group(2), m.group(3), m.group(4)
                try:
                    pnum = int(portstr)
                except ValueError:
                    pnum = 0
                node["server"] = hostpart
                node["port"] = pnum
                node.update({
                    "uuid": uid,
                    "password": pwd or uid,
                    "sni": qs.get("sni") or "",
                    "udp-relay-mode": qs.get("udp_relay_mode") or "native",
                    "congestion-controller": qs.get("congestion_control") or "bbr",
                    "skip-cert-verify": qs.get("allow_insecure") in ("1", "true", "True"),
                })
                return node
        node.update({
            "uuid": username,
            "password": password or username,
            "sni": qs.get("sni") or "",
            "udp-relay-mode": qs.get("udp_relay_mode") or "native",
            "congestion-controller": qs.get("congestion_control") or "bbr",
            "skip-cert-verify": qs.get("allow_insecure") in ("1", "true", "True"),
        })
    elif scheme == "anytls":
        # anytls://<password>@host:port?sni=...&insecure=1
        node.update({
            "password": password or username or qs.get("password") or "",
            "sni": qs.get("sni") or "",
            "skip-cert-verify": qs.get("insecure") in ("1", "true", "True"),
            "client-fingerprint": qs.get("fp") or "chrome",
        })
        # 2026-12-26：anytls + Reality（pbk/sid）此前被丢弃 -> Clash 输出缺 reality-opts，
        # 客户端按普通 TLS 握手必失败；Sub-Store 也会静默丢掉这类节点。
        if qs.get("pbk"):
            node["reality-opts"] = {
                "public-key": qs.get("pbk") or "",
                "short-id": qs.get("sid") or "",
            }
    else:
        node["raw"] = url
    return node


def normalize_private_node(node: dict[str, Any]) -> dict[str, Any]:
    """Map private protocol names to their standard wire-compatible type.

    Some providers expose VLESS-Reality nodes as ``x365://``.  Clash-family
    consumers happen to tolerate the private label, but URI/Base64/Egern
    renderers cannot.  Keep the original share URL untouched while normalizing
    the parsed type so every output format sees the same node.
    """
    if not isinstance(node, dict):
        return node
    if str(node.get("type") or "").lower() == "x365":
        item = dict(node)
        item["type"] = "vless"
        return item
    return node


def node_identity(node: dict[str, Any]) -> tuple[str, ...]:
    """Connection-identity key for a node.

    The display name is intentionally excluded: providers emit the same
    server hundreds of times with a different emoji/region label, and those
    are one node as far as the client is concerned.
    """
    parts: list[Any] = [
        node.get("type"), node.get("server"), node.get("port"),
        node.get("uuid"), node.get("password"), node.get("cipher"),
        node.get("network"), node.get("servername") or node.get("sni"),
        node.get("flow"), node.get("alterId"),
        node.get("obfs"), node.get("obfs-password"),
    ]
    ws = node.get("ws-opts") or node.get("ws_opts") or {}
    if isinstance(ws, dict):
        headers = ws.get("headers") if isinstance(ws.get("headers"), dict) else {}
        parts += [ws.get("path"), headers.get("Host") or headers.get("host")]
    grpc = node.get("grpc-opts") or node.get("grpc_opts") or {}
    if isinstance(grpc, dict):
        parts.append(grpc.get("grpc-service-name"))
    reality = node.get("reality-opts") or node.get("reality_opts") or {}
    if isinstance(reality, dict):
        parts += [reality.get("public-key"), reality.get("short-id")]
    # 2026-10-25：vless 的 encryption 进身份。`none` 与 `mlkem768x25519plus`
    # 是两种不同握手方式，但旧 key 不含它 —— 同 server+uuid 的两个变体会被判
    # 重复，后一个（通常是 mlkem 变体）被静默丢掉。只对 vless 取，
    # 避免污染其他协议（ss 的 cipher 已在上面单独计入）。
    if str(node.get("type") or "").lower() == "vless":
        parts.append(node.get("encryption") or node.get("sec"))
    return tuple("" if p is None else str(p) for p in parts)


PLACEHOLDER_HOSTS = {"empty.node", "localhost", "0.0.0.0", "127.0.0.1", "::1"}


def is_placeholder_host(node: dict[str, Any]) -> bool:
    """机场公告/占位条目常写成 trojan://uuid@empty.node:443，别让它占一个节点位。"""
    host = str(node.get("server") or "").strip().lower()
    if not host:
        return False
    if host in PLACEHOLDER_HOSTS:
        return True
    return host.endswith((".example.com", ".example.net", ".example.org"))


def dedup_nodes(nodes: list[dict[str, Any]], limit: int | None = None) -> list[dict[str, Any]]:
    """Drop nodes that repeat an already-seen connection, preserving order."""
    seen: set[tuple[str, ...]] = set()
    out: list[dict[str, Any]] = []
    for node in nodes:
        node = normalize_private_node(node)
        if is_placeholder_host(node):
            continue
        key = node_identity(node)
        if key in seen:
            continue
        seen.add(key)
        out.append(node)
        if limit is not None and len(out) >= limit:
            break
    return out


def dedup_names(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """确保节点名称唯一。

    不同机场常给出同名节点（如两家都有「🇯🇵 日本 Oracle 01」），而 Clash 系
    客户端要求 proxy 名称全局唯一，否则报 duplicate name 并拒绝加载整个配置
    （实测聚合 325 节点时 6 个重名 → 配置完全无法使用）。
    这里给重复项加序号后缀（name (2)、(3)…），保留全部节点而不是丢弃。
    """
    seen: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for node in nodes:
        item = dict(node)
        base = str(item.get("name") or "未命名").strip() or "未命名"
        if base not in seen:
            seen[base] = 1
            item["name"] = base
            out.append(item)
            continue
        # 已出现过：追加 (2)、(3)… 直到不冲突
        n = seen[base] + 1
        candidate = f"{base} ({n})"
        while candidate in seen:
            n += 1
            candidate = f"{base} ({n})"
        seen[base] = n
        seen[candidate] = 1
        item["name"] = candidate
        out.append(item)
    return out


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def parse_json_meta(text: str) -> dict[str, Any]:
    """从 JSON 订阅配置里提取元信息（名称/流量/到期）。

    机场的 JSON 订阅常把套餐信息放在顶层或嵌套对象里，各家字段名不统一，
    这里把常见的几种都认一遍；认不出返回空值（不影响节点解析）。
    """
    out: dict[str, Any] = {"title": "", "traffic_used": None, "traffic_total": None, "expire": None}
    raw = (text or "").strip()
    if not raw.startswith("{"):
        return out
    try:
        j = json.loads(raw)
    except Exception:
        return out
    if not isinstance(j, dict):
        return out

    # ── 名称 ──
    name_candidates = [
        j.get("name"), j.get("title"), j.get("remark"), j.get("profile_name"),
        (j.get("profile") or {}).get("name") if isinstance(j.get("profile"), dict) else None,
        (j.get("profile") or {}).get("title") if isinstance(j.get("profile"), dict) else None,
        (j.get("subscription") or {}).get("name") if isinstance(j.get("subscription"), dict) else None,
        (j.get("info") or {}).get("name") if isinstance(j.get("info"), dict) else None,
    ]
    for cand in name_candidates:
        s = str(cand or "").strip()
        # 过滤内部标识（长 hex / 纯 token）
        if 2 <= len(s) <= 64 and not re.fullmatch(r"[0-9a-f-]{16,}", s, re.I):
            out["title"] = s
            break

    # ── 流量 / 到期 ──
    sources = [j]
    for key in ("subscription", "traffic", "info", "user_info", "userInfo", "usage"):
        v = j.get(key)
        if isinstance(v, dict):
            sources.append(v)
    for src in sources:
        up = _num(src.get("upload", src.get("up")))
        dl = _num(src.get("download", src.get("down")))
        total = _num(src.get("total", src.get("traffic_total")))
        if total and total > 0:
            # 2026-11-27：原来「<1e9 当作 GB」，500MB 套餐（total=524288000）
            # 会被原样当 GB（5.2 亿 GB）并判成「不限量」，对试用档过度承诺。
            # 改成用 used/total 的关系判断量级：used 比 total 大且已达 MB 级，
            # 说明两者都是字节；否则按来源声明（GB）解释。
            divisor = 1.0
            if total >= 1e9:
                divisor = 1024 ** 3
            elif (up + dl) > total and (up + dl) >= 1e6:
                divisor = 1024 ** 3
            out["traffic_total"] = total / divisor
            out["traffic_used"] = (up + dl) / divisor
        exp = _num(src.get("expire", src.get("expire_at", src.get("expired_at"))))
        if exp and exp > 0:
            # 兼容秒 / 毫秒
            out["expire"] = int(exp / 1000) if exp > 1e12 else int(exp)
        if out["traffic_total"] or out["expire"]:
            break
    return out


def _repair_node(node: dict[str, Any]) -> dict[str, Any] | None:
    """修复（或丢弃）源站给出的畸形节点。

    实测某些机场的 TUIC 节点把 server/port 塞进了 uuid 字段：
        server: "", port: 0, uuid: "26f9...%3A...%3D%3D@47.76.254.117"
    这种节点客户端根本无法连接，还会让 mihomo 拒绝加载整份配置
    （报 "proxy xxx has unset fields: server"）。这里尝试从 uuid 里救回
    server/port；救不回就返回 None（由调用方丢弃）。
    """
    raw_uuid = str(node.get("uuid") or "")
    # Old imported TUIC rows can contain uuid%3Apassword in the uuid field.
    # Repair credentials even when server/port are already valid: sing-box
    # rejects the entire config for a non-UUID TUIC identifier.
    if str(node.get("type") or "").lower() == "tuic":
        decoded = unquote(raw_uuid.split("@", 1)[0])
        match = re.fullmatch(
            r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}):(.+)",
            decoded,
        )
        if match:
            node = dict(node)
            node["uuid"] = match.group(1)
            if not node.get("password"):
                node["password"] = match.group(2)
    server = str(node.get("server") or "").strip()
    port = node.get("port")
    if server and port:
        return node
    # 有 server 但 port 缺失/非法（源站给了 `:@:` 这种空端口段）：
    # 按既有约定补默认端口 443，而不是丢弃 —— TUIC/Hysteria2 默认就走 443。
    if server and not port:
        try:
            pnum = int(port)
        except (TypeError, ValueError):
            pnum = 0
        if not (0 < pnum <= 65535):
            fixed = dict(node)
            fixed["port"] = 443
            return fixed
    # 从 uuid 尾部找 "@host:port" 或 "@host"
    uuid = raw_uuid
    if "@" in uuid:
        tail = uuid.rsplit("@", 1)[-1]
        host, _, port_s = tail.rpartition(":")
        if not host:
            host, port_s = tail, ""
        host = host.strip()
        if host and re.fullmatch(r"[A-Za-z0-9._\-\[\]:]+", host):
            fixed = dict(node)
            fixed["server"] = host
            if port_s.isdigit() and 0 < int(port_s) <= 65535:
                fixed["port"] = int(port_s)
            elif not fixed.get("port"):
                fixed["port"] = 443  # TUIC 默认端口
            # uuid 只保留 @ 之前的部分
            if not fixed.get("uuid") or "@" in str(fixed["uuid"]):
                fixed["uuid"] = uuid.rsplit("@", 1)[0]
            if fixed.get("server") and fixed.get("port"):
                return fixed
    # 无法修复：server 或 port 仍缺失 → 丢弃（否则客户端拒绝加载整份配置）
    if not server or not port:
        return None
    return node


def sanitize_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """修复/丢弃畸形节点，保证输出配置能被客户端加载。"""
    out: list[dict[str, Any]] = []
    for n in nodes:
        if not isinstance(n, dict):
            continue
        fixed = _repair_node(n)
        if fixed is not None:
            out.append(fixed)
    return out


def parse_nodes_from_text(text: str) -> list[dict[str, Any]]:
    text = decode_maybe_base64(text.strip())
    nodes: list[dict[str, Any]] = []
    # clash yaml / clash json
    # 注意：JSON 里键是带引号的 "proxies":，只判断 "proxies:" 会漏掉整个 JSON 格式
    if "proxies:" in text or '"proxies"' in text:
        try:
            data = yaml_load(text)
            proxies = data.get("proxies") if isinstance(data, dict) else None
            if isinstance(proxies, list):
                for p in proxies:
                    if isinstance(p, dict) and p.get("name"):
                        item = dict(p)
                        item.setdefault("share", "")
                        nodes.append(item)
                if nodes:
                    return dedup_nodes(nodes, MAX_NODES_PER_SUB)
        except Exception:
            pass
    # sing-box json
    if text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
            outbounds = data.get("outbounds") if isinstance(data, dict) else None
            if isinstance(outbounds, list):
                for ob in outbounds:
                    if not isinstance(ob, dict):
                        continue
                    if ob.get("type") in ("direct", "block", "dns", "selector", "urltest"):
                        continue
                    name = ob.get("tag") or ob.get("type") or "node"
                    node = {"name": name, "type": ob.get("type"), "share": ""}
                    node.update({k: v for k, v in ob.items() if k not in ("tag",)})
                    nodes.append(node)
                if nodes:
                    return dedup_nodes(nodes, MAX_NODES_PER_SUB)
        except Exception:
            pass
    for link in extract_share_links(text):
        node = parse_share_link(link)
        if node:
            nodes.append(node)
    return dedup_nodes(nodes, MAX_NODES_PER_SUB)


def _decode_profile_title(raw: str) -> str:
    raw = (raw or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    try:
        if raw.lower().startswith("base64:"):
            decoded = _b64decode(raw.split(":", 1)[1])
            if decoded:
                return decoded.decode("utf-8", "ignore").strip()
        if re.fullmatch(r"[A-Za-z0-9+/=_-]+", raw) and len(raw) >= 8:
            decoded = _b64decode(raw)
            if decoded:
                text = decoded.decode("utf-8", "ignore").strip()
                if text and (not text.isascii() or any("\u4e00" <= ch <= "\u9fff" for ch in text)):
                    return text
    except Exception:
        pass
    return unquote(raw)


def _filename_from_disposition(value: str) -> str:
    if not value:
        return ""
    m = re.search(r"filename\*=(?:UTF-8''|utf-8'')([^;]+)", value, re.I)
    if m:
        return unquote(m.group(1).strip().strip('"'))
    m = re.search(r"filename=([^;]+)", value, re.I)
    if m:
        return unquote(m.group(1).strip().strip('"').strip("'"))
    return ""


def parse_subscription_headers(headers: aiohttp.typedefs.LooseHeaders | dict[str, str]) -> dict[str, Any]:
    info: dict[str, Any] = {
        "traffic_used": None,
        "traffic_total": None,
        "expire_at": None,
        "profile_name": None,
        "remain_hint": None,
        "used_hint": None,
        "total_hint": None,
        "expire_hint": None,
    }
    h = {str(k).lower(): str(v) for k, v in dict(headers).items()}
    userinfo = h.get("subscription-userinfo") or ""
    kv = {}
    for part in userinfo.split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            kv[k.strip()] = v.strip()
    try:
        upload = float(kv.get("upload") or 0)
        download = float(kv.get("download") or 0)
        total = float(kv.get("total") or 0)
        if total > 0:
            info["traffic_used"] = (upload + download) / (1024 ** 3)
            info["traffic_total"] = total / (1024 ** 3)
            # 机场用天文数字表示「不限量」→ 标记出来，展示层据此改写文案
            if is_unlimited_total(info["traffic_total"]):
                info["unlimited"] = True
    except Exception:
        pass
    try:
        if kv.get("expire"):
            info["expire_at"] = int(float(kv["expire"]))
    except Exception:
        pass
    name = (
        _decode_profile_title(h.get("profile-title") or "")
        or _filename_from_disposition(h.get("content-disposition") or "")
        or _decode_profile_title(h.get("content-disposition") or "")
    )
    name = name.replace(".yaml", "").replace(".yml", "").replace(".txt", "").strip()
    if name:
        info["profile_name"] = name[:64]
    return info


# 单条订阅最多保留/输出的节点数。超过这个量级的节点列表对客户端没有意义，
# 但一次转换会占用约 1GB 内存（2GB 的机器会直接被 OOM kill）。
MAX_NODES_PER_SUB = 3000

# 机场常把流量/到期信息写进正文（节点名或注释），而不是标准响应头。
# 关键词里可能插零宽字符防抓取（"剩\u200b余流量"），匹配前必须先清掉。
INVIS_RE = re.compile(
    "[\u00a0\u180e\u2000-\u200f\u2028\u2029\u202f\u205f\u2060-\u2064"
    "\u206a-\u206f\ufeff\ufff9-\ufffb]"
)
_SIZE_RE = r"([0-9]+(?:\.[0-9]+)?\s*(?:TB|GB|MB|KB|T|G|M|K)\s*B?)"


def parse_flow_hints(body: str) -> dict[str, Any]:
    """从订阅正文里抓流量/到期线索（机场常不给标准 subscription-userinfo 头）。

    覆盖两种写法：
      - Clash YAML 节点名：``- name: 剩余流量：399.51 GB``
      - 通用注释/文本：``套餐到期：长期有效`` / ``距离下次重置剩余：22 天``
    只返回确实解析到的字段，未命中保持 None。
    """
    out: dict[str, Any] = {}
    text = INVIS_RE.sub("", body or "")
    if not text:
        return out
    window = text[:200000]
    size = _SIZE_RE
    m = re.search(r"(?:剩余流量|剩余|Remaining|remain)[:：\s│|]*" + size, window, re.I)
    if m:
        out["remain_hint"] = m.group(1).strip()
    m = re.search(r"(?:已用流量|已用|Used|used)[:：\s│|]*" + size, window, re.I)
    if m:
        out["used_hint"] = m.group(1).strip()
    m = re.search(r"(?:总流量|总计|Total|total)[:：\s│|]*" + size, window, re.I)
    if m:
        out["total_hint"] = m.group(1).strip()
    m = re.search(r"(?:套餐到期|到期时间|过期时间|到期|Expire)[:：\s│|]*([0-9]{4}[-/][0-9]{1,2}[-/][0-9]{1,2})", window, re.I)
    if m:
        out["expire_hint"] = m.group(1).strip()
    elif re.search(r"(?:套餐到期|到期时间|过期时间|到期)[:：\s│|]*(长期有效|永久|不限时|永不过期)", window):
        out["expire_hint"] = "长期有效"
    m = re.search(r"(?:距离下次重置剩余|距下次重置|重置剩余)[:：\s│|]*([0-9]+)\s*天", window)
    if m:
        out["reset_days"] = int(m.group(1))
    return out


def _hint_to_gb(value: str | None) -> float | None:
    """把 '399.51 GB' / '1.68TB' 这类文本转成 GB 数值。"""
    if not value:
        return None
    m = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([TGMK])\s*B?", value.strip(), re.I)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2).upper()
    factor = {"T": 1024.0, "G": 1.0, "M": 1 / 1024.0, "K": 1 / (1024.0 * 1024.0)}[unit]
    return num * factor


def apply_flow_hints(meta: dict[str, Any], body: str) -> dict[str, Any]:
    """标准头缺失时，用正文线索补全 meta（不覆盖已有值）。"""
    hints = parse_flow_hints(body)
    if not hints:
        return meta
    if meta.get("traffic_used") is None and hints.get("used_hint"):
        used = _hint_to_gb(hints["used_hint"])
        if used is not None:
            meta["traffic_used"] = used
    if meta.get("traffic_total") is None and hints.get("total_hint"):
        total = _hint_to_gb(hints["total_hint"])
        if total is not None:
            meta["traffic_total"] = total
    # 只有「剩余」时，反推总量：total = used + remain（无 used 则视为 0）
    if meta.get("traffic_total") is None and hints.get("remain_hint"):
        remain = _hint_to_gb(hints["remain_hint"])
        if remain is not None:
            used = meta.get("traffic_used") or 0.0
            meta["traffic_total"] = used + remain
            meta["traffic_used"] = used
    if meta.get("expire_at") is None and hints.get("expire_hint") and hints["expire_hint"] != "长期有效":
        try:
            dt = datetime.strptime(hints["expire_hint"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            meta["expire_at"] = int(dt.timestamp())
        except Exception:
            pass
    for key in ("remain_hint", "used_hint", "total_hint", "expire_hint"):
        if hints.get(key):
            meta[key] = hints[key]
    if hints.get("reset_days") is not None:
        meta["reset_days"] = hints["reset_days"]
    return meta


def fetch_err_kind(err: str) -> str:
    """把拉取错误文本归类：dns / refused / tls / timeout / reset / other（与 Node bot fetchFailKind 对应）。"""
    t = str(err or "")
    low = t.lower()
    if t.startswith("[dns]") or re.search(r"name or service not known|nodename nor servname|no address associated|"
                                          r"getaddrinfo failed|nxdomain|cannot connect to host .*\[(-2|-5|11001)\]", low):
        return "dns"
    if t.startswith("[refused]") or "connection refused" in low or "errno 111" in low:
        return "refused"
    if t.startswith("[tls]") or re.search(r"ssl|certificate|cert_verify", low):
        return "tls"
    if t.startswith("[timeout]") or "timeout" in low or "timed out" in low:
        return "timeout"
    if t.startswith("[reset]") or "reset by peer" in low or "server disconnected" in low:
        return "reset"
    return "other"


def _fetch_err_text(e: BaseException, url: str = "") -> str:
    """网络异常 → 带类型前缀的错误文本，例如「[dns] 域名解析失败：…」。"""
    import asyncio as _asyncio
    raw = str(e) or type(e).__name__
    if isinstance(e, (_asyncio.TimeoutError, TimeoutError)):
        return "[timeout] 连接超时"
    if isinstance(e, aiohttp.ClientConnectorCertificateError) or isinstance(e, aiohttp.ClientSSLError):
        return "[tls] TLS 证书异常：" + raw[:120] + _tls_help(url)
    if isinstance(e, aiohttp.ClientConnectorError):
        os_err = getattr(e, "os_error", None)
        import socket as _socket
        if isinstance(os_err, _socket.gaierror):
            return "[dns] 域名解析失败：" + raw[:120]
        if isinstance(os_err, ConnectionRefusedError):
            return "[refused] 端口拒绝连接：" + raw[:120]
    if isinstance(e, (aiohttp.ServerDisconnectedError, ConnectionResetError)):
        return "[reset] 连接被重置：" + raw[:120]
    kind = fetch_err_kind(raw)
    return (f"[{kind}] " if kind != "other" else "") + raw[:200]


MAX_FETCH_BYTES = 12 * 1024 * 1024


def _public_resolve_sync(host: str, timeout: float = 3.0) -> list:
    # 用公共 DNS 的 DoH（阿里 / Cloudflare）取真实地址，绕开本机 mihomo 的 fake-ip 劫持。
    # 不引入 dnspython：直接发 HTTP 请求解析 JSON。
    # 2026-10-28：DoH 全挂时不能返回空列表（等于放行），改走系统解析兜底，
    # 系统解析拿到 fake-ip 段时判为「无法确认」交给调用方，避免误杀也避免静默失效。
    import urllib.request

    out: list = []
    for url in (
        f"https://223.5.5.5/resolve?name={quote(host)}&type=A",
        f"https://cloudflare-dns.com/dns-query?name={quote(host)}&type=A",
    ):
        try:
            req = urllib.request.Request(url, headers={"accept": "application/dns-json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:
            continue
        for ans in data.get("Answer") or []:
            if ans.get("type") not in (1, 28):
                continue
            try:
                out.append(ipaddress.ip_address(str(ans.get("data"))))
            except ValueError:
                continue
        if out:
            break
    if out:
        return out
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        raise OSError(f"dns fail: {host}")
    for info in infos:
        try:
            out.append(ipaddress.ip_address(info[4][0].split("%")[0]))
        except ValueError:
            continue
    return out


def _addr_blocked(ip) -> bool:
    # 2026-10-28：本机 mihomo 的 fake-ip 段（198.18.0.0/16）在本机解析里是常态，
    # 它并不指向真实内网，拦截它会让订阅全部抓取失败。实际目标由 _guard_url 用
    # 公网 DNS 复核，所以这里直接跳过 fake-ip 段。
    if ip.version == 4 and ipaddress.ip_address("198.18.0.0") <= ip <= ipaddress.ip_address("198.19.255.255"):
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _guard_host_checks(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"unsupported scheme: {parsed.scheme}")
    host = (parsed.hostname or "").strip("[]").lower()
    if host in {"localhost", "localhost.localdomain", "ip6-localhost"}:
        raise ValueError(f"blocked internal target: {host}")
    try:
        direct = ipaddress.ip_address(host)
    except ValueError:
        direct = None
    if direct is not None and _addr_blocked(direct):
        raise ValueError(f"blocked internal target: {host}")
    return host


async def guard_url_async(url: str, timeout: float = 3.0) -> None:
    """异步版内网闸门：DNS 解析丢线程池，不阻塞事件循环。

    2026-11-27：原来 async 抓取路径里直接调同步 DoH + getaddrinfo，
    每条订阅至少 1 次、最多 7 次，单次最长 6s；run_update_all 又是串行
    for，于是「更新全部」期间整个 bot 不响应。
    """
    host = _guard_host_checks(url)
    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(_public_resolve_sync, host, timeout), timeout + 1.5
        )
    except (asyncio.TimeoutError, OSError):
        # 公共 DNS 与系统解析都拿不到：交给后续请求去报错，不在这里拦。
        return
    for ip in infos:
        if _addr_blocked(ip):
            raise ValueError(f"blocked internal target: {host} -> {ip}")


def _guard_url(url: str) -> None:
    """同步版（保留给非 async 调用点；async 路径请用 guard_url_async）。"""
    host = _guard_host_checks(url)
    try:
        infos = _public_resolve_sync(host)
    except OSError:
        return
    for ip in infos:
        if _addr_blocked(ip):
            raise ValueError(f"blocked internal target: {host} -> {ip}")


# 对外公开的名字：bot.py 的 /ai 测试等功能也走同一套内网闸门。
guard_url = _guard_url


def _too_large(note: str) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    return [], {"traffic_used": None, "traffic_total": None, "expire_at": None, "profile_name": None}, note

# ── 2026-12-24 订阅源站限流（HTTP 429 + Retry-After）─────────────────────
# 实测 session.monikacloud.net：同一订阅 token 30 分钟窗口内成功 4 次后，
# 源站返回 429 + retry-after（≈1790s，逐秒倒数，重复打不延长锁定）+ 正文
# 「订阅拉取已暂停，请在北京时间 2026-12-24 15:04:07 后重试。已导入的节点配置仍可使用。」
# 换 UA、换出口 IP 全是 429（同一解锁时刻）→ 这是按 token 的全局冷却。
# 旧逻辑把 429 当「可换 UA 重试」，一次失败连打 5 个 UA；自动刷新还会继续撞。
# 这里记下解锁时刻：到点前 fetch_subscription 直接返回 429，不发任何请求。
_RATE_LIMIT_UNTIL: dict[str, float] = {}

def rate_limit_remaining(url: str) -> int:
    """距该订阅解锁还剩多少秒（0 = 当前没被限流）。"""
    until = float(_RATE_LIMIT_UNTIL.get(str(url)) or 0)
    return max(0, int(until - time.time()))

def rate_limit_until(url: str) -> int:
    """解锁的 unix 时间戳（0 = 未知）。"""
    return int(_RATE_LIMIT_UNTIL.get(str(url)) or 0)

def _remember_rate_limit(url: str, meta: dict[str, Any]) -> None:
    until = int((meta or {}).get("_rate_limit_until") or 0)
    if until > 0:
        prev = float(_RATE_LIMIT_UNTIL.get(str(url)) or 0)
        if until > prev:
            _RATE_LIMIT_UNTIL[str(url)] = float(until)

def rate_limit_meta(url: str) -> dict[str, Any]:
    """冷却期内合成一份 meta，让上层（bot.py 健康判定 / 文案）照常拿到解锁时刻。"""
    until = rate_limit_until(url)
    left = max(0, int(until - time.time()))
    return {"_retry_after": left, "_rate_limit_until": until,
            "_error_evidence": "rate_limited", "_error_evidence_at": int(time.time())}

def fetch_proxy() -> str | None:
    """2026-12-24：SUB_FETCH_PROXY → 订阅抓取走 HTTP 代理（CONNECT）。
    背景：源站按出口 IP 封云服务器（Oracle AS31898 实测 403「当前网络不允许拉取订阅」），
    本机直连拿不到正文；设了代理后只影响订阅抓取，其它 HTTP 调用不受影响。"""
    return (os.environ.get("SUB_FETCH_PROXY") or "").strip() or None

async def _fetch_subscription_once(url: str, timeout: int, user_agent: str) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    headers = {
        "User-Agent": user_agent,
        "Accept": "*/*",
    }
    _proxy = fetch_proxy()
    try:
        await guard_url_async(url)
        async with aiohttp.ClientSession() as session:
            # 2026-10-28：手动跟重定向，每一跳都重新过 _guard_url。
            # 交给 aiohttp 自动跟随的话，公网域名 302 到 127.0.0.1 就绕过了内网拦截。
            target = url
            resp = None
            for _hop in range(6):
                resp = await session.get(
                    target, headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                    allow_redirects=False,
                    ssl=_insecure_ssl_for(target),
                    proxy=_proxy,
                )
                location = resp.headers.get("Location") if resp.status in (301, 302, 303, 307, 308) else None
                if not location:
                    break
                resp.release()
                target = str(aiohttp.client.URL(target).join(aiohttp.client.URL(location)))
                await guard_url_async(target)
            else:
                if resp is not None:
                    resp.release()
                return [], {"traffic_used": None, "traffic_total": None, "expire_at": None, "profile_name": None}, "too many redirects"
            async with resp:
                declared = resp.headers.get("Content-Length") or ""
                if declared.isdigit() and int(declared) > MAX_FETCH_BYTES:
                    return _too_large(f"response too large: {declared} bytes")
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > MAX_FETCH_BYTES:
                        return _too_large(f"response too large: >{MAX_FETCH_BYTES} bytes")
                body = buf.decode("utf-8", errors="ignore")
                meta = parse_subscription_headers(resp.headers)
                if resp.status >= 400:
                    # 2026-11-09：源站正文常写明真实拒绝理由，只回传结论标签。
                    # err 文本格式保持不变 —— bot.py 健康判定依赖 "HTTP 403" 正则。
                    ev = classify_error_body(resp.status, body[:1024])
                    if ev:
                        meta["_error_evidence"] = ev
                        meta["_error_evidence_at"] = int(time.time())
                    if resp.status == 429:
                        # 2026-12-24：Retry-After 是秒数（实测 1790 → 1749 逐秒倒数），
                        # 记下解锁时刻，供 fetch_subscription 冷却与 bot.py 文案使用。
                        _ra = str(resp.headers.get("Retry-After") or "").strip()
                        _secs = int(_ra) if _ra.isdigit() else 0
                        if _secs > 0:
                            meta["_retry_after"] = _secs
                            meta["_rate_limit_until"] = int(time.time()) + _secs
                        elif not ev and ("订阅拉取已暂停" in body or "请在北京时间" in body):
                            meta["_error_evidence"] = "rate_limited"
                            meta["_error_evidence_at"] = int(time.time())
                    return [], meta, f"HTTP {resp.status}"
                # 2026-10-30：不能只按 Content-Type 判网页。实测 cdn.heureka.club 用
                # text/html 发标准 Clash YAML、mxlsub.com 用 text/html 发 base64 节点列表，
                # 按响应头判定会把正常订阅整批误杀。改以正文开头为准。
                content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
                _head = body.lstrip(chr(0xFEFF)).lstrip()[:64].lower()
                _looks_html = (
                    _head.startswith("<!doctype html")
                    or _head.startswith("<html")
                    or _head.startswith("<head")
                    or _head.startswith("<body")
                )
                if _looks_html:
                    return [], meta, f"[parse] 返回的是网页，不是节点订阅（Content-Type: {content_type or 'unknown'}）"
                # JSON 订阅：元信息在正文里（名称/流量/到期），标准头通常没有
                if body.lstrip().startswith("{"):
                    jm = parse_json_meta(body)
                    if jm.get("title") and not meta.get("profile_name"):
                        meta["profile_name"] = jm["title"]
                    if jm.get("traffic_total") and meta.get("traffic_total") is None:
                        meta["traffic_total"] = jm["traffic_total"]
                        meta["traffic_used"] = jm.get("traffic_used")
                    if jm.get("expire") and meta.get("expire_at") is None:
                        meta["expire_at"] = jm["expire"]
                # 标准头没有流量信息时，从正文里找（很多机场只写正文）
                if meta.get("traffic_total") is None or meta.get("expire_at") is None:
                    meta = apply_flow_hints(meta, body)
                # 2026-10-30：整段 base64 的订阅（mxlsub.com 这类）要先解码再解析；
                # 顺手去掉 BOM —— Python 的 strip() 不认 U+FEFF，直接解码会失败。
                nodes = parse_nodes_from_text(body)
                if not nodes:
                    _decoded = decode_maybe_base64(body.lstrip(chr(0xFEFF)))
                    if _decoded != body:
                        nodes = parse_nodes_from_text(_decoded)
                if not nodes and resp.status >= 400:
                    return [], meta, f"HTTP {resp.status}"
                nodes = [node for node in nodes if node.get("type") and node.get("server") and str(node.get("port") or node.get("server_port") or "").isdigit() and 0 < int(node.get("port") or node.get("server_port")) <= 65535]
                nodes = dedup_nodes(nodes, MAX_NODES_PER_SUB)
                if not nodes:
                    # 2026-11-22 PATCH-EMPTY-BODY（与 substore-bot 同步）：
                    # 旧逻辑把「源站 200 但正文为空」与「正文有内容但解析不出」
                    # 统一报成 "[parse] 未解析到有效节点"，前者被误诊成解析故障，
                    # 上层健康检查/重试按「不可救」处理，导致该订阅永久导不进。
                    # 新逻辑：空正文单独标记为可重试的 empty_body，让上层换 UA 重拉。
                    if not str(body or "").strip():
                        return [], meta, "empty body（源站 200 但正文为空，多半 token 失效或限流）"
                    return [], meta, "[parse] 未解析到有效节点；新增链接不会保存，已有订阅保留旧数据"
                return nodes, meta, None
    except Exception as e:
        return [], {"traffic_used": None, "traffic_total": None, "expire_at": None, "profile_name": None}, _fetch_err_text(e, url)


def classify_error_body(status: int, body: str) -> str:
    """源站错误正文 → 证据标签；只回传结论，不回传原始正文。

    与 _is_dead_token_response / _is_cf_challenge 同源，额外识别 404 账号停用
    这类「正文比状态码更能说明问题」的场景。仅扫前 1024 字符。
    """
    t = (body or "")[:1024].lower()
    if not t:
        return ""
    if "订阅拉取已暂停" in t or "请在北京时间" in t:
        # 2026-12-24：中文限流正文（「订阅拉取已暂停，请在北京时间 … 后重试」）
        return "rate_limited"
    if "当前网络不允许拉取订阅" in t or "请关闭云服务器代理" in t:
        # 2026-12-24：按出口 IP 封云服务器（实测 Oracle AS31898 → 403，香港家宽 / dedirock 正常）
        return "dc_blocked"
    if "token is error" in t or "token is expired" in t or "invalid token" in t:
        return "token_error"
    if "account has been disabled" in t or "account is disabled" in t or "account has been suspended" in t:
        return "account_disabled"
    if ("just a moment" in t or "cf-mitigated" in t or "challenge-platform" in t
            or "cf_chl_" in t or "__cf_bm" in t or "attention required" in t):
        return "cf_challenge"
    if "error 1020" in t or "access denied" in t:
        return "waf_blocked"
    return ""


# 2026-10-30 UA 兜底：机场常按 UA 决定返回哪种格式。实测 ff888.ygpy.cc.cd 用 clash 系
# UA 会现场生成 700KB Clash 配置（TTFB 5~10s，经常 502 或直接卡死到超时），换 curl UA
# 0.3s 就给 16KB base64 节点表，subscription-userinfo 一样完整。
FALLBACK_SUB_UA = "curl/8.14.1"

# 2026-11-08 UA 轮询表。实测机场源站按 UA 分流行为：
#   - 一分机场 webget.yfjc.xyz : clash.meta -> 403 "Just a moment"(CF 挑战)
#                               ClashforWindows -> 200 (25994B)
#   - 吹雪云 xn--9kqs1lo79d.cc : clash.meta -> 403 CF 挑战
#                               ClashforWindows -> 200 (23737B)
#   - Kitty m1.tohno-0.top     : clash.meta -> 204 空 body
#                               curl/8.14.1  -> 403 （单一备用 UA 不够）
#   - 良心云 / 紅葉 / 赔钱机场 : 所有 UA 全 403 "token is error"（token 真死）
SUB_UA_ROTATION = (
    "clash.meta",
    "ClashforWindows/0.19.23",
    "clash-verge/v2.5.8",
    "Shadowrocket/3488 CFNetwork/3826.500.131 Darwin/24.5.0",
    FALLBACK_SUB_UA,
)

# 2026-11-28：有些机场面板用自签证书（实测 wb2api.haohannb.cc.cd 回的是
# CN=michaelsub.ipv64.de 的自签证书），浏览器点「继续访问」就过，脚本直接 TLS 失败，
# 整条订阅被标成不可用。默认仍然校验证书；只有把域名写进 SUB_INSECURE_HOSTS 才放行，
# 且每次放行打一条 warning —— 不静默降级，也不让一条证书把可用订阅判死。
SUB_INSECURE_HOSTS = frozenset(
    item.strip().lower().lstrip(".")
    for item in (os.getenv("SUB_INSECURE_HOSTS", "") or "").replace(";", ",").split(",")
    if item.strip()
)
_INSECURE_WARNED: set[str] = set()


def _url_host(url: str) -> str:
    try:
        return (urlparse(str(url or "")).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _insecure_ssl_for(url: str) -> bool | None:
    """命中 SUB_INSECURE_HOSTS 时返回 False（关闭证书校验），否则 None（交给 aiohttp 默认）。

    支持 `example.com`（自身与所有子域）和 `*.example.com`（只子域，写法等价处理）。
    """
    host = _url_host(url)
    if not host or not SUB_INSECURE_HOSTS:
        return None
    for item in SUB_INSECURE_HOSTS:
        bare = item[2:] if item.startswith("*.") else item
        if host == bare or host.endswith("." + bare):
            if host not in _INSECURE_WARNED:
                _INSECURE_WARNED.add(host)
                log.warning("SUB_INSECURE_HOSTS 放行证书校验：%s", host)
            return False
    return None


def _tls_help(url: str) -> str:
    host = _url_host(url) or "该域名"
    return f"；如确认该源可信，把 {host} 写进 .env 的 SUB_INSECURE_HOSTS"

_PLACEHOLDER_NAME_RE = re.compile(
    r"下载次数|重新领取|请续费|已到期|已过期|流量.{0,8}(用完|用尽)|用完|用尽|请购买|已失效"
    r"|设备数|超限|维护中|停机|公告|距离下次重置|剩余流量[：:]|^到期[：:]|^官网[：:]|^订阅[：:]|^通知[：:]",
    re.I,
)


def _is_placeholder_node(n: dict[str, Any]) -> bool:
    """节点是否为占位/公告类（不承载真实流量）。server 是回环地址也算。"""
    sv = str((n or {}).get("server") or "").lower()
    if sv in ("127.0.0.1", "0.0.0.0", "localhost", "::1"):
        return True
    return bool(_PLACEHOLDER_NAME_RE.search(str((n or {}).get("name") or "")))


# token 真死：源站正文明确写了 "token is error"。
# 换任何 UA 都是 403 -> 不必再轮询，直接判定终止失败。
def _is_dead_token_response(status: int, body: str) -> bool:
    if status not in (401, 403):
        return False
    t = (body or "").lower()
    return "token is error" in t or "token is expired" in t or "invalid token" in t


# Cloudflare 挑战页：换 UA 有机会绕过。
def _is_cf_challenge(status: int, body: str) -> bool:
    if status != 403:
        return False
    low = (body or "").lower()
    return ("just a moment" in low or "cf-mitigated" in low
            or "challenge-platform" in low or "__cf_bm" in low)

# 2026-11-05：主 UA 从 "clash-meta/1.18.0" 换成 "clash.meta"。
# 机场按 UA 里的版本号判客户端能力：qianlink 把 clash-meta/1.18.0 与
# mihomo/1.18 一律当成「不支持 AnyTLS」，只回一条提示节点（866B）；
# 换成不带版本号的 clash.meta 后正常返回 58 个节点（254KB），
# subscription-userinfo 一样完整。sub-store 等面板也用这个写法。
CLASH_SUB_UA = "clash.meta"

def _ua_for_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return FALLBACK_SUB_UA if host == "ff888.ygpy.cc.cd" else CLASH_SUB_UA


def _retriable_fetch_err(err: str | None) -> bool:
    if not err:
        return False
    e = str(err).lower()
    # 2026-11-08：403/429 必须算可重试。机场源站常按 UA 分流行为，
    # clash.meta 会被 Cloudflare 挑战（403 Just a moment）或限流（429），
    # 换真实客户端 UA 就能拿到 200。原实现漏了这两个码，导致备用 UA 永不触发。
    # 注意：token 真死（正文 "token is error"）由 _dead_token_from_evidence 读取证据判定，
    # 不走轮询，避免无谓的额外请求。这里保持 err 文本格式不变 ——
    # bot.py 的健康判定（subHealth）依赖 "HTTP 403" 这个正则。
    if "http 403" in e or "http 429" in e:
        return True
    # 2026-11-22 PATCH-EMPTY-BODY：新增 "empty body" / "http 204"。
    # 源站 200 但正文为空（token 失效、限流、CF 静默拦截）换 UA 往往能拿到内容，
    # 属可重试；不加入此表则 _fetch_with_ua_rotation 永不触发，订阅永久导不进。
    keys = ("timeout", "超时", "timed out", "reset", "cannot connect", "connection",
            "http 5", "502", "503", "504", "返回的是网页", "未解析到有效节点", "too many redirects",
            "empty body", "http 204")
    return any(k in e for k in keys)


def _dead_token_from_evidence(meta: dict[str, Any]) -> bool:
    """「token 真死」判定 —— 只读主抓取已经拿到的响应证据，不再发新请求。

    2026-11-27 P1#6：原实现 ``_probe_dead_token`` 会为了区分「token 真死」与
    「CF 挑战/UA 拦截」**另发一次请求**，而且这条路完全绕过了主抓取的三道防线：
    不查 ``_guard_url``（可被 302 到 127.0.0.1 的内网目标）、``allow_redirects=True``
    （自动跟到内网）、``resp.text()`` 无字节上限（正文可直接撑爆内存）。
    实测：主路径拦下内网地址后，旁路仍然把 GET 发了出去。

    现在改为纯函数：``_fetch_subscription_once`` 在 HTTP>=400 分支已经把正文前
    1024 字符交给 ``classify_error_body``，结论以 ``token_error`` 标签存进
    ``meta["_error_evidence"]``。有标签即判定真死，无标签就不猜。
    """
    try:
        return str((meta or {}).get("_error_evidence") or "") == "token_error"
    except Exception:
        return False


async def _fetch_with_ua_rotation(url: str, timeout: int,
                                  uas: tuple[str, ...] = SUB_UA_ROTATION
                                  ) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    """按 UA 顺序轮询，返回第一个能解析出节点的响应。

    - 2xx 且能解析出节点 -> 成功
    - token 真死（正文 token is error）-> 立即停止，不浪费后续请求
    - CF 挑战 / 429 / 5xx -> 换下一个 UA
    - 其它错误（400/404/解析失败）-> 停止
    """
    primary = _ua_for_url(url)
    ordered = [primary] + [u for u in uas if u != primary]
    last_meta: dict[str, Any] = {}
    last_err: str | None = None
    ph_candidate: tuple[list[dict[str, Any]], dict[str, Any], str | None] | None = None
    for ua in ordered:
        nodes, meta, err = await _fetch_subscription_once(url, timeout, ua)
        if meta:
            last_meta = meta
        if err:
            last_err = err
        # 2026-12-24：429 + Retry-After 是整条订阅的全局冷却（按 token 计，换 UA 一样 429），
        # 立刻记下解锁时间并停止轮询，别再白打剩下 4 个 UA。
        if meta and meta.get("_rate_limit_until"):
            _remember_rate_limit(url, meta)
            break
        if nodes:
            # 2026-11-08 占位守卫：解析出的节点全是「官网/剩余流量/127.0.0.1」类
            # 占位内容时不能当成功 —— 实测一分机场 CFW UA 只回 1 个官网占位节点，
            # 而 curl UA 回 33 个真节点；直接采纳会把真节点刷没。先记为候选，
            # 继续轮询找「至少含 1 个真实节点」的响应；全占位时最后兜底用候选。
            real = [n for n in nodes if not _is_placeholder_node(n)]
            if real:
                # 2026-12-07 只留真实节点，把「剩余流量：987.11 GB」这类伪装成节点的
                # 流量信息条剔除掉。它们名字随流量实时变化，会让每次刷新的差异比对
                # 都判成「改名」→ 每小时无脑推送一条通知（吹雪云实测）。
                # 流量/到期仍由 apply_flow_hints 从正文解析进 meta，信息不丢。
                return real, meta, err
            if ph_candidate is None:
                ph_candidate = (nodes, meta, err)
            continue
        # token 真死：不再轮询（证据来自本次响应的分类结果，零额外请求）
        if _dead_token_from_evidence(meta):
            break
        # 2026-12-24：云服务器 IP 被封（403）与 UA 无关，换 UA 只会多打 4 次
        if str((meta or {}).get("_error_evidence") or "") == "dc_blocked":
            break
        # 与 UA 无关的错误 -> 停
        if err and not _retriable_fetch_err(err):
            break
    if ph_candidate is not None:
        # 所有 UA 都只给全占位内容时，退回占位候选（保持旧语义：健康系统能识别全占位）
        return ph_candidate
    return [], last_meta, last_err


async def fetch_subscription(url: str, timeout: int = 25) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    # 2026-12-24：冷却期内直接返回 429，一个请求都不发（连 5 个 UA 都省了）。
    if rate_limit_remaining(url) > 0:
        return [], rate_limit_meta(url), "HTTP 429"
    # 2026-11-08：备用路径从「单一 FALLBACK_SUB_UA」升级为「UA 轮询」。
    # 实测 curl/8.14.1 对部分源站反而是 403，真实客户端 UA 才稳。
    nodes, meta, err = await _fetch_with_ua_rotation(url, timeout)
    if meta and meta.get("_rate_limit_until"):
        _remember_rate_limit(url, meta)
    return nodes, meta, err


def apply_path_maps(nodes: list[dict[str, Any]], maps: dict[str, str]) -> list[dict[str, Any]]:
    """Apply path rules by case-insensitive substring matching.

    The longest keyword wins, so a specific rule such as ``hk-premium`` is
    evaluated before a broader rule such as ``hk``.  Besides the displayed node
    name, the server and share URL are searched because many subscriptions put
    the provider/path only in one of those fields.
    """
    rules = sorted(
        [
            (str(keyword).strip().casefold(), str(remark).strip())
            for keyword, remark in maps.items()
            if str(keyword).strip() and str(remark).strip()
        ],
        key=lambda pair: len(pair[0]),
        reverse=True,
    )
    out: list[dict[str, Any]] = []
    for node in nodes:
        item = dict(node)
        name = str(item.get("name") or "")
        haystack = " ".join(
            str(item.get(field) or "")
            for field in ("name", "server", "share")
        ).casefold()
        for keyword, remark in rules:
            if keyword in haystack:
                item["name"] = f"{name} → {remark}"
                break
        out.append(item)
    return out


def _qs(params: dict[str, Any]) -> str:
    """Build a query string, skipping empty values."""
    parts = []
    for k, v in params.items():
        if v in (None, "", 0, False):
            continue
        if v is True:
            v = "1"
        parts.append(f"{k}={quote(str(v), safe='')}")
    return ("?" + "&".join(parts)) if parts else ""


def _ws_params(node: dict[str, Any]) -> dict[str, Any]:
    """Transport parameters shared by vless/vmess/trojan.

    2026-10-25：补上 h2 / http 传输。之前只处理 ws 和 grpc，
    `network: h2` 的节点导出后 host/path 全空 → 客户端连不上
    （Sub-Store 2026-10-24 修了同一个 bug：keep all h2 hosts in the URI）。
    """
    net = str(node.get("network") or "tcp").lower()
    out: dict[str, Any] = {"type": net}
    ws = node.get("ws-opts") or node.get("ws_opts") or {}
    if net == "ws" and isinstance(ws, dict):
        if ws.get("path"):
            out["path"] = ws["path"]
        headers = ws.get("headers") or {}
        if isinstance(headers, dict):
            host = headers.get("Host") or headers.get("host")
            if host:
                out["host"] = host
        # early-data 也要带，否则部分 CDN 节点降速/失败
        if ws.get("max-early-data") is not None:
            out["ed"] = ws["max-early-data"]
        if ws.get("early-data-header-name"):
            out["eh"] = ws["early-data-header-name"]
    grpc = node.get("grpc-opts") or node.get("grpc_opts") or {}
    if net == "grpc" and isinstance(grpc, dict):
        if grpc.get("grpc-service-name"):
            out["serviceName"] = grpc["grpc-service-name"]
    # 2026-11-22：xhttp 传输导出（此前 xhttp 节点回导 URI 只剩 type=xhttp，
    # path/host/mode 全丢）。xhttp-opts 结构与 mihomo / Sub-Store 一致。
    if net == "xhttp":
        xh = node.get("xhttp-opts") or node.get("xhttp_opts") or {}
        if isinstance(xh, dict) and xh:
            p = xh.get("path")
            if p:
                out["path"] = p
            host = xh.get("host")
            if isinstance(host, list):
                host = ",".join(str(x) for x in host if x)
            if not host:
                headers = xh.get("headers") or {}
                if isinstance(headers, dict):
                    host = headers.get("Host") or headers.get("host")
            if host:
                out["host"] = host
            mode = str(xh.get("mode") or "").lower()
            if mode and mode != "auto":
                out["mode"] = mode
    # 2026-11-22：显式 httpupgrade 传输（Clash 源 network: httpupgrade，
    # 节点侧 ws-opts + v2ray-http-upgrade 或独立 httpupgrade-opts）。
    if net == "httpupgrade":
        hu = node.get("httpupgrade-opts") or node.get("httpupgrade_opts")
        src = hu if isinstance(hu, dict) and hu else ws
        if isinstance(src, dict) and src:
            p = src.get("path")
            if p:
                out["path"] = p
            headers = src.get("headers") or {}
            if isinstance(headers, dict):
                host = headers.get("Host") or headers.get("host")
            if host:
                out["host"] = host
            out["type"] = "httpupgrade"
    # h2 / http：Clash 用 h2-opts，sing-box 用 http-opts
    if net in ("h2", "http"):
        h2 = (node.get("h2-opts") or node.get("h2_opts")
              or node.get("http-opts") or node.get("http_opts") or {})
        if isinstance(h2, dict):
            p = h2.get("path")
            if isinstance(p, list):
                p = p[0] if p else None
            if p:
                out["path"] = p
            host = h2.get("host")
            # 多 host 用逗号拼接（v2rayN / v2rayNG 都认这个形式），
            # 只留第一个会丢 CDN 备用域名
            if isinstance(host, list):
                host = ",".join(str(x) for x in host if x)
            if host:
                out["host"] = host
    return out


def node_to_share(node: dict[str, Any]) -> str:
    """Rebuild a shareable URI from a parsed node dict.

    Clash/YAML subscriptions carry no ``share`` field, so without this every
    node imported from such a source would be silently dropped by the
    Base64 / "export nodes" buttons.
    """
    typ = str(node.get("type") or "").lower()
    name = str(node.get("name") or "")
    tag = "#" + quote(name, safe="") if name else ""
    server = node.get("server") or ""
    port = node.get("port") or ""

    if typ == "vless":
        reality = node.get("reality-opts") or {}
        sec = "none"
        if isinstance(reality, dict) and reality.get("public-key"):
            sec = "reality"
        elif node.get("tls"):
            sec = "tls"
        params = {
            "encryption": node.get("encryption") or "none",
            "security": sec,
            "flow": node.get("flow"),
            "sni": node.get("servername") or node.get("sni"),
            "fp": node.get("client-fingerprint"),
            "pbk": reality.get("public-key") if isinstance(reality, dict) else None,
            "sid": reality.get("short-id") if isinstance(reality, dict) else None,
            "alpn": ",".join(node["alpn"]) if isinstance(node.get("alpn"), list) else node.get("alpn"),
            # 2026-11-22：ech-opts 回写 URI（对齐 Sub-Store vless parser ech=）。
            "ech": (node.get("ech-opts") or {}).get("config"),
        }
        params.update(_ws_params(node))
        return f"vless://{node.get('uuid') or ''}@{server}:{port}{_qs(params)}{tag}"

    if typ == "vmess":
        ws = _ws_params(node)
        payload = {
            "v": "2",
            "ps": name,
            "add": server,
            "port": port,
            "id": node.get("uuid") or "",
            "aid": node.get("alterId") or 0,
            "scy": node.get("cipher") or "auto",
            "net": ws.get("type") or "tcp",
            "type": "none",
            "host": ws.get("host") or "",
            "path": ws.get("path") or "",
            "tls": "tls" if node.get("tls") else "",
            "sni": node.get("servername") or node.get("sni") or "",
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return "vmess://" + base64.b64encode(raw).decode("ascii")

    if typ == "trojan":
        params = {
            "security": "tls" if node.get("tls", True) else "none",
            "sni": node.get("sni") or node.get("servername"),
            "allowInsecure": 1 if node.get("skip-cert-verify") else None,
            "alpn": ",".join(node["alpn"]) if isinstance(node.get("alpn"), list) else node.get("alpn"),
            "ech": (node.get("ech-opts") or {}).get("config"),
        }
        params.update(_ws_params(node))
        return f"trojan://{quote(str(node.get('password') or ''), safe='')}@{server}:{port}{_qs(params)}{tag}"

    if typ == "ss":
        method = node.get("cipher") or "aes-256-gcm"
        pwd = node.get("password") or ""
        userinfo = base64.b64encode(f"{method}:{pwd}".encode("utf-8")).decode("ascii")
        # 2026-10-28：带 obfs / v2ray-plugin 的 ss 节点，回写时必须带 plugin，
        # 否则导出的链接丢掉插件参数，客户端连不上（原样是节点存在但流量不通）。
        plugin_line = ""
        plugin = node.get("plugin")
        if plugin:
            opts = node.get("plugin-opts") or {}
            parts = [str(plugin)]
            if isinstance(opts, dict):
                mode = opts.get("mode")
                if mode:
                    parts.append(f"mode={mode}")
                if opts.get("host"):
                    parts.append(f"host={opts['host']}")
                if opts.get("path"):
                    parts.append(f"path={opts['path']}")
                if opts.get("tls"):
                    parts.append("tls")
            plugin_line = "?plugin=" + quote(";".join(parts), safe="")
        return f"ss://{userinfo}@{server}:{port}{plugin_line}{tag}"

    if typ == "ssr":
        # 2026-10-25：SSR 回写。以前 SSR 节点只能靠原 share 字段，
        # 从 Clash 导入的 SSR 节点导出 Base64 时会被默默丢掉。
        def _b(v: str) -> str:
            return base64.urlsafe_b64encode(str(v).encode("utf-8")).decode("ascii").rstrip("=")

        pw_b64 = _b(node.get("password") or "")
        main = ":".join([
            str(server), str(port),
            str(node.get("protocol") or "origin"),
            str(node.get("cipher") or "aes-256-cfb"),
            str(node.get("obfs") or "plain"),
            pw_b64,
        ])
        params = []
        if node.get("obfs-param"):
            params.append("obfsparam=" + _b(node["obfs-param"]))
        if node.get("protocol-param"):
            params.append("protoparam=" + _b(node["protocol-param"]))
        if name:
            params.append("remarks=" + _b(name))
        if node.get("group"):
            params.append("group=" + _b(node["group"]))
        payload = main + "/?" + "&".join(params) if params else main + "/"
        return "ssr://" + base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")

    if typ in ("hysteria2", "hy2"):
        params = {
            "sni": node.get("sni") or node.get("servername"),
            "insecure": 1 if node.get("skip-cert-verify") else None,
            "obfs": node.get("obfs"),
            "obfs-password": node.get("obfs-password") or node.get("obfs_password"),
            "alpn": ",".join(node["alpn"]) if isinstance(node.get("alpn"), list) else node.get("alpn"),
        }
        auth = node.get("password") or node.get("auth") or ""
        return f"hysteria2://{quote(str(auth), safe='')}@{server}:{port}{_qs(params)}{tag}"

    if typ == "tuic":
        params = {
            "sni": node.get("sni") or node.get("servername"),
            "alpn": ",".join(node["alpn"]) if isinstance(node.get("alpn"), list) else node.get("alpn"),
            "congestion_control": node.get("congestion-controller"),
            "udp_relay_mode": node.get("udp-relay-mode"),
            "allow_insecure": 1 if node.get("skip-cert-verify") else None,
        }
        return (
            f"tuic://{node.get('uuid') or ''}:{quote(str(node.get('password') or ''), safe='')}"
            f"@{server}:{port}{_qs(params)}{tag}"
        )

    if typ == "anytls":
        _reality = node.get("reality-opts") if isinstance(node.get("reality-opts"), dict) else {}
        params = {
            "sni": node.get("sni") or node.get("servername"),
            "insecure": 1 if node.get("skip-cert-verify") else None,
            "fp": node.get("client-fingerprint"),
            "pbk": _reality.get("public-key"),
            "sid": _reality.get("short-id"),
        }
        return f"anytls://{quote(str(node.get('password') or ''), safe='')}@{server}:{port}{_qs(params)}{tag}"

    if typ == "socks5":
        return f"socks5://{server}:{port}{tag}"

    return ""


def to_share_links(nodes: list[dict[str, Any]]) -> list[str]:
    """Prefer the original URI; rebuild it when the source had none."""
    links: list[str] = []
    for n in nodes:
        share = n.get("share")
        if share:
            links.append(str(share))
            continue
        rebuilt = node_to_share(n)
        if rebuilt:
            links.append(rebuilt)
    return links


def to_base64_sub(nodes: list[dict[str, Any]]) -> str:
    links = to_share_links(nodes)
    raw = "\n".join(links).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


# 固定出口候选（2026-10-11）：自建链路实测存活优先（贵州移动串行实测），
# 名称启发式兜底。必须与当前 names 求交集——引用不存在的节点会被内核拒载整份配置。
_PINNED_NAME_HINTS = [
    "HongKong-VMess",
    "cf.haohan6.ccwu.cc-vless-TLS",
    "cf.haohan6.ccwu.cc-trojan-TLS",
    "US-HostPapa",
]
_PINNED_PRIMARY_RE = re.compile(r"自建|argo|argox|专线|iepl|iplc", re.I)
_PINNED_SECONDARY_RE = re.compile(r"家宽|住宅|resident", re.I)


def _pinned_exits(names: list[str], cap: int = 5) -> list[str]:
    out: list[str] = []
    seen = set(names)
    for cand in _PINNED_NAME_HINTS:
        if cand in seen and cand not in out and len(out) < cap:
            out.append(cand)
    for n in names:
        if len(out) >= cap:
            break
        if _PINNED_PRIMARY_RE.search(n) and n not in out:
            out.append(n)
    if len(out) < cap:
        for n in names:
            if len(out) >= cap:
                break
            if _PINNED_SECONDARY_RE.search(n) and n not in out:
                out.append(n)
    if not out and names:
        out.append(names[0])
    return out


# ── 2026-10-30 SS2022 密钥校验 ──────────────────────────────
# Shadowsocks 2022 的 password 必须是**密钥的 base64**（aes-128-gcm=16 字节，
# aes-256-gcm / chacha20-poly1305=32 字节），不支持普通明文密码。
# 机场偶尔下发明文密码或长度不对的串，mihomo 会直接拒载**整份配置**：
#   proxy 9: ss 1.2.3.4:10000 cipher: 2022-blake3-aes-128-gcm
#   initialize error: decode key: illegal base64 data at input byte
# 结果就是「一个坏节点 → 整批探测/测速全废」。这里只对喂给内核的配置做过滤，
# 客户端导出的正文保持原样（用户自己决定用不用）。
SS2022_KEY_LEN = {
    "2022-blake3-aes-128-gcm": 16,
    "2022-blake3-aes-256-gcm": 32,
    "2022-blake3-chacha20-poly1305": 32,
}


def _b64_len_ok(value: str, want: int) -> bool:
    t = str(value or "").strip().replace("-", "+").replace("_", "/")
    if not t:
        return False
    pad = "=" * (-len(t) % 4)
    try:
        raw = base64.b64decode(t + pad)
    except Exception:
        return False
    return len(raw) == want


def ss2022_key_error(node: dict[str, Any]) -> str:
    """SS2022 密钥是否合法；返回空串表示没问题。"""
    if str((node or {}).get("type") or "").lower() != "ss":
        return ""
    cipher = str((node or {}).get("cipher") or "").lower()
    want = SS2022_KEY_LEN.get(cipher)
    if not want:
        return ""
    pw = str((node or {}).get("password") or "")
    parts = [x for x in pw.split(":") if x]
    if not parts or not all(_b64_len_ok(x, want) for x in parts):
        return f"SS2022 密钥不是合法 base64（需要 {want} 字节）"
    return ""

def kernel_safe_proxies(proxies: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """剔除内核会拒载的代理，返回 (可用代理, [(节点名, 原因)])。"""
    keep: list[dict[str, Any]] = []
    dropped: list[tuple[str, str]] = []
    for p in proxies or []:
        if not isinstance(p, dict):
            continue
        if str(p.get("type") or "").lower() == "ss":
            cipher = str(p.get("cipher") or "").lower()
            want = SS2022_KEY_LEN.get(cipher)
            if want:
                pw = str(p.get("password") or "")
                # 多用户写法 password: <user_key>:<server_key>
                parts = [x for x in pw.split(":") if x]
                if not parts or not all(_b64_len_ok(x, want) for x in parts):
                    dropped.append((str(p.get("name") or "?"), f"SS2022 密钥不是合法 base64（需要 {want} 字节）"))
                    continue
        keep.append(p)
    return keep, dropped



# ============================================================================
# 2026-11-26 分流体系（与 Node bot 8790 的 ROUTE_GROUPS / ROUTE_ORDER 完全对齐）
# 爸爸指令：两个 bot 必须同步改，任何分流/规则改动两边一起上。
# 规则集本体不在这里抓，统一走 sub4.haohannb.cc.cd/rules/clash/*（node 侧已实现代理+缓存）
# ============================================================================
ROUTE_RULES_BASE = "https://sub4.haohannb.cc.cd"

# 地区组：顺序即界面顺序
RG_REGIONS = [
    ("🇸🇬 狮城节点", ["新加坡", "狮城", "SG", "Singapore", "🇸🇬"]),
    ("🇺🇸 美国节点", ["美国", "US", "United States", "🇺🇸", "美"]),
    ("🇭🇰 香港节点", ["香港", "HK", "Hong Kong", "🇭🇰"]),
    ("🇹🇼 台湾节点", ["台湾", "台灣", "TW", "Taiwan", "🇹🇼"]),
    ("🇦🇺 澳洲节点", ["澳洲", "澳大利亚", "AU", "Australia", "🇦🇺"]),
    ("🇯🇵 日本节点", ["日本", "JP", "Japan", "🇯🇵"]),
    ("🇬🇧 英国节点", ["英国", "UK", "GB", "Britain", "🇬🇧"]),
    ("🇳🇱 荷兰节点", ["荷兰", "NL", "Netherlands", "🇳🇱"]),
    ("🇰🇷 韩国节点", ["韩国", "韓國", "KR", "Korea", "🇰🇷"]),
    ("🇩🇪 德国节点", ["德国", "DE", "Germany", "🇩🇪"]),
    ("🇫🇷 法国节点", ["法国", "FR", "France", "🇫🇷"]),
    ("🇷🇺 俄罗斯节点", ["俄罗斯", "RU", "Russia", "🇷🇺"]),
]

# 用途组 → 上游规则集文件
ROUTE_GROUPS = {
    "private": {"name": "🎯 私有地址", "clash": "route-private.yaml"},
    "cn-ai": {"name": "🇨🇳 国产AI", "clash": "route-cn-ai.yaml"},
    "ai": {"name": "🤖 AI 服务", "clash": "route-ai.yaml"},
    "cn": {"name": "🇨🇳 国内直连", "clash": "route-cn.yaml"},
    "media": {"name": "🌍 国外媒体", "clash": "route-media.yaml"},
    "telegram": {"name": "📲 Telegram", "clash": "route-telegram.yaml"},
}
ROUTE_ORDER = ["private", "cn-ai", "ai", "cn", "media", "telegram"]


def _region_group_nodes(names, kws):
    """按关键字匹配地区节点；关键字大小写不敏感"""
    out = []
    for n in names:
        low = n.lower()
        for k in kws:
            if k.lower() in low:
                out.append(n)
                break
    return out


def _build_route_sections(names, main_select="🚀 节点选择"):
    """生成分流版 proxy-groups / rule-providers / rules

    - 用途组（AI/媒体/TG）内可切换「主选择组 + 各自动组 + 各地区组」
    - 地区组只在该地区有节点时才生成，避免空组被内核拒载
    """
    groups = []
    # 1) 用途组
    groups.append({
        "name": "🚀 节点选择",
        "type": "select",
        "proxies": names,   # 已在 to_clash 里构造好（含全部节点 + 自动选择 + DIRECT）
    })
    groups.append({
        "name": "♻️ 自动选择",
        "type": "url-test",
        "proxies": names or ["DIRECT"],
        "url": "http://www.gstatic.com/generate_204",
        "interval": 300,
        "tolerance": 50,
    })
    groups.append({
        "name": "⚡ 延迟最低",
        "type": "url-test",
        "proxies": names or ["DIRECT"],
        "url": "http://www.gstatic.com/generate_204",
        "interval": 300,
        "tolerance": 50,
    })

    region_built = []
    for gname, kws in RG_REGIONS:
        hit = _region_group_nodes(names, kws)
        if not hit:
            continue
        groups.append({
            "name": gname,
            "type": "url-test",
            "proxies": hit,
            "url": "http://www.gstatic.com/generate_204",
            "interval": 300,
            "tolerance": 50,
        })
        region_built.append(gname)

    # 用途组候选：主选择 + 自动组 + 地区组
    usage_candidates = ["🚀 节点选择", "♻️ 自动选择", "⚡ 延迟最低"] + region_built

    for key in ROUTE_ORDER:
        if key in ("private", "cn", "cn-ai"):
            continue          # 这三个是直连类，不需要代理组
        g = ROUTE_GROUPS[key]
        groups.append({
            "name": g["name"],
            "type": "select",
            "proxies": usage_candidates + ["DIRECT"],
        })

    groups.append({
        "name": "🐟 漏网之鱼",
        "type": "select",
        "proxies": ["🚀 节点选择", "♻️ 自动选择", "⚡ 延迟最低"] + region_built + ["DIRECT"],
    })

    # 2) rule-providers
    providers = {}
    for key in ROUTE_ORDER:
        g = ROUTE_GROUPS[key]
        providers["route-" + key] = {
            "type": "http",
            "behavior": "classical",
            "url": "%s/rules/clash/%s" % (ROUTE_RULES_BASE, g["clash"]),
            "path": "./ruleset/route-%s.yaml" % key,
            "interval": 86400,
        }

    # 3) rules：分流规则在前，兜底在后
    rules = [
        "GEOIP,LAN,DIRECT,no-resolve",
        "RULE-SET,route-private,DIRECT",
        "RULE-SET,route-cn-ai,DIRECT",
        "RULE-SET,route-ai,%s" % ROUTE_GROUPS["ai"]["name"],
        "RULE-SET,route-cn,DIRECT",
        "RULE-SET,route-media,%s" % ROUTE_GROUPS["media"]["name"],
        "RULE-SET,route-telegram,%s" % ROUTE_GROUPS["telegram"]["name"],
        "GEOIP,CN,DIRECT",
        "MATCH,🐟 漏网之鱼",
    ]
    return groups, providers, rules


def to_clash(nodes: list[dict[str, Any]]) -> str:
    # 保底：名称重复时 Clash 系客户端会拒绝加载整个配置（duplicate name），
    # 这里再做一次唯一化，防止其它调用路径漏掉去重。
    nodes = dedup_names(nodes)
    # 保底：server/port 缺失的畸形节点会让 mihomo 拒绝加载整份配置
    nodes = sanitize_nodes(nodes)
    proxies = []
    names = []
    for n in nodes:
        item = {k: v for k, v in n.items() if k not in ("share", "raw") and v not in ("", None)}
        if "name" not in item:
            continue
        # minimal required
        if item.get("type") in (None, "unknown") and not item.get("server"):
            continue
        proxies.append(item)
        names.append(item["name"])
    # 固定出口（2026-10-11）：select 组默认选中第一项 → 偏好节点排最前即固定出口，
    # 不按最低延迟自动切换；♻️ 自动选择 保留为可选项。候选与当前 names 求交集，
    # 引用不存在的节点会被内核拒载整份配置。
    pinned = _pinned_exits(names)
    pinned_set = set(pinned)
    main_proxies = (
        pinned + ["♻️ 自动选择", "DIRECT"] + [n for n in names if n not in pinned_set]
    ) if names else ["DIRECT"]
    # 2026-11-26：改用完整分流体系（与 Node bot 对齐）
    groups, rule_providers, route_rules = _build_route_sections(names)
    groups[0]["proxies"] = main_proxies
    data = {
        "mixed-port": 7890,
        "allow-lan": False,
        "mode": "rule",
        "log-level": "info",
        "dns": {
            "enable": True,
            "ipv6": False,
            "enhanced-mode": "fake-ip",
            "nameserver": ["https://1.1.1.1/dns-query", "https://8.8.8.8/dns-query"],
        },
        "proxies": proxies,
        "proxy-groups": groups,
        "rule-providers": rule_providers,
        "rules": route_rules,
    }
    # 2026-10-25：Reality short-id 强制字符串标量（见文件头 yaml_dump_hardened 注释）
    return yaml_dump_hardened(data)


def _csv_safe(value: Any) -> str:
    """Surge / Loon / Surfboard / QX 都是**逗号分隔**的 key=value 行。

    2026-10-25：密码里带逗号时（`a,b,c`）不引号会被拆成多个字段：
    `password=a,b,c, sni=x` → password 只取到 `a`，`b`/`c` 成了非法键。
    实测 Sub-Store 2026-09-04 也修了同一个问题（preserve commas in QX passwords）。
    含逗号 / 双引号 / 换行的值统一用双引号包裹，内部引号转义。
    """
    s = "" if value is None else str(value)
    if any(ch in s for ch in (',', '"', '\n', '\r')):
        return '"' + s.replace('"', '\\"') + '"'
    return s


def to_surge(nodes: list[dict[str, Any]], self_url: str = "") -> str:
    """Surge 族配置（Surge / Loon / Surfboard 共用同一分段结构）。

    self_url 非空时在开头加 ``#!MANAGED-CONFIG``：Surfboard 靠它把配置识别为
    「托管配置」并支持长按更新；缺了它只能当静态文件导入，无法自动刷新。
    """
    lines = ["[Proxy]"]
    names = []
    for n in nodes:
        name = str(n.get("name") or "node")
        names.append(name)
        typ = str(n.get("type") or "")
        server = n.get("server") or ""
        port = n.get("port") or ""
        if typ == "ss":
            lines.append(
                f"{name} = ss, {server}, {port}, encrypt-method={n.get('cipher') or 'aes-256-gcm'}, password={_csv_safe(n.get('password') or '')}"
            )
        elif typ == "trojan":
            # 2026-11-22：trojan 行补传输参数（此前固定裸 trojan 行，ws/grpc/xhttp
            # 节点全降级裸 TCP）+ ech-config（2.44.20 新字段，仅非 reality）。
            tline = (f"{name} = trojan, {server}, {port}, "
                     f"password={_csv_safe(n.get('password') or '')}, sni={n.get('sni') or server}")
            if n.get("skip-cert-verify"):
                tline += ", skip-cert-verify=true"
            tnet = str(n.get("network") or "").lower()
            topts = n.get("ws-opts") or n.get("ws_opts") or {}
            if tnet == "ws" and isinstance(topts, dict):
                thost = ((topts.get("headers") or {}).get("Host")
                         or (topts.get("headers") or {}).get("host")
                         or n.get("sni") or server)
                tline += f", ws=true, ws-path={topts.get('path') or '/'}"
                if thost:
                    tline += f", ws-headers=Host:{thost}"
            elif tnet == "grpc":
                topts = n.get("grpc-opts") or n.get("grpc_opts") or {}
                tline += f", grpc=true, grpc-service-name={topts.get('grpc-service-name') or ''}"
            elif tnet == "httpupgrade" and isinstance(topts, dict):
                thost = ((topts.get("headers") or {}).get("Host")
                         or (topts.get("headers") or {}).get("host")
                         or n.get("sni") or server)
                tline += f", ws=true, ws-path={topts.get('path') or '/'}"
                if thost:
                    tline += f", ws-headers=Host:{thost}"
            techo = n.get("ech-opts") or n.get("ech_opts") or {}
            if isinstance(techo, dict) and techo.get("config"):
                tline += f", ech-config={techo['config']}"
            lines.append(tline)
        elif typ in ("vmess", "vless"):
            # 2026-10-18：原先只写 username+tls，sni / ws / grpc / reality 全丢，
            # Surge·Loon·Surfboard 里这些节点一律连不上。
            line = (f"{name} = {typ}, {server}, {port}, username={n.get('uuid') or ''}, "
                    f"tls={'true' if n.get('tls') else 'false'}")
            sni = n.get("sni") or n.get("servername")
            if sni:
                line += f", sni={sni}"
            if n.get("skip-cert-verify"):
                line += ", skip-cert-verify=true"
            net = str(n.get("network") or "").lower()
            if net == "ws":
                opts = n.get("ws-opts") or n.get("ws_opts") or {}
                host = ((opts.get("headers") or {}).get("Host")
                        or (opts.get("headers") or {}).get("host") or sni or "")
                line += f", ws=true, ws-path={opts.get('path') or '/'}"
                if host:
                    line += f", ws-headers=Host:{host}"
            elif net == "grpc":
                opts = n.get("grpc-opts") or n.get("grpc_opts") or {}
                line += f", grpc=true, grpc-service-name={opts.get('grpc-service-name') or ''}"
            elif net == "xhttp":
                # 2026-11-22：Surge 2.44.11 XHTTP 支持（对齐 Sub-Store surge.js
                # appendXhttpParams：xhttp=true + path/host/mode）。Surge 官方只在
                # vless 上支持 xhttp；vmess 的 xhttp 节点此分支不会输出（下方
                # 降级为裸 TCP 行，与 Sub-Store vmess/trojan 不输出 xhttp 一致）。
                # Loon 与 Surge 共用本函数，Loon 对 xhttp=true 不识别但 TLS 行
                # 仍可用（精确 Loon transport=xhttp 语法需 bot.py 分流 kind，暂缓）。
                if typ == "vless":
                    xh = n.get("xhttp-opts") or n.get("xhttp_opts") or {}
                    if isinstance(xh, dict) and xh:
                        line += ", xhttp=true"
                        if xh.get("path"):
                            line += f", path={xh['path']}"
                        xhost = xh.get("host")
                        if isinstance(xhost, list):
                            xhost = ",".join(str(x) for x in xhost if x)
                        xhost = xhost or ((xh.get("headers") or {}).get("Host")
                                          if isinstance(xh.get("headers"), dict) else None) or sni or ""
                        if xhost:
                            line += f", host={xhost}"
                        xmode = str(xh.get("mode") or "").lower()
                        if xmode and xmode != "auto":
                            line += f", mode={xmode}"
            if typ == "vless":
                reality = n.get("reality-opts") or n.get("reality_opts") or {}
                if isinstance(reality, dict) and reality.get("public-key"):
                    line += f", reality-public-key={reality['public-key']}"
                    if reality.get("short-id"):
                        line += f", reality-short-id={reality['short-id']}"
            # 2026-11-22：Surge ech-config（2.44.20）。节点侧 ech-opts={enable,config}
            # 仅 tls 系协议输出；reality 与 ECH 互斥（Sub-Store 上游同款约束）。
            reality = n.get("reality-opts") or n.get("reality_opts") or {}
            if typ in ("vmess", "vless") and not (isinstance(reality, dict) and reality.get("public-key")):
                echo = n.get("ech-opts") or n.get("ech_opts") or {}
                if isinstance(echo, dict) and echo.get("config") and n.get("tls"):
                    line += f", ech-config={echo['config']}"
            lines.append(line)
        elif typ in ("hysteria2", "hy2"):
            # 2026-11-22：hysteria2 行补 ech-config（2.44.20，非 reality 恒真）。
            hline = (f"{name} = hysteria2, {server}, {port}, password={_csv_safe(n.get('password') or '')}, "
                     f"sni={n.get('sni') or server}, skip-cert-verify={'true' if n.get('skip-cert-verify') else 'false'}")
            hecho = n.get("ech-opts") or n.get("ech_opts") or {}
            if isinstance(hecho, dict) and hecho.get("config"):
                hline += f", ech-config={hecho['config']}"
            lines.append(hline)
        elif typ == "tuic":
            # 2026-11-22：tuic 行补 ech-config。
            tuline = (f"{name} = tuic, {server}, {port}, token={_csv_safe(n.get('password') or '')}, "
                      f"sni={n.get('sni') or server}")
            tuic_echo = n.get("ech-opts") or n.get("ech_opts") or {}
            if isinstance(tuic_echo, dict) and tuic_echo.get("config"):
                tuline += f", ech-config={tuic_echo['config']}"
            lines.append(tuline)
        elif typ == "anytls":
            lines.append(
                f"{name} = anytls, {server}, {port}, password={_csv_safe(n.get('password') or '')}, "
                f"sni={n.get('sni') or server}"
            )
        else:
            share = n.get("share")
            if share:
                lines.append(f"# {name}: {share}")
    lines += ["", "[Proxy Group]", f"Proxy = select, {', '.join(names) if names else 'DIRECT'}", "", "[Rule]", "FINAL,Proxy"]
    body = "\n".join(lines) + "\n"
    # Surfboard：托管配置头必须排在 [Proxy] 之前，客户端据此识别为可更新配置
    if self_url:
        body = f"#!MANAGED-CONFIG {self_url} interval=86400\n\n{body}"
    return body


def to_qx(nodes: list[dict[str, Any]]) -> str:
    # Quantumult X 不是「一行一个节点」的裸列表：缺少 [server_local] /
    # [policy] / [filter_local] 段头时，导入会显示配置错误或 0 节点。
    lines = ["[general]", "server_check_url=http://www.gstatic.com/generate_204", ""]
    server_lines: list[str] = []
    for n in nodes:
        # Native grammar from crossutility/Quantumult-X sample.conf.
        # A share URI is NOT a QX server_local entry; VLESS is NOT VMess.
        name = str(n.get("name") or "node")
        typ = str(n.get("type") or "").lower()
        net = str(n.get("network") or "tcp").lower()
        if typ not in ("ss", "vmess", "vless", "trojan", "anytls") or net not in ("tcp", "ws"):
            continue
        server = str(n.get("server") or "")
        port = n.get("port") or ""
        if not server or not port:
            continue
        address = f"[{server}]:{port}" if ":" in server else f"{server}:{port}"
        parts = [f"{'shadowsocks' if typ == 'ss' else typ}={address}"]
        if typ == "ss":
            parts.append(f"method={n.get('cipher') or 'aes-256-gcm'}")
        elif typ == "vless":
            parts.append("method=none")
        elif typ == "vmess":
            cipher = n.get("cipher") or "none"
            if cipher in ("auto", "chacha20-ietf-poly1305"):
                cipher = "chacha20-poly1305"
            parts.append(f"method={cipher}")
        secret = n.get("uuid") if typ in ("vmess", "vless") else n.get("password")
        parts.append(f"password={_csv_safe(secret or '')}")
        reality = n.get("reality-opts") or n.get("reality_opts") or {}
        tls = bool(n.get("tls") or reality or typ in ("trojan", "anytls"))
        sni = n.get("servername") or n.get("sni") or server
        if net == "ws":
            opts = n.get("ws-opts") or {}
            headers = opts.get("headers") or {}
            host = headers.get("Host") or headers.get("host") or sni
            parts += [f"obfs={'wss' if tls else 'ws'}", f"obfs-uri={opts.get('path') or '/'}", f"obfs-host={host}"]
        elif tls:
            if typ in ("trojan", "anytls"):
                parts += ["over-tls=true", f"tls-host={sni}"]
            else:
                parts += ["obfs=over-tls", f"obfs-host={sni}"]
        if isinstance(reality, dict) and reality.get("public-key"):
            parts += [f"reality-base64-pubkey={reality['public-key']}",
                      f"reality-hex-shortid={reality.get('short-id') or ''}", "fast-open=false"]
        if typ == "vless" and n.get("flow"):
            parts.append(f"vless-flow={n['flow']}")
        if tls and n.get("skip-cert-verify"):
            parts.append("tls-verification=false")
        parts.append(f"tag={name}")
        server_lines.append(", ".join(parts))
    lines += ["[server_local]", *server_lines, ""]
    lines += ["[policy]"]
    if server_lines:
        tags = []
        for line in server_lines:
            if ", tag=" in line:
                tags.append(line.rsplit(", tag=", 1)[-1].strip())
        if tags:
            lines.append(f"static=🚀 节点选择, {', '.join(tags)}")
            lines.append(f"url-latency-benchmark=♻️ 自动选择, {', '.join(tags)}, check-interval=300")
    # No dangling reference when all nodes use unsupported protocols.
    final_policy = "🚀 节点选择" if server_lines else "direct"
    lines += ["", "[filter_local]", "geoip, cn, direct", f"final, {final_policy}"]
    return "\n".join(lines) + "\n"


def to_egern(nodes: list[dict[str, Any]]) -> str:
    """Egern 配置（YAML）。

    ⚠️ Egern 不是 Clash 系，三点都不一样，直接把 Clash YAML 丢给它会 0 节点：
      1. 策略组段名是 ``policy_groups``（不是 proxy_groups）
      2. 条目是「单键嵌套」写法 ``- shadowsocks: {…}``，不是 ``type: shadowsocks``
      3. 自动测速组类型是 ``auto_test``（不是 url-test）
    字段与段名对齐官方文档 egernapp.com/zh-CN/docs/configuration/*
    """
    # 2026-11-27 P1#8 同族：这些协议的 TLS 是协议固有属性，源数据里不一定有
    # ``tls: true`` —— Clash YAML 与 trojan/anytls/tuic/hysteria2 分享链接都不写，
    # 内核却一律按 TLS 连。只看 n["tls"] 会把它们渲染成明文，节点静默不通。
    TLS_INHERENT = ("trojan", "anytls", "tuic", "hysteria2", "hy2")

    def _transport(n: dict[str, Any]) -> dict[str, Any] | None:
        """传输层：ws/wss、http1/http2、grpc、tls/tcp。"""
        net = str(n.get("network") or "").lower()
        tls = bool(n.get("tls")) or str(n.get("type") or "").lower() in TLS_INHERENT
        sni = n.get("sni") or n.get("servername")
        skip = n.get("skip-cert-verify")
        # 2026-10-18：Egern 支持 Reality，但此前完全没写 reality 段，
        # 结果 reality 节点在 Egern 里被当成普通 TLS，一律连不上。
        _ro = n.get("reality-opts") or n.get("reality_opts") or {}
        reality = None
        if isinstance(_ro, dict) and _ro.get("public-key"):
            reality = {"public_key": str(_ro["public-key"]),
                       "short_id": str(_ro.get("short-id") or "")}
        if net == "ws":
            opts = n.get("ws-opts") or {}
            key = "wss" if tls else "ws"
            inner: dict[str, Any] = {"path": opts.get("path") or "/"}
            host = (opts.get("headers") or {}).get("Host")
            if host:
                inner["headers"] = {"Host": host}
            if tls:
                if sni:
                    inner["sni"] = sni
                if skip is not None:
                    inner["skip_tls_verify"] = bool(skip)
            if reality:
                inner["reality"] = reality
            return {key: inner}
        if net == "grpc":
            opts = n.get("grpc-opts") or {}
            inner = {"service_name": opts.get("grpc-service-name") or ""}
            if tls and sni:
                inner["sni"] = sni
            if reality:
                inner["reality"] = reality
            return {"grpc": inner}
        if net in ("h2", "http"):
            opts = n.get("h2-opts") or n.get("http-opts") or {}
            path = opts.get("path")
            if isinstance(path, list):
                path = path[0] if path else "/"
            inner = {"path": path or "/"}
            if tls and sni:
                inner["sni"] = sni
            if reality:
                inner["reality"] = reality
            return {"http2" if net == "h2" else "http1": inner}
        # tcp / 无传输层：TLS 用 {"tls": {...}}，明文返回 None（Egern 默认即 tcp）
        if tls:
            inner: dict[str, Any] = {}
            if sni:
                inner["sni"] = sni
            if skip is not None:
                inner["skip_tls_verify"] = bool(skip)
            if reality:
                inner["reality"] = reality
            return {"tls": inner}
        return None

    proxies: list[dict[str, Any]] = []
    for n in nodes:
        typ = str(n.get("type") or "").lower()
        name = str(n.get("name") or "node")
        server = n.get("server")
        port = n.get("port")
        if not server or not port or typ in ("temp", "unknown"):
            # 临时/未知节点无法可靠映射到 Egern 字段，跳过而不是产出半截条目
            continue
        cfg: dict[str, Any] = {"name": name, "server": server, "port": port}
        if typ == "ss":
            cipher = n.get("cipher") or "aes-256-gcm"
            if cipher == "chacha20-ietf-poly1305":
                cipher = "chacha20-poly1305"   # Egern 用不带 -ietf 的写法
            cfg.update({"method": cipher, "password": n.get("password") or "", "udp_relay": True})
            kind = "shadowsocks"
        elif typ == "vmess":
            cfg.update({"user_id": n.get("uuid") or "", "security": n.get("cipher") or "auto", "udp_relay": True})
            tr = _transport(n)
            if tr:
                cfg["transport"] = tr
            kind = "vmess"
        elif typ == "vless":
            cfg.update({"user_id": n.get("uuid") or "", "udp_relay": True})
            if n.get("flow"):
                cfg["flow"] = n["flow"]
            tr = _transport(n)
            if tr:
                cfg["transport"] = tr
            kind = "vless"
        elif typ == "trojan":
            cfg.update({"password": n.get("password") or "", "udp_relay": True})
            cfg["sni"] = n.get("sni") or n.get("servername") or server
            if n.get("skip-cert-verify") is not None:
                cfg["skip_tls_verify"] = bool(n.get("skip-cert-verify"))
            # Trojan 的 WS 走专用 websocket 字段（不是 transport）
            net = str(n.get("network") or "").lower()
            if net == "ws":
                opts = n.get("ws-opts") or {}
                ws: dict[str, Any] = {"path": opts.get("path") or "/"}
                host = (opts.get("headers") or {}).get("Host")
                if host:
                    ws["host"] = host
                cfg["websocket"] = ws
            kind = "trojan"
        elif typ in ("hysteria2", "hy2"):
            cfg.update({"auth": n.get("password") or "", "sni": n.get("sni") or server})
            if n.get("obfs"):
                cfg["obfs"] = n["obfs"]
                if n.get("obfs-password"):
                    cfg["obfs_password"] = n["obfs-password"]
            if n.get("skip-cert-verify") is not None:
                cfg["skip_tls_verify"] = bool(n.get("skip-cert-verify"))
            kind = "hysteria2"
        elif typ == "tuic":
            cfg.update({
                "uuid": n.get("uuid") or "",
                "password": n.get("password") or "",
                "udp_relay_mode": "native",
                "alpn": ["h3"],
                "sni": n.get("sni") or server,
            })
            if n.get("skip-cert-verify") is not None:
                cfg["skip_tls_verify"] = bool(n.get("skip-cert-verify"))
            kind = "tuic"
        elif typ == "anytls":
            cfg.update({
                "password": n.get("password") or "",
                "sni": n.get("sni") or server,
                "udp_relay": True,
            })
            if n.get("skip-cert-verify") is not None:
                cfg["skip_tls_verify"] = bool(n.get("skip-cert-verify"))
            kind = "anytls"
        elif typ == "ssr":
            # 2026-10-25：Sub-Store 2026-09-07 加了「Egern 输出支持 shadowsocksr」，
            # 我们以前直接 continue 丢掉 → SSR 节点在 Egern 里 0 个。
            # Egern 的 SSR 字段名用下划线（与 Clash 的连字符不同）。
            cfg.update({
                "method": n.get("cipher") or "aes-256-cfb",
                "password": n.get("password") or "",
                "protocol": n.get("protocol") or "origin",
                "protocol_param": n.get("protocol-param") or n.get("protocol_param") or "",
                "obfs": n.get("obfs") or "plain",
                "obfs_param": n.get("obfs-param") or n.get("obfs_param") or "",
                "udp_relay": True,
            })
            kind = "shadowsocksr"
        else:
            continue
        # 2026-10-25：ip-version 透传（Sub-Store 2026-09-11 加的 Egern ip-version 转换）。
        # 值：ipv4 / ipv6 / dual；只对支持的协议写，避免污染未知类型。
        ipv = n.get("ip-version") or n.get("ip_version")
        if ipv and kind in ("shadowsocks", "shadowsocksr", "vmess", "vless", "trojan", "hysteria2", "tuic", "anytls"):
            cfg["ip_version"] = str(ipv).lower()
        proxies.append({kind: cfg})

    if not proxies:
        return ""

    names = [next(iter(p.values()))["name"] for p in proxies]

    # YAML 输出：Egern 是单键嵌套结构，手写缩进比 safe_dump 更可控
    lines: list[str] = ["proxies:"]
    for p in proxies:
        kind, cfg = next(iter(p.items()))
        lines.append(f"  - {kind}:")
        for k, v in cfg.items():
            lines.extend(_egern_scalar(k, v, indent=6))

    lines.append("")
    lines.append("policy_groups:")
    # 主选择组
    lines.append("  - select:")
    lines.append("      name: 🚀 节点选择")
    lines.append("      policies:")
    for nm in names:
        lines.append(f"        - {_egern_str(nm)}")
    lines.append("      icon: globe")
    # 自动测速组
    lines.append("  - auto_test:")
    lines.append("      name: ♻️ 自动选择")
    lines.append("      policies:")
    for nm in names:
        lines.append(f"        - {_egern_str(nm)}")
    lines.append("      interval: 300")
    lines.append("      tolerance: 50")

    lines.append("")
    lines.append("rules:")
    lines.append("  - geoip:")
    lines.append("      match: CN")
    lines.append("      policy: DIRECT")
    lines.append("  - default:")
    lines.append("      policy: 🚀 节点选择")
    return "\n".join(lines) + "\n"


def _egern_str(s: str) -> str:
    """YAML 字符串：含特殊字符时加引号。"""
    s = str(s)
    if s and re.fullmatch(r"[A-Za-z0-9_\u4e00-\u9fff./@+-]+", s):
        return s
    return '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _egern_scalar(key: str, value: Any, indent: int = 6) -> list[str]:
    """把 Egern 配置项渲染成缩进正确的 YAML 行（嵌套 dict / 标量列表）。"""
    pad = " " * indent
    if isinstance(value, dict):
        out = [f"{pad}{key}:"]
        for k, v in value.items():
            out.extend(_egern_scalar(k, v, indent + 2))
        return out
    if isinstance(value, list):
        out = [f"{pad}{key}:"]
        for item in value:
            out.append(f"{pad}  - {_egern_str(item) if isinstance(item, str) else item}")
        return out
    if isinstance(value, bool):
        return [f"{pad}{key}: {'true' if value else 'false'}"]
    if isinstance(value, (int, float)):
        return [f"{pad}{key}: {value}"]
    if value is None:
        return []
    return [f"{pad}{key}: {_egern_str(value)}"]


def _sb_tls(n: dict[str, Any], server: Any) -> dict[str, Any] | None:
    """构造 sing-box 的 tls 对象。

    ⚠️ sing-box 的 tls 必须是**对象**（{enabled, server_name, reality, ...}），
    不是布尔值。此前直接把 Clash 的 `tls: true` 抄过来，内核会直接拒绝整份配置：
      decode config: outbounds[4].tls: json: cannot unmarshal bool into Go value
    实测线上 509/867 个节点因此中招，客户端导入后整份订阅加载失败。
    """
    tls = n.get("tls")
    reality = n.get("reality-opts") or {}
    if not tls and not reality:
        return None
    out: dict[str, Any] = {"enabled": True}
    sni = n.get("servername") or n.get("sni")
    if sni:
        out["server_name"] = sni
    if n.get("alpn"):
        alpn = n["alpn"]
        out["alpn"] = alpn if isinstance(alpn, list) else [str(alpn)]
    if n.get("skip-cert-verify") is not None:
        out["insecure"] = bool(n.get("skip-cert-verify"))
    # uTLS 指纹（sing-box 字段名是 utls.fingerprint）
    fp = n.get("client-fingerprint") or n.get("fingerprint")
    if fp:
        out["utls"] = {"enabled": True, "fingerprint": str(fp)}
    # REALITY：sing-box 用 reality.public_key / short_id
    if isinstance(reality, dict) and reality.get("public-key"):
        out["reality"] = {
            "enabled": True,
            "public_key": str(reality.get("public-key") or ""),
        }
        if reality.get("short-id"):
            out["reality"]["short_id"] = str(reality["short-id"])
    return out


def _sb_transport(n: dict[str, Any]) -> dict[str, Any] | None:
    """构造 sing-box 的 transport 对象（ws / grpc / http / httpupgrade）。"""
    net = str(n.get("network") or "").lower()
    if net == "ws":
        opts = n.get("ws-opts") or {}
        tr: dict[str, Any] = {"type": "ws", "path": opts.get("path") or "/"}
        headers = opts.get("headers") or {}
        if headers:
            tr["headers"] = {str(k): str(v) for k, v in headers.items()}
        # v2ray-http-upgrade 在 sing-box 里是独立 transport 类型
        if opts.get("v2ray-http-upgrade"):
            tr = {"type": "httpupgrade", "path": opts.get("path") or "/"}
            if headers:
                tr["headers"] = {str(k): str(v) for k, v in headers.items()}
        return tr
    if net == "grpc":
        opts = n.get("grpc-opts") or {}
        svc = opts.get("grpc-service-name") or opts.get("serviceName") or ""
        tr = {"type": "grpc"}
        if svc:
            tr["service_name"] = str(svc)
        return tr
    # 2026-11-22：显式 httpupgrade（Clash 源 network: httpupgrade / URI
    # type=httpupgrade）。节点侧统一落 ws-opts + v2ray-http-upgrade 或
    # 独立 httpupgrade-opts，这里映射为 sing-box 的 httpupgrade transport。
    if net == "httpupgrade":
        opts = n.get("httpupgrade-opts") or n.get("httpupgrade_opts") or {}
        if not opts:
            wso = n.get("ws-opts") or {}
            opts = {
                "path": wso.get("path") or "/",
                "headers": wso.get("headers") or {},
            }
        tr = {"type": "httpupgrade", "path": opts.get("path") or "/"}
        headers = opts.get("headers") or {}
        if headers:
            tr["headers"] = {str(k): str(v) for k, v in headers.items()}
        return tr
    if net in ("h2", "http"):
        opts = n.get("h2-opts") or n.get("http-opts") or {}
        path = opts.get("path")
        if isinstance(path, list):
            path = path[0] if path else "/"
        tr = {"type": "http", "path": path or "/"}
        headers = opts.get("headers") or {}
        host = headers.get("Host") or headers.get("host")
        if isinstance(host, list):
            host = host[0] if host else None
        if host:
            tr["host"] = [str(host)] if not isinstance(host, list) else [str(x) for x in host]
        return tr
    # 2026-11-22：xhttp 在 sing-box 内核里 transport.type=xhttp 自 1.12 才支持，
    # 且旧内核对未知 transport 直接 FATAL 拒整份配置——node 端 bot.mjs:2255
    # 同样把 xhttp 节点从 sing-box 输出剔除。这里返回 None 交由 to_singbox
    # 跳过该节点，保持 sing-box 配置可导入。
    if net == "xhttp":
        return None
    return None


def to_singbox(nodes: list[dict[str, Any]]) -> str:
    """sing-box 配置（JSON）。

    ⚠️ 不能直接把 Clash 字段抄过来：两者字段名与类型都不同
      · tls：Clash 是 bool，sing-box 必须是对象
      · port → server_port
      · cipher → method(ss) / security(vmess)
      · network/ws-opts → transport 对象
      · servername → tls.server_name
    字段映射对齐 sing-box 官方 Outbound 定义与 Sub-Store 的 sing-box producer。
    """
    outbounds: list[dict[str, Any]] = []
    tags: list[str] = []
    for n in nodes:
        typ = str(n.get("type") or "").lower()
        tag = str(n.get("name") or "node")
        server = n.get("server")
        port = n.get("port")
        if not server or not port or typ in ("temp", "unknown"):
            continue
        # 2026-11-22：xhttp 节点从 sing-box 输出剔除（sing-box 旧内核对未知
        # transport FATAL 拒整份配置；node 端 bot.mjs:2255 SB_TRANSPORT_OK
        # 同样不含 xhttp）。裸 TCP 降级会产出连不上的假节点，直接跳过。
        if str(n.get("network") or "").lower() == "xhttp" and typ in ("vmess", "vless", "trojan"):
            continue
        ob: dict[str, Any] = {"tag": tag}
        if typ == "ss":
            ob.update({
                "type": "shadowsocks",
                "server": server,
                "server_port": int(port),
                "method": n.get("cipher") or "aes-256-gcm",
                "password": n.get("password") or "",
            })
            # SS 插件（SIP003）：sing-box 只内置 obfs-local / v2ray-plugin，
            # 且 plugin_opts 用「分号」分隔（Clash 是逗号），参数名也不同
            # （Clash 的 mode/host ↔ SIP003 的 obfs/obfs-host）。
            plugin = str(n.get("plugin") or "").lower()
            opts = n.get("plugin-opts") or {}
            if plugin == "obfs":
                ob["plugin"] = "obfs-local"
                parts = []
                if opts.get("mode"):
                    parts.append(f"obfs={opts['mode']}")
                if opts.get("host"):
                    parts.append(f"obfs-host={opts['host']}")
                if parts:
                    ob["plugin_opts"] = ";".join(parts)
            elif plugin in ("v2ray-plugin", "v2ray"):
                ob["plugin"] = "v2ray-plugin"
                parts = []
                if opts.get("mode"):
                    parts.append(f"mode={opts['mode']}")
                if opts.get("host"):
                    parts.append(f"host={opts['host']}")
                if opts.get("path"):
                    parts.append(f"path={opts['path']}")
                if opts.get("tls"):
                    parts.append("tls")
                if parts:
                    ob["plugin_opts"] = ";".join(parts)
            # 其余插件 sing-box 不支持：不带 plugin 字段，至少保证节点本身可用
        elif typ == "vmess":
            ob.update({
                "type": "vmess",
                "server": server,
                "server_port": int(port),
                "uuid": n.get("uuid") or "",
                "security": n.get("cipher") or "auto",
                "alter_id": int(n.get("alterId") or 0),
            })
            tls = _sb_tls(n, server)
            if tls:
                ob["tls"] = tls
            tr = _sb_transport(n)
            if tr:
                ob["transport"] = tr
        elif typ == "vless":
            ob.update({
                "type": "vless",
                "server": server,
                "server_port": int(port),
                "uuid": n.get("uuid") or "",
            })
            if n.get("flow"):
                ob["flow"] = str(n["flow"])
            tls = _sb_tls(n, server)
            if tls:
                ob["tls"] = tls
            tr = _sb_transport(n)
            if tr:
                ob["transport"] = tr
            # packet-encoding: xudp 在 sing-box 里对应 packet_encoding
            if n.get("packet-encoding"):
                ob["packet_encoding"] = str(n["packet-encoding"])
        elif typ == "trojan":
            ob.update({
                "type": "trojan",
                "server": server,
                "server_port": int(port),
                "password": n.get("password") or "",
            })
            # ⚠️ 2026-11-27 P1#8：trojan 天生强制 TLS。URI 解析不写 ``tls`` 布尔
            #    （对齐 Sub-Store），此时 ``_sb_tls`` 返回 None，渲染出的 outbound
            #    就裸着没有 tls —— sni/insecure/alpn 一起丢。sing-box 的 schema
            #    校验（check 退出 0）发现不了这种语义缺陷，客户端导入后节点静默不通。
            #    Node 侧 normTls 一直会补，两端因此漂移。这里与 hysteria2/anytls
            #    同策略：缺省即补 tls.enabled，并保住 sni。
            tls = _sb_tls(n, server) or {"enabled": True}
            tls.setdefault("enabled", True)
            tls.setdefault(
                "server_name",
                str(n.get("sni") or n.get("servername") or server),
            )
            ob["tls"] = tls
            tr = _sb_transport(n)
            if tr:
                ob["transport"] = tr
        elif typ in ("hysteria2", "hy2"):
            ob.update({
                "type": "hysteria2",
                "server": server,
                "server_port": int(port),
                "password": n.get("password") or n.get("auth") or "",
            })
            # ⚠️ hysteria2 基于 QUIC，TLS 是协议固有要求，缺了内核报
            #    "initialize outbound[N]: TLS required" 并拒绝加载整份配置。
            tls = _sb_tls(n, server) or {"enabled": True}
            tls.setdefault("server_name", str(n.get("sni") or server))
            ob["tls"] = tls
            if n.get("obfs"):
                ob["obfs"] = {
                    "type": str(n["obfs"]),
                    "password": str(n.get("obfs-password") or ""),
                }
            # 端口跳跃：sing-box 的 server_ports 是「字符串数组」，元素为单端口
            # 或 `start:end` 形式（不是 Clash 的 `start-end`，也不是整体数组）
            if n.get("ports"):
                ranges = []
                for part in str(n["ports"]).split(","):
                    part = part.strip()
                    m = re.fullmatch(r"(\d+)\s*[-:]\s*(\d+)", part)
                    ranges.append(f"{m.group(1)}:{m.group(2)}" if m else part)
                if ranges:
                    ob["server_ports"] = ranges
        elif typ == "tuic":
            ob.update({
                "type": "tuic",
                "server": server,
                "server_port": int(port),
                "uuid": n.get("uuid") or "",
                "password": n.get("password") or "",
            })
            tls = _sb_tls(n, server)
            if tls:
                ob["tls"] = tls
            else:
                ob["tls"] = {"enabled": True, "server_name": str(n.get("sni") or server)}
            if n.get("udp-relay-mode"):
                ob["udp_relay_mode"] = str(n["udp-relay-mode"])
            if n.get("congestion-controller"):
                ob["congestion_control"] = str(n["congestion-controller"])
        elif typ == "anytls":
            ob.update({
                "type": "anytls",
                "server": server,
                "server_port": int(port),
                "password": n.get("password") or "",
            })
            # anytls 是 TLS 隧道协议，TLS 必填（缺了内核报 TLS required）
            tls = _sb_tls(n, server) or {"enabled": True}
            tls.setdefault("server_name", str(n.get("sni") or server))
            ob["tls"] = tls
        else:
            # 未支持的协议：跳过，避免产出半截条目让内核拒绝整份配置
            continue
        outbounds.append(ob)
        tags.append(tag)

    data = {
        "log": {"level": "info"},
        # ⚠️ DNS 用「legacy」写法：1.12+ 会打印弃用警告，但 1.11 及更早版本
        #    能正常加载；换成新格式（type: https + default_domain_resolver）
        #    会让 1.11 直接报 unknown field 拒绝整份配置。
        #    用户手上的客户端内核版本混杂，这里优先保证「都能加载」。
        "dns": {
            "servers": [
                {"tag": "cloudflare", "address": "https://1.1.1.1/dns-query"},
                {"tag": "google", "address": "https://8.8.8.8/dns-query"},
            ],
        },
        "inbounds": [
            {
                "type": "mixed",
                "tag": "mixed-in",
                "listen": "127.0.0.1",
                "listen_port": 7890,
            }
        ],
        "outbounds": [
            {"type": "selector", "tag": "proxy", "outbounds": tags or ["direct"]},
            {
                "type": "urltest",
                "tag": "auto",
                "outbounds": tags or ["direct"],
                "url": "http://www.gstatic.com/generate_204",
                "interval": "5m",
            },
            {"type": "direct", "tag": "direct"},
            *outbounds,
        ],
        "route": {
            "rules": [
                {"ip_is_private": True, "outbound": "direct"},
            ],
            "final": "proxy",
        },
    }
    return json.dumps(data, ensure_ascii=False, indent=2)

def detect_target_format(user_agent: str, requested: str = "") -> str:
    """Choose an output format from a client User-Agent.

    An explicit ``requested`` value always wins.  The matching is intentionally
    conservative: unknown clients receive the broadly compatible Clash format.
    """

    requested = (requested or "").strip().lower()
    if requested:
        aliases = {
            "sing-box": "singbox",
            "sing_box": "singbox",
            "v2ray": "base64",
            "v2rayn": "base64",
            "quantumult": "qx",
            "quantumultx": "qx",
            "shadowrocket": "shadowrocket",
            "rocket": "shadowrocket",
            "sr": "shadowrocket",
            "loon": "loon",
            "surfboard": "surfboard",
            "egern": "egern",
        }
        return aliases.get(requested, requested)
    ua = (user_agent or "").lower()
    if any(token in ua for token in ("quantumult", "quantumultx", " qx")):
        return "qx"
    # 小火箭吃 base64 订阅；若返回 Surge 分段配置会导入 0 节点。
    if "shadowrocket" in ua:
        return "shadowrocket"
    if "egern" in ua:
        return "egern"
    if "loon" in ua:
        return "loon"
    if "surfboard" in ua:
        return "surfboard"
    if "surge" in ua:
        return "surge"
    if "sing-box" in ua or "singbox" in ua or "hiddify" in ua or "karing" in ua:
        return "singbox"
    # NekoBox / v2rayNG / v2rayN 这类客户端吃 Base64 URI 列表，
    # 给它们 Clash YAML 会导入 0 节点。
    if any(token in ua for token in ("nekobox", "neko", "v2rayng", "v2rayn", "v2ray")):
        return "base64"
    if any(token in ua for token in ("clash", "mihomo", "flclash", "stash", "bettbox", "karing")):
        return "clash"
    return "clash"


_INFO_NODE_NAME_RE = re.compile(
    r"下载次数|重新领取|请续费|已到期|已过期|流量.{0,8}(用完|用尽)|用完|用尽|请购买|已失效"
    r"|设备数|超限|维护中|停机|公告|距离下次重置|剩余流量[：:｜|]|到期[：:]|官网[：:]",
    re.I,
)


def _is_info_node(n: dict[str, Any]) -> bool:
    """节点是否为占位/信息条（不承载真实流量）。server 是回环地址也算。

    与 _is_placeholder_node 同一口径，但不依赖它，方便单测只抽这一个函数。
    """
    sv = str((n or {}).get("server") or "").strip().lower()
    if sv in ("127.0.0.1", "0.0.0.0", "localhost", "::1", "::"):
        return True
    name = str((n or {}).get("name") or "")
    return bool(_INFO_NODE_NAME_RE.search(name))


def strip_placeholder_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """2026-12-07：剔除占位/信息类节点；只剩占位时原样返回（保持全占位可诊断）。

    自动刷新的差异比对必须用它 —— 否则吹雪云那种写成
    ``name: 剩余流量：987.11 GB`` 的信息条，名字随流量实时变化，会被判成
    renamed，导致每次刷新都推送一条「✏️ 改名」通知。
    """
    real = [n for n in nodes if not _is_info_node(n)]
    return real if real else list(nodes)


def apply_rules_to_nodes(
    nodes: list[dict[str, Any]],
    rules: list[dict[str, Any]] | list[SubscriptionRule] | None,
) -> list[dict[str, Any]]:
    if not rules:
        return [dict(node) for node in nodes]
    return apply_subscription_rules(nodes, rules)


def snapshot_nodes(nodes: list[dict[str, Any]]) -> dict[str, str]:
    """Return a compact identity -> display-name snapshot."""

    result: dict[str, str] = {}
    for node in nodes:
        key = "|".join(
            str(node.get(field) or "")
            for field in ("type", "server", "port", "uuid", "password")
        )
        result[key] = str(node.get("name") or "")
    return result


def diff_snapshots(
    old: dict[str, str] | None,
    new: dict[str, str],
) -> tuple[list[str], list[str], list[str]]:
    old = old or {}
    added = [new[key] for key in new.keys() - old.keys()]
    removed = [old[key] for key in old.keys() - new.keys()]
    renamed = [
        f"{old[key]} → {new[key]}"
        for key in old.keys() & new.keys()
        if old[key] != new[key]
    ]
    return sorted(added), sorted(removed), sorted(renamed)


def format_bytes_gb(val: float | None) -> str:
    if val is None:
        return "?"
    # 「不限量」哨兵值（如 9999999999 GB）不该原样显示
    if is_unlimited_total(val):
        return "不限量"
    return f"{val:.2f} GB"


def format_expire(ts: int | None) -> str:
    if not ts:
        return "长期有效"
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def remain_text(ts: int | None) -> str:
    if not ts:
        return "长期有效"
    now = int(datetime.now(tz=timezone.utc).timestamp())
    delta = ts - now
    if delta < 0:
        return "已过期"
    days = delta // 86400
    hours = (delta % 86400) // 3600
    return f"{days}天{hours}小时"
