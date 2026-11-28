"""真实网速测试（国内测速源）：mihomo 逐节点开 SOCKS 监听，curl 经代理从国内镜像
分段下载固定长度的数据，量出**到国内方向的下行带宽**与首字节延迟。

为什么不用 gstatic/generate_204：那个只测 TTFB，节点被限速到 100 KB/s 也会显示
一个漂亮的延迟数字。用户要的是「这条节点在国内能跑多快」，所以必须真下载数据。
测速源选国内公共镜像（阿里云 / 华为云 / 清华 / 北外 / 南大），都支持 Range 分段，
只拉前 8 MiB，既能测出速率，又不至于把机场的日流量配额烧掉。

为什么不用 speedtest-cli / librespeed：那些需要额外进程与 JSON 协议握手，一次只能
测一个节点；这里要在一批节点上并发量，直接 curl 分段下载最省事也最稳。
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

# 国内测速源候选（按优先级）。全部实测支持 Range：只有 206 + 分段长度才用作测速，
# 拿到 200 全量响应说明服务端忽略了 Range，会白跑几十 MB，直接判为不可用换下一个。
DEFAULT_SPEED_URLS = (
    "https://mirrors.aliyun.com/ubuntu/ls-lR.gz",
    "https://mirrors.huaweicloud.com/ubuntu/ls-lR.gz",
    "https://mirrors.tuna.tsinghua.edu.cn/ubuntu/ls-lR.gz",
    "https://mirrors.bfsu.edu.cn/ubuntu/ls-lR.gz",
    "https://mirrors.nju.edu.cn/ubuntu/ls-lR.gz",
)


def speed_urls() -> tuple[str, ...]:
    """测速源列表：SPEED_DOMESTIC_URLS（逗号分隔）> SPEED_REAL_URL > 内置国内镜像。"""
    raw = (os.getenv("SPEED_DOMESTIC_URLS") or "").strip()
    if raw:
        urls = tuple(part.strip() for part in raw.split(",") if part.strip())
        if urls:
            return urls
    single = (os.getenv("SPEED_REAL_URL") or "").strip()
    if single:
        return (single,)
    return DEFAULT_SPEED_URLS


# 单节点下载采样长度：8 MiB 足够把 1 Gbps 链路在 100 ms 内打满，也不至于烧穿机场配额
SPEED_BYTES = int(os.getenv("SPEED_SAMPLE_BYTES", str(8 * 1024 * 1024)))
# 单节点超时：慢节点靠 --speed-limit 提前收敛，这里只是兜底
SPEED_MAX_TIME = float(os.getenv("SPEED_MAX_TIME", "12"))
# 低于这个字节数不足以算作有效样本（多半是错误页 / 限流 / 断流）
SPEED_MIN_BYTES = int(os.getenv("SPEED_MIN_BYTES", str(256 * 1024)))
# 并发路数：共享同一条 VPS 出口带宽，并发越高单节点数值越低，6 路是可读性与耗时的折中
SPEED_BATCH = int(os.getenv("SPEED_BATCH", "6"))
# 单个节点最多试几个测速源
URL_FALLBACKS = int(os.getenv("SPEED_URL_FALLBACKS", "2"))
PORT_BASE = int(os.getenv("SPEED_REAL_PORT_BASE", "38000"))

# 兼容旧名（外部调用与测试仍在用 BATCH / TIMEOUT / TEST_URL）
BATCH = SPEED_BATCH
TIMEOUT = SPEED_MAX_TIME
TEST_URL = speed_urls()[0]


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


# curl -w 输出字段顺序：状态码 首字节耗时 总耗时 下载速率(B/s) 下载字节数
_CURL_FMT = "%{http_code} %{time_starttransfer} %{time_total} %{speed_download} %{size_download}"


def _parse_curl_sample(text: str) -> dict[str, Any]:
    """把 curl -w 的输出解析成样本字典；解析不出就返回全 0（调用方按失败处理）。"""
    sample: dict[str, Any] = {
        "code": 0, "ttfb": 0.0, "total": 0.0, "bps": 0.0, "size": 0,
    }
    parts = [p for p in str(text or "").strip().split() if p]
    if len(parts) < 5:
        return sample
    tail = parts[-5:]
    try:
        sample["code"] = int(float(tail[0]))
        sample["ttfb"] = float(tail[1])
        sample["total"] = float(tail[2])
        sample["bps"] = float(tail[3])
        sample["size"] = int(float(tail[4]))
    except (TypeError, ValueError):
        return sample
    return sample


def _judge_sample(sample: dict[str, Any], rc: int, timeout: float) -> tuple[bool, str]:
    """判定一个 curl 样本：只有 206 + 足够字节才算测得速率。

    rc=28（超时）不直接判死：慢节点在 --max-time 前已经下载了几 MB，
    这段数据本身就是有效速率样本，照常采用，只是标注「慢」。
    """
    code = int(sample.get("code") or 0)
    size = int(sample.get("size") or 0)
    bps = float(sample.get("bps") or 0)
    if code == 200:
        return False, "测速源忽略 Range（不用于测速）"
    if code not in (200, 206):
        if code:
            return False, f"HTTP {code}"
        if rc == 28:
            return False, "连接超时"
        return False, "无响应"
    if size < SPEED_MIN_BYTES:
        if rc == 28:
            return False, "速度过低/中断"
        return False, f"样本过小({size}B)"
    if bps <= 0:
        return False, "速率解析失败"
    return True, ""


async def _curl_speed(port: int, url: str, timeout: float) -> tuple[dict[str, Any], int, str]:
    """经 socks 端口下载 SPEED_BYTES 字节，返回 (样本, curl 返回码, 错误)。"""
    cmd = [
        "curl", "-sS", "-o", os.devnull,
        "--socks5-hostname", f"127.0.0.1:{port}",
        "-r", f"0-{SPEED_BYTES - 1}",
        "--max-time", f"{timeout:g}",
        # 低于 1 KB/s 持续 4 秒就掐断，别让一条死节点占满整批时间
        "--speed-limit", "1024", "--speed-time", "4",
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
        out, err = await asyncio.wait_for(proc.communicate(), timeout + 4)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return {}, -1, "curl 未按时退出"
    sample = _parse_curl_sample((out or b"").decode("utf-8", "ignore"))
    rc = int(proc.returncode or 0)
    ok, why = _judge_sample(sample, rc, timeout)
    if not ok and rc and not sample.get("code"):
        tail = (err or b"").decode("utf-8", "ignore").strip().splitlines()
        if tail:
            why = f"{why}: {tail[-1][:60]}"
    return sample, rc, "" if ok else why


async def _probe_node(port: int, timeout: float) -> tuple[bool, float | None, float | None, int, str, str]:
    """按候选顺序试国内测速源，返回 (ok, 延迟ms, 速率B/s, 字节数, 错误, 命中URL)。"""
    last_error = "测速源不可用"
    used_url = ""
    for url in speed_urls()[: max(1, URL_FALLBACKS)]:
        sample, rc, why = await _curl_speed(port, url, timeout)
        if not why:
            used_url = url
            return (
                True,
                round(float(sample["ttfb"]) * 1000, 1) if sample.get("ttfb") else None,
                round(float(sample["bps"]), 1),
                int(sample.get("size") or 0),
                "",
                used_url,
            )
        last_error = why
        used_url = url
    return False, None, None, 0, last_error, used_url


async def _probe_batch(nodes: list[dict[str, Any]], timeout: float) -> list[ProbeResult]:
    proxies = _clash_proxies(nodes)
    if not proxies:
        return [
            ProbeResult(n.get("name") or "?", n.get("type") or "", str(n.get("server") or ""),
                        int(n.get("port") or 0), False, None, "节点无法转成 Clash 格式")
            for n in nodes
        ]

    dirpath = tempfile.mkdtemp(prefix="spd-")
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

        samples = await asyncio.gather(*[_probe_node(p, timeout) for _n, p in ports])
        by_name = {name: sample for (name, _p), sample in zip(ports, samples)}
        out: list[ProbeResult] = []
        for p in proxies:
            ok, ms, bps, nbytes, err, url = by_name.get(
                str(p["name"]), (False, None, None, 0, "未测到", "")
            )
            out.append(ProbeResult(
                str(p["name"]), str(p.get("type") or ""), str(p.get("server") or ""),
                int(p.get("port") or 0), ok, ms, err,
                down_bps=bps, bytes_down=nbytes, speed_url=url,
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


async def speed_probe(
    nodes: list[dict[str, Any]],
    timeout: float = SPEED_MAX_TIME,
    batch: int | None = None,
) -> list[ProbeResult]:
    """逐批跑真实测速；返回顺序与传入 nodes 基本一致（按节点名对齐）。"""
    if not nodes:
        return []
    size = max(1, int(batch or SPEED_BATCH))
    results: list[ProbeResult] = []
    for start in range(0, len(nodes), size):
        chunk = nodes[start:start + size]
        try:
            results.extend(await _probe_batch(chunk, timeout))
        except Exception:  # noqa: BLE001
            results.extend(
                ProbeResult(n.get("name") or "?", n.get("type") or "", str(n.get("server") or ""),
                            int(n.get("port") or 0), False, None, "内核不可用")
                for n in chunk
            )
    # 补上被 to_clash 过滤掉的节点（畸形/占位），避免报告丢节点
    seen = {r.node_name for r in results}
    for n in nodes:
        name = str(n.get("name") or "?")
        if name not in seen:
            results.append(ProbeResult(name, str(n.get("type") or ""), str(n.get("server") or ""),
                                       int(n.get("port") or 0), False, None, "格式不支持"))
    return results


# 兼容旧调用名：外部（bot 的 run_latency_test、e2e 脚本）仍然按 real_probe 调
async def real_probe(nodes: list[dict[str, Any]], timeout: float = SPEED_MAX_TIME) -> list[ProbeResult]:
    return await speed_probe(nodes, timeout=timeout)
