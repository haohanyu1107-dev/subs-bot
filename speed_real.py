"""真实延迟测试（国内目标）：mihomo 逐节点开 SOCKS 监听，curl 经代理访问**国内**
连通性探测端点，取首字节耗时当作该节点的真实网络延迟（ms）。

为什么用国内目标：以前打的是 gstatic/generate_204，那是走国际出口绕一圈才回来的
数字，跟用户在国内刷网页、看视频的实际体感不是一回事——节点国际出口好、国内
落地差的时候，gstatic 显示 80 ms，用户打开国内视频依旧转圈。这里换成国内三家
厂商的 generate_204（小米 / 华为 / vivo）+ 阿里云镜像，测的是「从这条节点出去，
到国内服务端要多久」。

为什么取首字节（TTFB）而不是 TCP 握手：用户感知的是「点一下多久有反应」，
generate_204 的响应体是空的，TTFB ≈ 一次完整 HTTP 往返，最贴近体感；TCP 握手
只算到 syn-ack，遇到 TLS 握手慢、被 QoS 限速的节点会给出假乐观的值。

为什么每个节点采 3 次取最小值：单次采样会被瞬时抖动、拥塞、测速端点排队污染，
最小值代表「这条线路正常情况下能做到多少」，这也是各家客户端延迟测试的惯例
（v2rayN / Clash Verge 都是多次取最小）。采样全部失败才算这条节点不可用。
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import shutil
import socket
import tempfile
from typing import Any

import yaml

from subs_features import ProbeResult
from convert import to_clash, ss2022_key_error

MIHOMO = os.getenv("MIHOMO_BIN", "/opt/mihomo-core/mihomo")

# 国内探测目标（按优先级）。前三个是国内厂商的 generate_204：响应体为空、只回状态行，
# TTFB 就是纯粹的网络往返；阿里云镜像作为兜底（206 分段，取前 1 KiB 即断）。
DEFAULT_LATENCY_URLS = (
    "http://wifi.vivo.com.cn/generate_204",
    "http://connect.rom.miui.com/generate_204",
    "http://connectivitycheck.platform.hicloud.com/generate_204",
    "https://mirrors.aliyun.com/ubuntu/ls-lR.gz",
)


def latency_urls() -> tuple[str, ...]:
    """探测目标列表：LATENCY_URLS（逗号分隔）> SPEED_DOMESTIC_URLS > SPEED_REAL_URL > 内置。"""
    for env in ("LATENCY_URLS", "SPEED_DOMESTIC_URLS"):
        raw = (os.getenv(env) or "").strip()
        if raw:
            urls = tuple(part.strip() for part in raw.split(",") if part.strip())
            if urls:
                return urls
    single = (os.getenv("SPEED_REAL_URL") or "").strip()
    if single:
        return (single,)
    return DEFAULT_LATENCY_URLS


# 每个节点采样次数（取最小值）
LAT_SAMPLES = max(1, int(os.getenv("LATENCY_SAMPLES", "3")))
# 单次请求超时：204 端点正常几十毫秒，超过这个数基本可以判死
LAT_MAX_TIME = float(os.getenv("LATENCY_MAX_TIME", "6"))
# 并发路数：204 端点几乎不耗流量，可以比测带宽时开得更大
LAT_BATCH = max(1, int(os.getenv("LATENCY_BATCH", "8")))
# 单节点最多试几个目标
LAT_URL_FALLBACKS = max(1, int(os.getenv("LATENCY_URL_FALLBACKS", "2")))
PORT_BASE = int(os.getenv("SPEED_REAL_PORT_BASE", "38000"))

# 兼容旧名（外部调用与历史脚本仍在用 BATCH / TIMEOUT / TEST_URL / SPEED_*）
BATCH = LAT_BATCH
TIMEOUT = LAT_MAX_TIME
TEST_URL = latency_urls()[0]
SPEED_MAX_TIME = LAT_MAX_TIME
SPEED_BATCH = LAT_BATCH


def available() -> bool:
    return bool(MIHOMO) and os.path.exists(MIHOMO) and shutil.which("curl") is not None


def _clash_proxies(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """用现成的 to_clash 生成标准 Clash 代理字典（去重/清洗都由它负责）。"""
    try:
        doc = yaml.safe_load(to_clash(nodes)) or {}
    except Exception:
        return []
    proxies = doc.get("proxies") or []
    out = []
    for p in proxies:
        if not isinstance(p, dict) or not p.get("name"):
            continue
        if ss2022_key_error(p):
            continue
        out.append(p)
    return out


def _port_free(port: int) -> bool:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _pick_port_base(count: int) -> int:
    """挑一段真正空闲的端口基址。

    2026-11-22 定位的串扰 bug：端口基址固定 38000 时，上一批 mihomo 未退干净、
    或并发多实例抢同一段端口，新实例 bind 失败而 _wait_port 却连到旧实例的监听，
    整批结果按旧节点错位（实测同一批 34 节点先报 34 可用、后报 0 可用）。
    """
    fallback = PORT_BASE + random.randrange(0, 400) * 64
    for _ in range(24):
        base = PORT_BASE + random.randrange(0, 400) * 64
        if all(_port_free(base + i) for i in range(count)):
            return base
    return fallback


def _write_config(dirpath: str, proxies: list[dict[str, Any]], port_base: int = PORT_BASE) -> tuple[str, list[tuple[str, int]]]:
    listeners = []
    ports = []
    for i, p in enumerate(proxies):
        port = port_base + i
        listeners.append(
            f"  - {{name: probe{i}, type: socks, listen: 127.0.0.1, port: {port}, proxy: {json.dumps(str(p['name']), ensure_ascii=False)}}}"
        )
        ports.append((str(p["name"]), port))

    body = {
        "mode": "global",
        "log-level": "silent",
        "allow-lan": False,
        "proxies": proxies,
    }
    text = yaml.safe_dump(body, allow_unicode=True, sort_keys=False)
    text += "\nlisteners:\n" + "\n".join(listeners) + "\n"
    text += "rules:\n  - MATCH,DIRECT\n"
    cfg = os.path.join(dirpath, "probe.yaml")
    with open(cfg, "w", encoding="utf-8") as fh:
        fh.write(text)
    return cfg, ports


async def _wait_port(port: int, deadline: float) -> bool:
    while asyncio.get_event_loop().time() < deadline:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port), timeout=0.4
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except Exception:
            await asyncio.sleep(0.12)
    return False


# curl -w 输出字段顺序：状态码 首字节耗时 总耗时 收到字节数
_CURL_FMT = "%{http_code} %{time_starttransfer} %{time_total} %{size_download}"


def _parse_curl_sample(text: str) -> dict[str, Any]:
    """把 curl -w 的输出解析成样本字典；解析不出就返回全 0（调用方按失败处理）。"""
    sample: dict[str, Any] = {"code": 0, "ttfb": 0.0, "total": 0.0, "size": 0}
    parts = [p for p in str(text or "").strip().split() if p]
    if len(parts) < 4:
        return sample
    tail = parts[-4:]
    try:
        sample["code"] = int(float(tail[0]))
        sample["ttfb"] = float(tail[1])
        sample["total"] = float(tail[2])
        sample["size"] = int(float(tail[3]))
    except (TypeError, ValueError):
        return sample
    return sample


def _judge_sample(sample: dict[str, Any], rc: int) -> tuple[bool, str]:
    """判定一个 curl 样本是否算测到延迟：204/200/206 且首字节耗时 > 0。"""
    code = int(sample.get("code") or 0)
    ttfb = float(sample.get("ttfb") or 0)
    if code in (200, 204, 206):
        if ttfb <= 0:
            return False, "首字节耗时解析失败"
        return True, ""
    if code:
        return False, f"HTTP {code}"
    if rc == 28:
        return False, "连接超时"
    if rc == 6:
        return False, "域名解析失败"
    if rc == 7:
        return False, "连接被拒绝"
    if rc == 35:
        return False, "TLS 握手失败"
    if rc == 52:
        return False, "服务端空响应"
    return False, "无响应"


async def _curl_latency(port: int, url: str, timeout: float) -> tuple[dict[str, Any], int, str]:
    """经 socks 端口请求一次探测目标，返回 (样本, curl 返回码, 错误)。"""
    cmd = [
        "curl", "-sS", "-o", os.devnull,
        "--socks5-hostname", f"127.0.0.1:{port}",
        # 只要前 1 KiB：204 端点本身无响应体，镜像源也不会把整包拉下来
        "-r", "0-1023",
        "--max-time", f"{timeout:g}",
        "-w", _CURL_FMT,
        url,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except Exception as exc:  # noqa: BLE001
        return {}, -1, f"curl 启动失败: {exc}"
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout + 3)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return {}, -1, "curl 未按时退出"
    sample = _parse_curl_sample((out or b"").decode("utf-8", "ignore"))
    rc = int(proc.returncode or 0)
    ok, why = _judge_sample(sample, rc)
    if not ok and rc and not sample.get("code"):
        # 已按返回码给出人话时不再追加 curl 原文：
        # "服务端空响应: curl: (52) Empty reply from server" 只会让报告行被截断成半句
        if rc not in (6, 7, 28, 35, 52):
            tail = (err or b"").decode("utf-8", "ignore").strip().splitlines()
            if tail:
                why = f"{why}: {tail[-1][:60]}"
    return sample, rc, "" if ok else why


async def _measure_node(port: int, timeout: float, samples: int = LAT_SAMPLES) -> tuple[bool, float | None, str, str]:
    """对一个节点采样，返回 (ok, 延迟ms, 错误, 命中目标)。

    先按候选顺序找到一个能通的目标，然后固定用它采 `samples` 次取最小值——
    换目标会让多次采样不可比（不同目标的路由、CDN 节点都不一样）。
    """
    last_error = "探测目标不可用"
    url = ""
    for candidate in latency_urls()[:LAT_URL_FALLBACKS]:
        url = candidate
        sample, _rc, why = await _curl_latency(port, candidate, timeout)
        if why:
            last_error = why
            continue
        best = float(sample["ttfb"]) * 1000.0
        for _ in range(max(0, samples - 1)):
            more, _rc2, why2 = await _curl_latency(port, candidate, timeout)
            if why2:
                continue
            best = min(best, float(more["ttfb"]) * 1000.0)
        return True, round(best, 1), "", url
    return False, None, last_error, url


async def _probe_batch(nodes: list[dict[str, Any]], timeout: float, samples: int = LAT_SAMPLES) -> list[ProbeResult]:
    proxies = _clash_proxies(nodes)
    if not proxies:
        return [
            ProbeResult(n.get("name") or "?", n.get("type") or "", str(n.get("server") or ""),
                        int(n.get("port") or 0), False, None, "节点无法转成 Clash 格式")
            for n in nodes
        ]

    dirpath = tempfile.mkdtemp(prefix="lat-")
    proc = None
    try:
        cfg, ports = _write_config(dirpath, proxies, _pick_port_base(len(proxies)))
        proc = await asyncio.create_subprocess_exec(
            MIHOMO, "-d", dirpath, "-f", cfg,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        loop = asyncio.get_event_loop()
        ready = await asyncio.gather(*[_wait_port(p, loop.time() + 8) for _n, p in ports])
        if not any(ready):
            # 内核起不来（配置被拒/端口占用）：整批标记失败，调用方会回退 TCP
            raise RuntimeError("mihomo 内核未能启动")

        measured = await asyncio.gather(*[_measure_node(p, timeout, samples) for _n, p in ports])
        by_name = {name: m for (name, _p), m in zip(ports, measured)}
        out: list[ProbeResult] = []
        for p in proxies:
            ok, ms, err, _url = by_name.get(str(p["name"]), (False, None, "未测到", ""))
            out.append(ProbeResult(
                str(p["name"]), str(p.get("type") or ""), str(p.get("server") or ""),
                int(p.get("port") or 0), ok, ms, err,
            ))
        return out
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), 6)
            except Exception:
                pass
        shutil.rmtree(dirpath, ignore_errors=True)


def _failed(node: dict[str, Any], exc: BaseException) -> ProbeResult:
    """把一个节点的失败原因写成「配置问题: …」，与「连不上」区分开。"""
    detail = " ".join(str(exc).split())[:80] or exc.__class__.__name__
    return ProbeResult(
        str(node.get("name") or "?"), str(node.get("type") or ""),
        str(node.get("server") or ""), int(node.get("port") or 0), False, None, f"配置问题: {detail}",
    )


async def latency_probe(
    nodes: list[dict[str, Any]],
    timeout: float = LAT_MAX_TIME,
    batch: int | None = None,
    samples: int | None = None,
) -> list[ProbeResult]:
    """逐批跑真实延迟测试；返回顺序与传入 nodes 基本一致（按节点名对齐）。"""
    if not nodes:
        return []
    size = max(1, int(batch or LAT_BATCH))
    count = max(1, int(samples or LAT_SAMPLES))
    results: list[ProbeResult] = []
    for start in range(0, len(nodes), size):
        chunk = nodes[start:start + size]
        try:
            results.extend(await _probe_batch(chunk, timeout, count))
        except Exception as exc:  # noqa: BLE001
            # 一条坏节点（公告/占位/畸形）会让 mihomo 拒绝整份配置。
            # 所以整批失败后必须逐个重试，把坏节点钉成「配置问题」，别把同批的好节点一起判死。
            # 现场案例：订阅首条是「剩余流量：987.15 GB」，整批 4 个节点全被标「内核不可用」。
            if len(chunk) > 1:
                for node in chunk:
                    try:
                        results.extend(await _probe_batch([node], timeout, count))
                    except Exception as exc2:  # noqa: BLE001
                        results.append(_failed(node, exc2))
                continue
            results.append(_failed(chunk[0], exc))
    # 补上被 to_clash 过滤掉的节点（畸形/占位），避免报告丢节点
    seen = {r.node_name for r in results}
    for n in nodes:
        name = str(n.get("name") or "?")
        if name not in seen:
            results.append(ProbeResult(name, str(n.get("type") or ""), str(n.get("server") or ""),
                                       int(n.get("port") or 0), False, None, "格式不支持"))
    return results


# 兼容旧调用名：bot 的 run_latency_test、历史脚本按 real_probe / speed_probe 调
async def real_probe(nodes: list[dict[str, Any]], timeout: float = LAT_MAX_TIME, **kw: Any) -> list[ProbeResult]:
    return await latency_probe(nodes, timeout=timeout, **kw)


async def speed_probe(nodes: list[dict[str, Any]], timeout: float = LAT_MAX_TIME, batch: int | None = None) -> list[ProbeResult]:
    return await latency_probe(nodes, timeout=timeout, batch=batch)
