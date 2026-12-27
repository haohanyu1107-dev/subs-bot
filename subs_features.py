"""Feature helpers for the @haohan_chatBot subscription service.

This module deliberately contains no Telegram UI code.  It owns the data
transformations and network probes so the bot handlers stay small and the
behaviour can be tested independently.
"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import re
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

import aiohttp


MAX_PROBE_NODES = 120
MAX_PROBE_CONCURRENCY = 8
DEFAULT_PROBE_TIMEOUT = 2.5


@dataclass(slots=True)
class SubscriptionRule:
    """One ordered operation in a subscription processing pipeline."""

    action: str
    value: str = ""
    replacement: str = ""
    enabled: bool = True

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "SubscriptionRule":
        return cls(
            action=str(row.get("action") or "").strip().lower(),
            value=str(row.get("value") or ""),
            replacement=str(row.get("replacement") or ""),
            enabled=bool(row.get("enabled", 1)),
        )


@dataclass(slots=True)
class ProbeResult:
    node_name: str
    node_type: str
    server: str
    port: int
    ok: bool
    latency_ms: float | None = None
    error: str = ""


def _disp_width(text: str) -> int:
    """显示宽度：有 kbd.disp_width 就用它（CJK/emoji 记 2），否则退化为字符数。"""
    try:
        from kbd import disp_width
    except Exception:  # noqa: BLE001 - 单文件运行/无 kbd 时退化
        return len(text)
    return disp_width(text)


def short_error(text: str, cells: int = 26) -> str:
    """把探测错误压成一行（按显示宽度截断，CJK/emoji 记 2 格）。

    - 去掉 `curl: (52) ` 这类前缀，只留人话；
    - 超宽时在预算内截断并补 `…`，绝不切出 `curl: (5` 这种半句。
    """
    raw = " ".join(str(text or "").split())
    raw = re.sub(r"curl: \(\d+\)\s*", "", raw).strip() or raw
    if _disp_width(raw) <= cells:
        return raw
    out, used = "", 0
    for ch in raw:
        w = _disp_width(ch)
        if used + w > cells - 1:
            break
        out += ch
        used += w
    return out.rstrip(" ·:：,，") + "…"


def fmt_latency(ms: float | None) -> str:
    """延迟人话：1 秒以内用整数毫秒，超过就换秒——死节点偶尔会报到十几秒。"""
    if ms is None:
        return "—"
    value = float(ms)
    if value < 1000:
        return f"{value:.0f} ms"
    return f"{value / 1000:.1f} s"


def latency_grade(ms: float | None) -> str:
    """延迟分档（国内目标实测口径）：<=120 ms 顺畅，<=250 可用，<=500 偏慢，其余红。"""
    if ms is None:
        return "🔴"
    value = float(ms)
    if value <= 120:
        return "🟢"
    if value <= 250:
        return "🟡"
    if value <= 500:
        return "🟠"
    return "🔴"


@dataclass(slots=True)
class RefreshSummary:
    checked: int = 0
    changed: int = 0
    failed: int = 0
    added: int = 0
    removed: int = 0
    notifications: list[tuple[int, str]] = field(default_factory=list)


def _node_search_text(node: dict[str, Any]) -> str:
    return " ".join(
        str(node.get(field) or "")
        for field in ("name", "server", "share", "type")
    )


def _safe_regex(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern)
    except re.error:
        return None


def apply_subscription_rules(
    nodes: list[dict[str, Any]],
    rules: Iterable[SubscriptionRule | dict[str, Any]],
) -> list[dict[str, Any]]:
    """Apply filtering and renaming rules while preserving node order.

    Supported actions:

    - ``include`` / ``exclude``: value is a regex or case-insensitive substring
    - ``rename``: value is a regex, replacement is the replacement text
    - ``type``: keep only a protocol type
    - ``sort``: value is ``name``, ``type`` or ``server``
    - ``dedup``: remove duplicate connection identities
    """

    current = [dict(node) for node in nodes]
    for raw in rules:
        rule = raw if isinstance(raw, SubscriptionRule) else SubscriptionRule.from_row(raw)
        if not rule.enabled or not rule.action:
            continue
        action = rule.action.lower()
        value = rule.value.strip()
        if action in ("include", "exclude"):
            regex = _safe_regex(value)
            needle = value.casefold()
            kept: list[dict[str, Any]] = []
            for node in current:
                haystack = _node_search_text(node)
                matched = bool(regex.search(haystack)) if regex else needle in haystack.casefold()
                if action == "include" and matched:
                    kept.append(node)
                elif action == "exclude" and not matched:
                    kept.append(node)
            current = kept
            continue
        if action == "type":
            wanted = value.casefold()
            current = [
                node for node in current
                if str(node.get("type") or "").casefold() == wanted
            ]
            continue
        if action == "rename":
            regex = _safe_regex(value)
            for node in current:
                old_name = str(node.get("name") or "")
                if regex:
                    node["name"] = regex.sub(rule.replacement, old_name)
                elif value.casefold() in old_name.casefold():
                    node["name"] = old_name.replace(value, rule.replacement)
            continue
        if action == "sort":
            key = value.casefold() or "name"
            if key in ("name", "type", "server"):
                current.sort(key=lambda node: str(node.get(key) or "").casefold())
            continue
        if action == "dedup":
            seen: set[tuple[str, ...]] = set()
            deduped: list[dict[str, Any]] = []
            for node in current:
                identity = (
                    str(node.get("type") or ""),
                    str(node.get("server") or ""),
                    str(node.get("port") or ""),
                    str(node.get("uuid") or node.get("password") or ""),
                )
                if identity in seen:
                    continue
                seen.add(identity)
                deduped.append(node)
            current = deduped
    return current


def _is_public_host(host: str) -> bool:
    host = (host or "").strip().strip("[]")
    if not host:
        return False
    if host in {"localhost", "localhost.localdomain"}:
        return False
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError:
            return False
        addresses = []
        for info in infos:
            try:
                addresses.append(ipaddress.ip_address(info[4][0]))
            except ValueError:
                continue
    if not addresses:
        return False
    return all(address.is_global for address in addresses)


async def _tcp_probe(
    node: dict[str, Any],
    timeout: float,
) -> ProbeResult:
    name = str(node.get("name") or "未命名")
    node_type = str(node.get("type") or "unknown")
    server = str(node.get("server") or "").strip()
    try:
        port = int(node.get("port") or node.get("server_port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not server or port < 1 or port > 65535:
        return ProbeResult(name, node_type, server, port, False, error="地址或端口无效")
    try:
        is_public = await asyncio.wait_for(
            asyncio.to_thread(_is_public_host, server),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        return ProbeResult(name, node_type, server, port, False, error="地址解析超时")
    if not is_public:
        return ProbeResult(name, node_type, server, port, False, error="非公网地址，已跳过")
    started = time.perf_counter()
    writer = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(server, port),
            timeout=timeout,
        )
        latency = (time.perf_counter() - started) * 1000
        return ProbeResult(name, node_type, server, port, True, round(latency, 1))
    except asyncio.TimeoutError:
        return ProbeResult(name, node_type, server, port, False, error="超时")
    except OSError as exc:
        return ProbeResult(name, node_type, server, port, False, error=type(exc).__name__)
    finally:
        if writer is not None:
            writer.close()


async def probe_nodes(
    nodes: list[dict[str, Any]],
    timeout: float = DEFAULT_PROBE_TIMEOUT,
    concurrency: int = MAX_PROBE_CONCURRENCY,
) -> list[ProbeResult]:
    """Probe node TCP endpoints with bounded concurrency.

    This is intentionally a reachability check, not a full protocol handshake.
    It gives useful latency signal without sending credentials or creating a
    general-purpose port scanner.
    """

    selected = nodes[:MAX_PROBE_NODES]
    if not selected:
        return []
    semaphore = asyncio.Semaphore(max(1, min(concurrency, MAX_PROBE_CONCURRENCY)))

    async def run_one(node: dict[str, Any]) -> ProbeResult:
        async with semaphore:
            return await _tcp_probe(node, timeout)

    return await asyncio.gather(*(run_one(node) for node in selected))


async def fetch_public_json(
    url: str,
    timeout: float = 8.0,
) -> dict[str, Any] | None:
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=timeout),
                headers={"User-Agent": "subs-bot/1.0"},
            ) as response:
                if response.status != 200:
                    return None
                data = await response.json(content_type=None)
                return data if isinstance(data, dict) else None
    except Exception:
        return None


def parse_rule_command(raw: str) -> SubscriptionRule | None:
    """Parse a compact rule command used by the Telegram text interface.

    Examples:

    ``include 香港``
    ``exclude 过期|剩余``
    ``rename (HK|Hong Kong) 香港``
    ``type vless``
    ``sort name``
    ``dedup``
    """

    raw = raw.strip()
    parts = raw.split(maxsplit=2)
    if not parts:
        return None
    action = parts[0].casefold()
    if action == "dedup":
        return SubscriptionRule(action="dedup")
    if action not in {"include", "exclude", "rename", "type", "sort"}:
        return None
    if len(parts) < 2:
        return None
    if action == "rename":
        rest = raw[len(parts[0]) :].strip()
        # A regex commonly contains spaces.  Prefer an explicit parenthesised
        # or quoted pattern so the replacement remains unambiguous.
        match = re.match(r"^\((.+)\)\s+(.+)$", rest)
        if not match:
            match = re.match(r"^(['\"])(.*?)\1\s+(.+)$", rest)
        if not match:
            match = re.match(r"^(\S+)\s+(.+)$", rest)
        if not match:
            return None
        value = match.group(1) if match.re is not None else ""
        replacement = match.group(2)
        if match.re.groups >= 3:
            value = match.group(2)
            replacement = match.group(3)
        value = value.strip()
        replacement = replacement.strip()
        if not value or not replacement:
            return None
        return SubscriptionRule(action=action, value=value, replacement=replacement)
    value = parts[1]
    replacement = parts[2] if len(parts) > 2 else ""
    return SubscriptionRule(action=action, value=value, replacement=replacement)


def _format_real_report(results: list[ProbeResult], ok: list[ProbeResult], failed: list[ProbeResult]) -> str:
    """真实延迟报告（国内目标）：按端到端延迟升序，带分档色标。"""
    ranked = sorted(ok, key=lambda r: r.latency_ms or 0)
    display_ok = ranked[:10]
    display_failed = failed[:5]
    lines = [
        f"📶 <b>真实延迟测试</b> · 可达 {len(ok)} / 失败 {len(failed)}",
        (f"<i>共测 {len(results)} 个节点：经 mihomo 访问国际连通性端点"
         "（gstatic generate_204，不通时回退国内端点），每节点采样 3 次取最小值。"
         "这测的是「用这条线路访问境外」的体感，不是访问国内站点的耗时。</i>"),
        SOURCE_LINE.get(str(REAL_SOURCE or ""), SOURCE_LINE["vps"]),
        "",
    ]
    for result in display_ok:
        lines.append(
            f"{latency_grade(result.latency_ms)} {result.latency_ms:>6.0f} ms · "
            f"{html.escape(result.node_type[:10])} · "
            f"{html.escape(result.node_name[:18])}"
        )
    for result in display_failed:
        lines.append(
            f"🔴   失败 · {html.escape(result.node_type[:10])} · "
            f"{html.escape(result.node_name[:18])} "
            f"({html.escape(short_error(result.error, 26))})"
        )
    values = sorted(float(r.latency_ms) for r in ranked if r.latency_ms)
    if values:
        mid = values[len(values) // 2] if len(values) % 2 else (
            values[len(values) // 2 - 1] + values[len(values) // 2]) / 2
        lines.append("")
        lines.append(
            f"<i>最低 {fmt_latency(values[0])} ｜ 中位 {fmt_latency(mid)} ｜ "
            f"{len(values)} 个节点测得延迟</i>"
        )
    return "\n".join(lines)


def latency_summary_line(results: list[ProbeResult], label: str = "最低延迟") -> str:
    """给「更新订阅」这类流程用的一行延迟小结；没测到就返回空串。"""
    ranked = sorted(
        (r for r in results if r.ok and r.latency_ms),
        key=lambda r: r.latency_ms or 0,
    )
    if not ranked:
        return ""
    best = ranked[0]
    return (
        f"📶 {label}：{html.escape(best.node_name[:24])} "
        f"{fmt_latency(best.latency_ms)}"
    )


# 2026-12-02：真实延迟报告必须写清「从哪个出口测的」。
# 手机执行器在线 → 手机移动网络；离线 → VPS(洛杉矶) 兜底，两者同一节点的数字
# 能差 3~5 倍。不标来源时，用户只会觉得「延迟测试根本不准」。
REAL_SOURCE: str = "vps"
SOURCE_LINE: dict[str, str] = {
    "phone": "✅ <i>出口：你的手机移动网络（本机真实出网）</i>",
    "vps": ("⚠️ <i>出口：VPS（洛杉矶）—— 只反映服务器出口，"
            "不代表你手机网络的连通性（手机执行器离线时的兜底）。</i>"),
}


def format_probe_report(results: list[ProbeResult], mode: str = "tcp") -> str:
    if not results:
        return "没有可测试的节点。"
    ok = [result for result in results if result.ok]
    failed = [result for result in results if not result.ok]
    if mode in ("real", "speed"):
        return _format_real_report(results, ok, failed)
    # 手机一屏放得下 10 活 + 5 死，再多就得滑动，体验差
    display_ok = sorted(ok, key=lambda item: item.latency_ms or 0)[:10]
    display_failed = failed[:5]
    lines = [
        f"📶 <b>延迟测试</b> — 成功 {len(ok)} / 失败 {len(failed)}",
        (f"<i>共测试 {len(results)} 个节点，TCP 连接耗时按升序展示"
         "（未做真实出网验证，仅供连通性参考）。</i>"),
        "",
    ]
    for result in display_ok:
        lines.append(
            f"🟢 {result.latency_ms:>6.1f} ms · "
            f"{html.escape(result.node_type[:10])} · "
            f"{html.escape(result.node_name[:18])}"
        )
    for result in display_failed:
        lines.append(
            f"🔴    失败 · {html.escape(result.node_type[:10])} · "
            f"{html.escape(result.node_name[:18])} "
            f"({html.escape(short_error(result.error, 18))})"
        )
    omitted = len(results) - len(display_ok) - len(display_failed)
    if omitted > 0:
        lines.append(f"<i>另有 {omitted} 个结果未展开。</i>")
    return "\n".join(lines)
