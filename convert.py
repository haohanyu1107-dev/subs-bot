from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import aiohttp
import yaml
from subs_features import SubscriptionRule, apply_subscription_rules

PROTO_RE = re.compile(
    r"^(?:ss|ssr|vmess|vless|trojan|hysteria2?|hy2|tuic|snell|wireguard|anytls|socks5(?:-tls)?)://\S+",
    re.I,
)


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


def _b64decode(data: str) -> bytes | None:
    s = data.strip().replace("-", "+").replace("_", "/")
    pad = "=" * ((4 - len(s) % 4) % 4)
    try:
        return base64.b64decode(s + pad)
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


def extract_share_links(text: str) -> list[str]:
    links: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if PROTO_RE.match(line):
            links.append(line)
            continue
        raw = _b64decode(line)
        if raw:
            try:
                decoded = raw.decode("utf-8")
            except Exception:
                continue
            for sub in decoded.splitlines():
                sub = sub.strip()
                if PROTO_RE.match(sub):
                    links.append(sub)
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
        data = json.loads(_b64decode(raw) or b"{}")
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
    if data.get("path"):
        node["ws-opts"] = {"path": data.get("path"), "headers": {"Host": data.get("host") or ""}}
    return node


def parse_share_link(url: str) -> dict[str, Any] | None:
    lower = url.lower()
    if lower.startswith("vmess://"):
        return parse_vmess(url)
    name = node_name_from_url(url)
    try:
        u = urlparse(url.split("#", 1)[0])
    except Exception:
        return {"name": name, "type": "unknown", "share": url}
    scheme = (u.scheme or "unknown").lower()
    if scheme == "hy2":
        scheme = "hysteria2"
    host = u.hostname or ""
    port = u.port or 0
    username = unquote(u.username or "")
    password = unquote(u.password or "")
    qs = {k: v[0] for k, v in parse_qs(u.query).items()}
    node: dict[str, Any] = {"name": name, "type": scheme, "server": host, "port": port, "share": url}
    if scheme == "vless":
        node.update({
            "uuid": username,
            "tls": qs.get("security") in ("tls", "reality"),
            "flow": qs.get("flow") or "",
            "network": qs.get("type") or "tcp",
            "client-fingerprint": qs.get("fp") or "chrome",
            "servername": qs.get("sni") or "",
        })
        if qs.get("security") == "reality":
            node["reality-opts"] = {"public-key": qs.get("pbk") or "", "short-id": qs.get("sid") or ""}
    elif scheme == "trojan":
        node.update({
            "password": username,
            "sni": qs.get("sni") or host,
            "skip-cert-verify": qs.get("allowInsecure") in ("1", "true", "True"),
        })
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
    return tuple("" if p is None else str(p) for p in parts)


def dedup_nodes(nodes: list[dict[str, Any]], limit: int | None = None) -> list[dict[str, Any]]:
    """Drop nodes that repeat an already-seen connection, preserving order."""
    seen: set[tuple[str, ...]] = set()
    out: list[dict[str, Any]] = []
    for node in nodes:
        node = normalize_private_node(node)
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
            # 小于 1e9 的按 GB 计，否则视为字节
            factor = 1.0 if total >= 1e9 else 1024 ** 3
            out["traffic_total"] = total * factor
            out["traffic_used"] = (up + dl) * factor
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
    uuid = str(node.get("uuid") or "")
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
            data = yaml.safe_load(text)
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


async def fetch_subscription(url: str, timeout: int = 25) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    headers = {
        "User-Agent": "clash-meta/1.18.0",
        "Accept": "*/*",
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                body = await resp.text(errors="ignore")
                meta = parse_subscription_headers(resp.headers)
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
                nodes = parse_nodes_from_text(body)
                if not nodes and resp.status >= 400:
                    return [], meta, f"HTTP {resp.status}"
                nodes = dedup_nodes(nodes, MAX_NODES_PER_SUB)
                return nodes, meta, None
    except Exception as e:
        return [], {"traffic_used": None, "traffic_total": None, "expire_at": None, "profile_name": None}, str(e)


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
    """Transport parameters shared by vless/vmess/trojan."""
    net = str(node.get("network") or "tcp")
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
    grpc = node.get("grpc-opts") or node.get("grpc_opts") or {}
    if net == "grpc" and isinstance(grpc, dict):
        if grpc.get("grpc-service-name"):
            out["serviceName"] = grpc["grpc-service-name"]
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
            "encryption": "none",
            "security": sec,
            "flow": node.get("flow"),
            "sni": node.get("servername") or node.get("sni"),
            "fp": node.get("client-fingerprint"),
            "pbk": reality.get("public-key") if isinstance(reality, dict) else None,
            "sid": reality.get("short-id") if isinstance(reality, dict) else None,
            "alpn": ",".join(node["alpn"]) if isinstance(node.get("alpn"), list) else node.get("alpn"),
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
        }
        params.update(_ws_params(node))
        return f"trojan://{quote(str(node.get('password') or ''), safe='')}@{server}:{port}{_qs(params)}{tag}"

    if typ == "ss":
        method = node.get("cipher") or "aes-256-gcm"
        pwd = node.get("password") or ""
        userinfo = base64.b64encode(f"{method}:{pwd}".encode("utf-8")).decode("ascii")
        return f"ss://{userinfo}@{server}:{port}{tag}"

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
        params = {
            "sni": node.get("sni") or node.get("servername"),
            "insecure": 1 if node.get("skip-cert-verify") else None,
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
    groups = [
        {
            "name": "🚀 节点选择",
            "type": "select",
            "proxies": (["♻️ 自动选择", "DIRECT"] + names) if names else ["DIRECT"],
        },
        {
            "name": "♻️ 自动选择",
            "type": "url-test",
            "proxies": names or ["DIRECT"],
            "url": "http://www.gstatic.com/generate_204",
            "interval": 300,
            "tolerance": 50,
        },
    ]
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
        "rules": [
            "GEOIP,LAN,DIRECT,no-resolve",
            "GEOIP,CN,DIRECT",
            "MATCH,🚀 节点选择",
        ],
    }
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)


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
                f"{name} = ss, {server}, {port}, encrypt-method={n.get('cipher') or 'aes-256-gcm'}, password={n.get('password') or ''}"
            )
        elif typ == "trojan":
            lines.append(
                f"{name} = trojan, {server}, {port}, password={n.get('password') or ''}, sni={n.get('sni') or server}"
            )
        elif typ == "vmess":
            lines.append(
                f"{name} = vmess, {server}, {port}, username={n.get('uuid') or ''}, tls={'true' if n.get('tls') else 'false'}"
            )
        elif typ == "vless":
            lines.append(
                f"{name} = vless, {server}, {port}, username={n.get('uuid') or ''}, tls={'true' if n.get('tls') else 'false'}"
            )
        elif typ in ("hysteria2", "hy2"):
            lines.append(
                f"{name} = hysteria2, {server}, {port}, password={n.get('password') or ''}, "
                f"sni={n.get('sni') or server}, skip-cert-verify={'true' if n.get('skip-cert-verify') else 'false'}"
            )
        elif typ == "tuic":
            lines.append(
                f"{name} = tuic, {server}, {port}, token={n.get('password') or ''}, "
                f"sni={n.get('sni') or server}"
            )
        elif typ == "anytls":
            lines.append(
                f"{name} = anytls, {server}, {port}, password={n.get('password') or ''}, "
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
        share = n.get("share")
        if share:
            server_lines.append(str(share))
            continue
        name = str(n.get("name") or "node")
        typ = str(n.get("type") or "")
        server = n.get("server") or ""
        port = n.get("port") or ""
        if typ == "ss":
            server_lines.append(
                f"shadowsocks={server}:{port}, method={n.get('cipher') or 'aes-256-gcm'}, password={n.get('password') or ''}, tag={name}"
            )
        elif typ == "trojan":
            server_lines.append(
                f"trojan={server}:{port}, password={n.get('password') or ''}, over-tls=true, tls-host={n.get('sni') or server}, tag={name}"
            )
        elif typ == "vmess":
            server_lines.append(
                f"vmess={server}:{port}, method=chacha20-ietf-poly1305, password={n.get('uuid') or ''}, tag={name}"
            )
        elif typ == "vless":
            # QuantumultX has no native vless; the closest working mapping is
            # an over-tls vmess-style entry, which QX accepts and can dial.
            server_lines.append(
                f"vmess={server}:{port}, method=none, password={n.get('uuid') or ''}, "
                f"obfs=over-tls, obfs-host={n.get('servername') or n.get('sni') or server}, tag={name}"
            )
        elif typ in ("hysteria2", "hy2"):
            server_lines.append(
                f"hysteria2={server}:{port}, password={n.get('password') or ''}, "
                f"over-tls=true, tls-host={n.get('sni') or server}, tag={name}"
            )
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
    lines += ["", "[filter_local]", "geoip, cn, direct", "final, 🚀 节点选择"]
    return "\n".join(lines) + "\n"


def to_egern(nodes: list[dict[str, Any]]) -> str:
    """Egern 配置（YAML）。

    ⚠️ Egern 不是 Clash 系，三点都不一样，直接把 Clash YAML 丢给它会 0 节点：
      1. 策略组段名是 ``policy_groups``（不是 proxy_groups）
      2. 条目是「单键嵌套」写法 ``- shadowsocks: {…}``，不是 ``type: shadowsocks``
      3. 自动测速组类型是 ``auto_test``（不是 url-test）
    字段与段名对齐官方文档 egernapp.com/zh-CN/docs/configuration/*
    """
    def _transport(n: dict[str, Any]) -> dict[str, Any] | None:
        """传输层：ws/wss、http1/http2、grpc、tls/tcp。"""
        net = str(n.get("network") or "").lower()
        tls = bool(n.get("tls"))
        sni = n.get("sni") or n.get("servername")
        skip = n.get("skip-cert-verify")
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
            return {key: inner}
        if net == "grpc":
            opts = n.get("grpc-opts") or {}
            inner = {"service_name": opts.get("grpc-service-name") or ""}
            if tls and sni:
                inner["sni"] = sni
            return {"grpc": inner}
        if net in ("h2", "http"):
            opts = n.get("h2-opts") or n.get("http-opts") or {}
            path = opts.get("path")
            if isinstance(path, list):
                path = path[0] if path else "/"
            inner = {"path": path or "/"}
            if tls and sni:
                inner["sni"] = sni
            return {"http2" if net == "h2" else "http1": inner}
        # tcp / 无传输层：TLS 用 {"tls": {...}}，明文返回 None（Egern 默认即 tcp）
        if tls:
            inner: dict[str, Any] = {}
            if sni:
                inner["sni"] = sni
            if skip is not None:
                inner["skip_tls_verify"] = bool(skip)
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
        else:
            continue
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
            tls = _sb_tls(n, server)
            if tls:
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
