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
            block = yaml.safe_dump([item], allow_unicode=True, sort_keys=False).rstrip("\n")
            if block:
                out.append(block)
        except Exception:  # noqa: BLE001
            continue
    return out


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
