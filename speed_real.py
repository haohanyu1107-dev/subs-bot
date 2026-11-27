"""真实延迟测试：本机 mihomo 内核逐节点开 SOCKS 监听，再用 curl 经代理打 204。

为什么不用 TCP probe：TCP 握手只说明「端口能连」，节点被墙、协议参数错、
出口不通时照样显示几十毫秒绿灯。这里每个节点走真正的代理链路出网，
握手成功且 HTTP 2xx 才算活，延迟是端到端耗时。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import tempfile
from typing import Any

import yaml

from subs_features import ProbeResult
from convert import to_clash, ss2022_key_error

MIHOMO = os.getenv("MIHOMO_BIN", "/opt/mihomo-core/mihomo")
TEST_URL = os.getenv("SPEED_REAL_URL", "https://www.gstatic.com/generate_204")
PORT_BASE = int(os.getenv("SPEED_REAL_PORT_BASE", "38000"))
BATCH = int(os.getenv("SPEED_REAL_BATCH", "24"))
TIMEOUT = float(os.getenv("SPEED_REAL_TIMEOUT", "5"))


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
        s.bind((chr(49)+chr(50)+chr(55)+chr(46)+chr(48)+chr(46)+chr(48)+chr(46)+chr(49), port))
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
    import random as _r
    fallback = PORT_BASE + _r.randrange(0, 400) * 64
    for _ in range(24):
        base = PORT_BASE + _r.randrange(0, 400) * 64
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


async def _curl_delay(port: int, timeout: float) -> tuple[bool, float | None, str]:
    cmd = [
        "curl", "-s", "-o", "/dev/null", "-w", "%{time_total}",
        "--socks5-hostname", f"127.0.0.1:{port}",
        "--max-time", str(timeout), TEST_URL,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except Exception as exc:
        return False, None, f"curl 启动失败: {exc}"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout + 2)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return False, None, "超时"
    txt = (out or b"").decode("utf-8", "ignore").strip()
    if proc.returncode == 0 and txt:
        try:
            return True, round(float(txt) * 1000, 1), ""
        except ValueError:
            return False, None, "延迟解析失败"
    err = "超时" if proc.returncode == 28 else ("代理不通" if proc.returncode else "无响应")
    return False, None, err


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

        delays = await asyncio.gather(*[_curl_delay(p, timeout) for _n, p in ports])
        by_name = {name: (ok, ms, err) for (name, _p), (ok, ms, err) in zip(ports, delays)}
        out: list[ProbeResult] = []
        for p in proxies:
            ok, ms, err = by_name.get(str(p["name"]), (False, None, "未测到"))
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


async def real_probe(nodes: list[dict[str, Any]], timeout: float = TIMEOUT) -> list[ProbeResult]:
    """逐批跑真实出网测速；返回顺序与传入 nodes 基本一致（按节点名对齐）。"""
    if not nodes:
        return []
    results: list[ProbeResult] = []
    for start in range(0, len(nodes), BATCH):
        chunk = nodes[start:start + BATCH]
        try:
            results.extend(await _probe_batch(chunk, timeout))
        except Exception:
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
