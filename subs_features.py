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
    # 真实测速（国内源）才有：下行字节/秒、采样字节数、命中的测速源
    down_bps: float | None = None
    bytes_down: int = 0
    speed_url: str = ""

    @property
    def mb_per_s(self) -> float | None:
        """下行速率（MB/s），未测速时返回 None。"""
        if not self.down_bps:
            return None
        return round(float(self.down_bps) / (1024 * 1024), 2)

    @property
    def mbps(self) -> float | None:
        """下行带宽（Mbps）。"""
        if not self.down_bps:
            return None
        return round(float(self.down_bps) * 8 / 1_000_000, 1)


def fmt_speed(bps: float | None) -> str:
    """速率人话：< 1 MB/s 用 KB/s，避免满屏 0.0 MB/s。"""
    if not bps or bps <= 0:
        return "—"
    if bps < 1024 * 1024:
        return f"{bps / 1024:.0f} KB/s"
    return f"{bps / (1024 * 1024):.2f} MB/s"


def speed_grade(bps: float | None) -> str:
    """速率分档：>= 8 MB/s 算好，>= 2 MB/s 可用，其余偏慢。"""
    if not bps or bps <= 0:
        return "🔴"
    if bps >= 8 * 1024 * 1024:
        return "🟢"
    if bps >= 2 * 1024 * 1024:
        return "🟡"
    return "🟠"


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


def _format_speed_report(results: list[ProbeResult], ok: list[ProbeResult], failed: list[ProbeResult]) -> str:
    """真实网速报告：按下行速率降序，带延迟与分档色标。"""
    ranked = sorted(ok, key=lambda r: r.down_bps or 0, reverse=True)
    display_ok = ranked[:10]
    display_failed = failed[:5]
    lines = [
        f"🚀 <b>真实网速测试（国内源）</b> — 成功 {len(ok)} / 失败 {len(failed)}",
        (f"<i>共测 {len(results)} 个节点：经 mihomo 真实下载国内镜像样本，"
         "按下行速率降序；并发共享服务器出口带宽，数值偏保守。</i>"),
        "",
    ]
    for result in display_ok:
        # 这里的 ms 是「首字节到达时间」（curl time_starttransfer），不是下载耗时，
        # 所以显式写「首字节」，避免被当成速率读数或 RTT。
        latency = (
            f"首字节 {result.latency_ms:.0f} ms" if result.latency_ms else "首字节   —"
        )
        lines.append(
            f"{speed_grade(result.down_bps)} {fmt_speed(result.down_bps):>10} · "
            f"{latency} · "
            f"{html.escape(result.node_type[:10])} · "
            f"{html.escape(result.node_name[:18])}"
        )
    for result in display_failed:
        lines.append(
            f"🔴     {'失败':>10} · {html.escape(result.node_type[:10])} · "
            f"{html.escape(result.node_name[:18])} "
            f"({html.escape(result.error[:16])})"
        )
    speeds = sorted(float(r.down_bps) for r in ranked if r.down_bps)
    if speeds:
        mid = speeds[len(speeds) // 2] if len(speeds) % 2 else (
            speeds[len(speeds) // 2 - 1] + speeds[len(speeds) // 2]) / 2
        lines.append("")
        lines.append(
            f"<i>最快 {fmt_speed(speeds[-1])} ｜ 中位 {fmt_speed(mid)} ｜ "
            f"{len(speeds)} 个节点测到有效速率</i>"
        )
    return "\n".join(lines)


def speed_summary_line(results: list[ProbeResult], label: str = "最快节点") -> str:
    """给「更新订阅」这类流程用的一行速率小结；没测到就返回空串。"""
    ranked = sorted(
        (r for r in results if r.ok and r.down_bps),
        key=lambda r: r.down_bps or 0,
        reverse=True,
    )
    if not ranked:
        return ""
    best = ranked[0]
    latency = f" · {best.latency_ms:.0f} ms" if best.latency_ms else ""
    return (
        f"🚀 {label}：{html.escape(best.node_name[:24])} "
        f"{fmt_speed(best.down_bps)}{latency}"
    )


def format_probe_report(results: list[ProbeResult], mode: str = "tcp") -> str:
    if not results:
        return "没有可测试的节点。"
    ok = [result for result in results if result.ok]
    failed = [result for result in results if not result.ok]
    if mode == "speed":
        return _format_speed_report(results, ok, failed)
    # 手机一屏放得下 10 活 + 5 死，再多就得滑动，体验差
    display_ok = sorted(ok, key=lambda item: item.latency_ms or 0)[:10]
    display_failed = failed[:5]
    lines = [
        f"📶 <b>{'真实网速测试' if mode == 'real' else '延迟测试'}</b> — 成功 {len(ok)} / 失败 {len(failed)}",
        (f"<i>共测试 {len(results)} 个节点，"
         + ("经 mihomo 代理真实出网（HTTP 204 才计活），按端到端耗时升序。"
            if mode == "real" else "TCP 连接耗时按升序展示（未做真实出网验证）。")
         + "</i>"),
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
            f"({html.escape(result.error[:12])})"
        )
    omitted = len(results) - len(display_ok) - len(display_failed)
    if omitted > 0:
        lines.append(f"<i>另有 {omitted} 个结果未展开。</i>")
    return "\n".join(lines)
