"""SB-28 统一失效判定（Python bot）：与 Node tests/test_health_rules.mjs 同一张规则表。

在 VPS 上用 .venv/bin/python 跑（需要 bot 依赖）。只调纯函数，不连 Telegram、不写库。
"""
import os
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("BOT_ROOT") or Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(ROOT))
os.environ.setdefault("BOT_TOKEN", "123:TEST")

import bot as B  # noqa: E402
from convert import fetch_err_kind  # noqa: E402

PASS = FAIL = 0
DAY = 86400
NOW = int(time.time())
GB = 1  # Python bot 库里流量单位就是 GB
NODES = '[{"name":"HK 01","server":"1.2.3.4","port":443,"type":"ss"}]'


def ck(cond, label, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", label)
    else:
        FAIL += 1
        print("  FAIL", label, extra)


def bad(err, streak=1, ok_days=1, kind=None):
    return {
        "id": 1, "name": "x", "url": "https://a.test/sub", "last_error": err,
        "fail_streak": streak, "last_ok_at": (NOW - ok_days * DAY) if ok_days is not None else None,
        "err_kind": kind, "nodes_json": NODES,
        "expire_at": None, "traffic_used": None, "traffic_total": None,
    }


def ok(**kw):
    d = {"id": 2, "name": "y", "url": "https://b.test/sub", "last_error": None, "fail_streak": 0,
         "last_ok_at": NOW, "nodes_json": NODES,
         "expire_at": NOW + 30 * DAY, "traffic_used": 10 * GB, "traffic_total": 100 * GB}
    d.update(kw)
    return d


D = B.subscription_deletable
F = B.subscription_health_full

print("\n[1] 只提示（不进一键删除）")
for label, s in [
    ("单次 404", bad("HTTP 404", 1)),
    ("404 连续 2 次", bad("HTTP 404", 2)),
    ("单次 410", bad("HTTP 410", 1)),
    ("401", bad("HTTP 401", 9)),
    ("403 单次", bad("HTTP 403", 1, 30)),
    ("403 连续 10 次但 3 天前成功过", bad("HTTP 403", 10, 3)),
    ("403 连续 9 次且 30 天没成功", bad("HTTP 403", 9, 30)),
    ("DNS 解析失败 1 次", bad("[dns] 域名解析失败：x", 1)),
    ("拒绝连接 2 次", bad("[refused] 端口拒绝连接：x", 2)),
    ("刚过期 3 天", ok(expire_at=NOW - 3 * DAY)),
    ("流量耗尽但没节点", ok(traffic_used=11 * GB, traffic_total=10 * GB, nodes_json="[]")),
    ("全是占位通知", ok(nodes_json='[{"name":"套餐已到期","server":"127.0.0.1","port":1}]')),
]:
    ck(not D(s), label, str(F(s)))

print("\n[2] 确认失效（进一键删除）")
for label, s in [
    ("404 连续 3 次", bad("HTTP 404", 3)),
    ("410 连续 3 次", bad("HTTP 410", 3)),
    ("DNS 解析失败连续 2 次", bad("[dns] 域名解析失败：x", 2)),
    ("拒绝连接连续 3 次", bad("[refused] 端口拒绝连接：x", 3)),
    ("403 连续 10 次且 7 天内没成功", bad("HTTP 403", 10, 8)),
    ("403 连续 12 次且从没成功过", bad("HTTP 403", 12, None)),
    ("流量耗尽且还有节点", ok(traffic_used=11 * GB, traffic_total=10 * GB)),
    ("过期 7 天", ok(expire_at=NOW - 7 * DAY - 60)),
    ("过期 30 天", ok(expire_at=NOW - 30 * DAY)),
]:
    ck(D(s), label, str(F(s)))

print("\n[3] 暂时失败（永远不删）")
for label, s in [
    ("429 连续 50 次", bad("HTTP 429", 50, 60)),
    ("502 连续 50 次", bad("HTTP 502", 50, 60)),
    ("超时 连续 50 次", bad("[timeout] 连接超时", 50, 60)),
]:
    cat, why, hard = F(s)
    ck(cat == "temporary" and not hard, label, str((cat, why, hard)))

print("\n[4] 手动设定流量覆盖源站值")
s = ok(traffic_used=11 * GB, traffic_total=10 * GB, manual_total=500, manual_used=20)
ck(F(s)[0] == "valid", "手动设了更大流量 → 不算耗尽", str(F(s)))

print("\n[5] 网络错误分类（与 Node fetchFailKind 对应）")
for text, want in [
    ("[dns] 域名解析失败：x", "dns"),
    ("Cannot connect to host a.test:443 ssl:default [Name or service not known]", "dns"),
    ("Cannot connect to host a.test:443 ssl:default [Connect call failed ('1.2.3.4', 443)] Connection refused", "refused"),
    ("[timeout] 连接超时", "timeout"),
    ("Server disconnected", "reset"),
    ("certificate verify failed: hostname mismatch", "tls"),
    ("HTTP 404", "other"),
]:
    ck(fetch_err_kind(text) == want, f"{text[:40]} → {want}", fetch_err_kind(text))

print("\n[6] 旧库字段缺失时不报错（迁移前的行）")
legacy = {"id": 3, "name": "z", "url": "https://c.test", "last_error": "HTTP 404", "nodes_json": NODES}
ck(F(legacy)[0] == "suspect" and not D(legacy), "没有 fail_streak 字段 → 当 0 次处理", str(F(legacy)))

print(f"\n=== health rules (py): {PASS} passed, {FAIL} failed ===")
sys.exit(1 if FAIL else 0)
