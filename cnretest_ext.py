"""中国侧复测（cn-retest）：把探针/测速节点投递到手机侧队列实测。

背景：VPS(LA) 测速对国内可用性无预测力（实测 LA 59.5% vs 手机侧 20%，
79/200 单向偏差）。本模块把节点投递到 /opt/cn-retest 队列，由手机侧
执行器（移动网络出口）跑同款 mihomo 真测速后回传。

与 Node bot 共享同一队列协议：
  job = {bot:'py', chat_id, message_id, title, code, proxies:[share link...]}
  结果 = {id, ok, alive, dead, results:[{name,delay,server,port}], error}
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from typing import Any


CN_CTL = "/opt/cn-retest/ctl.py"
CN_QUEUE_TTL = 24 * 3600
PROBE_PREFIX = "cnprobe:"

_running: set[str] = set()
# 执行器实测到的真实出网位置（国家/城市/运营商/IP），由 latency_probe 填充，
# bot 侧拼报告时用它替换「你的手机移动网络」这句可能不成立的描述。
LAST_EXIT: dict[str, Any] = {}



def _key(chat_id: int, sub_id: int) -> str:
    return f"{PROBE_PREFIX}{chat_id}:{sub_id}"


async def _exec(argv: list[str], timeout: float = 20.0) -> tuple[bool, str]:
    """2026-11-27：原来用 create_subprocess_shell 拼字符串，job_id 来自队列
    输出（外部数据），被拼进 shell 就是命令注入。改成 argv 直接执行。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
        if proc.returncode == 0:
            return True, out.decode(errors="replace")
        return False, (err.decode(errors="replace") or out.decode(errors="replace"))
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def build_proxies(nodes: list[dict[str, Any]]) -> list[str]:
    """把节点转成 Clash YAML 块列表（手机侧 mihomo 直接吃）。

    ⚠️ 不能用 share 链接：executor 是 mihomo 内核，只接受 YAML proxy 条目。
    与 to_clash 同源的字段清洗（去 share/raw 键、去空值），每节点一个 YAML 块。

    2026-11-29：加单节点隔离。任何一条坏配置（如 REALITY short-id 非十六进制）
    会让手机侧 mihomo 整份配置拒绝加载 → 整批测不出结果。这里逐节点做一次
    字段体检，坏的直接剔除，并把精简后的 name 保证与入参顺序对齐。
    """
    import yaml
    out = []
    for n in nodes:
        try:
            item = {k: v for k, v in n.items()
                    if k not in ("share", "raw") and v not in ("", None)}
            if not item.get("name"):
                continue
            if item.get("type") in (None, "unknown") and not item.get("server"):
                continue
            if not _sane_proxy(item):
                continue
            block = yaml.safe_dump([item], allow_unicode=True, sort_keys=False).rstrip("\n")
            if block:
                out.append(block)
        except Exception:  # noqa: BLE001
            continue
    return out


def _sane_proxy(item: dict[str, Any]) -> bool:
    """单节点配置体检：mihomo 会整份拒绝的明显错误先在这里拦掉。"""
    t = str(item.get("type") or "").lower()
    # REALITY short-id 必须是十六进制，且长度 <= 16
    ro = item.get("reality-opts") or item.get("reality_opts")
    if isinstance(ro, dict):
        sid = ro.get("short-id") or ro.get("short_id")
        if sid is not None:
            s = str(sid).strip()
            if s and (len(s) > 16 or any(c not in "0123456789abcdefABCDEF" for c in s)):
                return False
    # server 必须有
    if not str(item.get("server") or "").strip():
        return False
    # port 必须合法
    try:
        port = int(item.get("port") or 0)
        if not (0 < port < 65536):
            return False
    except (TypeError, ValueError):
        return False
    # 已知协议白名单之外的类型，mihomo 会拒绝整份配置
    if t and t not in ("ss", "ssr", "vmess", "vless", "trojan", "hysteria",
                       "hysteria2", "tuic", "anytls", "snell", "socks5",
                       "http", "wireguard", "direct", "ss-obfs", "ssh"):
        return False
    return True


async def enqueue(chat_id: int, sub_id: int, title: str, proxies: list[str]) -> dict[str, Any]:
    """投递复测任务；返回 {ok, id, nodes} 或 {ok:False, why}。"""
    if not proxies:
        return {"ok": False, "why": "没有可复测的节点"}
    job = {"bot": "py", "chat_id": chat_id, "message_id": 0, "title": title,
           "code": f"py{sub_id}", "proxies": proxies}
    f = f"/tmp/cnjob-py-{chat_id}-{sub_id}-{int(time.time() * 1000)}.json"
    try:
        with open(f, "w", encoding="utf-8") as fh:
            json.dump(job, fh, ensure_ascii=False)
    except OSError as exc:
        return {"ok": False, "why": f"写任务文件失败: {exc}"}
    ok, out = await _exec([sys.executable or "python3", CN_CTL, "enqueue", "--job-file", str(f)])
    # 队列已经把内容读走，立刻删掉，否则用户每点一次就在 /tmp 留一个文件。
    try:
        os.remove(f)
    except OSError:
        pass
    if not ok:
        return {"ok": False, "why": (out or "队列调用失败")[:160]}
    try:
        j = json.loads(out)
        if j.get("id"):
            return {"ok": True, "id": j["id"], "nodes": j.get("nodes", len(proxies))}
    except json.JSONDecodeError:
        pass
    return {"ok": False, "why": "队列返回异常: " + out[:160]}


async def result_of(job_id: str) -> dict[str, Any] | None:
    """读结果：None=未完成；dict=结果（可能 ok=False）。"""
    ok, out = await _exec([sys.executable or "python3", CN_CTL, "result", "--id", str(job_id)])
    out = out.strip()
    if not out or out == "NORESULT":
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def is_running(chat_id: int, sub_id: int) -> bool:
    return _key(chat_id, sub_id) in _running


def mark_running(chat_id: int, sub_id: int) -> None:
    _running.add(_key(chat_id, sub_id))


def unmark_running(chat_id: int, sub_id: int) -> None:
    _running.discard(_key(chat_id, sub_id))


def report_text(title: str, cn: dict[str, Any], phase: str) -> str:
    import html as _html
    if phase == "running":
        return (f"🇨🇳 <b>中国侧复测已提交</b>（任务 {_html.escape(str(cn.get('id','')))}）\n"
                f"<i>{cn.get('nodes', '?')} 个节点将在手机（移动网络）侧实测，约 1-2 分钟。</i>\n\n"
                "<i>完成后本消息会自动更新。</i>")
    if not cn.get("ok"):
        return ("🇨🇳 <b>中国侧复测失败</b>（" + _html.escape(str(cn.get("id", ""))) + "）\n"
                "<blockquote>" + _html.escape(str(cn.get("error") or "未知错误")[:200]) + "</blockquote>")
    results = cn.get("results") or []
    total = len(results)
    alive = int(cn.get("alive") or 0)
    pct = round(alive / total * 100) if total else 0
    lines = [
        f"🇨🇳 <b>中国侧复测完成</b> · {_html.escape(str(cn.get('title') or ''))}",
        f"<i>任务 {_html.escape(str(cn.get('id','')))} · {total} 个节点 · 手机（移动网络）实测</i>",
        "",
        f"<blockquote>✅ 存活 <b>{alive}</b>/{total} <i>({pct}%)</i> · ❌ 不可用 <b>{int(cn.get('dead') or 0)}</b></blockquote>",
    ]
    ok_nodes = sorted([x for x in results if x.get("delay")], key=lambda x: x["delay"])[:8]
    if ok_nodes:
        top = "\n".join(f"🟢 {x['delay']}ms · {_html.escape(str(x.get('server',''))[:28])}" for x in ok_nodes)
        lines += ["", "🏆 <b>中国侧最快</b>", f"<blockquote>{top}</blockquote>"]
    lines += ["", "<i>⚠️ 这是从你手机网络出发的实测结果——只有这里的节点才代表「你能用」。</i>"]
    return "\n".join(lines)


def available() -> bool:
    """队列控制器在不在（ctl.py 存在 + python3 可用）。"""
    import shutil
    try:
        return bool(os.path.exists(CN_CTL)) and shutil.which("python3") is not None
    except Exception:  # noqa: BLE001
        return False


async def consumer_online(max_age: float = 600.0) -> bool:
    """手机执行器最近有没有来取过任务（ctl.py stats 的 last_claim_at）。

    手机执行器是轮询模式：只要它还在跑，最近就会来 claim。
    max_age 给宽一点（3 分钟），避免刚好错开一轮就误判离线。
    """
    try:
        ok, out = await _exec(["python3", CN_CTL, "stats"], 15)
        if not ok:
            return False
        st = json.loads((out or "").strip().split("\n")[-1] or "{}")
        # 2026-12-02 修复：与 Node 侧 cnConsumerOnline() 同口径 —— 三个时间戳取最大。
        # 旧逻辑只看 heartbeat 或 claim：队列空闲时不刷心跳就会误判离线，
        # 于是明明手机在线也被降级成 VPS 出口（测出来全是 400~500ms）。
        last = max(
            float(st.get("last_heartbeat_at") or 0),
            float(st.get("last_claim_at") or 0),
            float(st.get("last_complete_at") or 0),
        )
        if last <= 0:
            return False
        return (time.time() * 1000 - last) < max_age * 1000
    except Exception:  # noqa: BLE001
        return False


async def latency_probe(nodes: list[dict[str, Any]], timeout: float = 20.0) -> list[Any]:
    """投节点到手机队列，等手机用自己的网络实测，转成 ProbeResult 列表。

    手机执行器离线/超时返回 []（调用方回退），绝不抛异常打断主流程。
    ProbeResult 字段：node_name / node_type / server / port / ok / latency_ms
    """
    from subs_features import ProbeResult as _PR

    # 2026-11-29：build_proxies 会剔除体检不过的节点，所以索引要按「实际被保留
    # 的节点」重新对齐，不能直接用原始 nodes 的下标。
    kept: list[dict[str, Any]] = []
    for n in nodes:
        try:
            item = {k: v for k, v in n.items() if k not in ("share", "raw") and v not in ("", None)}
            if not item.get("name") or (item.get("type") in (None, "unknown") and not item.get("server")):
                continue
            if not _sane_proxy(item):
                continue
            kept.append(n)
        except Exception:  # noqa: BLE001
            continue
    proxies = build_proxies(kept)
    if not proxies:
        return []
    kept = kept[:len(proxies)]

    # 手机侧会把节点重命名为 n1..nN，按顺序建索引反查回原节点
    name_of: dict[str, dict[str, Any]] = {}
    for idx, node in enumerate(kept, 1):
        name_of[f"n{idx}"] = node

    job = {
        "bot": "subs-bot", "chat_id": 0, "message_id": 0,
        "title": "延迟测试", "code": "latency",
        "proxies": proxies[:200],
    }
    tmp = f"/tmp/cnlat-{int(time.time())}-{os.getpid()}.json"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(job, fh, ensure_ascii=False)
        ok, out = await _exec(["python3", CN_CTL, "enqueue", "--job-file", tmp], 30)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if not ok:
        return []
    try:
        info = json.loads((out or "").strip().split("\n")[-1] or "{}")
    except Exception:  # noqa: BLE001
        return []
    job_id = info.get("id")
    if not job_id:
        return []

    # 每 12 个节点约 10 秒，再给 40 秒余量
    deadline = time.time() + 40.0 + 10.0 * (len(proxies) / 12.0) + float(timeout)
    rec: dict[str, Any] = {}
    while time.time() < deadline:
        await asyncio.sleep(3.0)
        ok2, out2 = await _exec(["python3", CN_CTL, "result", "--id", str(job_id)], 20)
        if not ok2:
            continue
        try:
            cand = json.loads((out2 or "").strip().split("\n")[-1] or "{}")
        except Exception:  # noqa: BLE001
            continue
        if cand.get("results"):
            rec = cand
            break
    LAST_EXIT.clear()
    LAST_EXIT.update(rec.get("exit") or {})
    if not rec:
        # 2026-12-02 修复僵尸任务：手机长期离线时旧逻辑直接 return []，
        # 任务永远躺在 queue/ 里（线上实测积压 3 个、最老 12 小时无人领取），
        # 队列只会越攒越多。这里主动标记失败把它回收掉。
        try:
            await _exec(["python3", CN_CTL, "fail", "--id", str(job_id),
                         "--error", "bot 侧等待超时"], 15)
        except Exception:  # noqa: BLE001
            pass
        return []

    out_list: list[Any] = []
    for item in rec.get("results") or []:
        key = str(item.get("name") or "")
        node = name_of.get(key) or {}
        delay = item.get("delay")
        out_list.append(_PR(
            node_name=str(node.get("name") or key),
            node_type=str(node.get("type") or ""),
            server=str(item.get("server") or node.get("server") or ""),
            port=int(item.get("port") or node.get("port") or 0),
            ok=bool(delay),
            latency_ms=float(delay) if delay else None,
        ))
    return out_list


def alive_keys(cn: dict[str, Any]) -> set[tuple[str, int]]:
    """结果里存活的 (server, port) 集合。"""
    out = set()
    for x in (cn.get("results") or []):
        if x.get("delay"):
            out.add((str(x.get("server") or ""), int(x.get("port") or 0)))
    return out


def pick_alive_nodes(nodes: list[dict[str, Any]], cn: dict[str, Any]) -> list[dict[str, Any]]:
    keys = alive_keys(cn)
    return [n for n in nodes
            if (str(n.get("server") or ""), int(n.get("port") or 0)) in keys]
