#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""2026-12-24 订阅源站 429 限流（Retry-After）回归测试 —— Python bot。

场景：session.monikacloud.net 这类面板按 token 把整条订阅的拉取全局暂停：
      30 分钟窗口内成功 4 次 → 429 + Retry-After(≈1790s) + 中文正文
      「订阅拉取已暂停，请在北京时间 … 后重试。已导入的节点配置仍可使用。」
锁死：
  1. classify_error_body 识别中文限流正文 → rate_limited
  2. 429+Retry-After 只打 1 次（不轮询 5 个 UA）
  3. fetch_subscription 冷却期内直接返回 429，不再发请求
  4. subscription_health_full 的 429 文案带解锁时刻
  5. _add_err_text 的添加失败文案带解锁时刻
  6. 冷却到期后恢复正常拉取
用法: cd /opt/subs-bot && .venv/bin/python tests/test_ratelimit_429.py
"""
import asyncio
import os
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix="rl429-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import convert  # noqa: E402
import bot  # noqa: E402

CHECKS = 0


def ck(cond, msg):
    global CHECKS
    CHECKS += 1
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


URL = "https://session.monikacloud.net/skt/ratelimit-test-token"
BODY = "订阅拉取已暂停，请在北京时间 2026-12-24 15:04:07 后重试。已导入的节点配置仍可使用。"

# 1) 正文分类
ck(convert.classify_error_body(429, BODY) == "rate_limited", "classify_error_body 识别中文限流正文")
ck(convert.classify_error_body(429, "") == "", "空正文不误判")
ck(convert.classify_error_body(403, '{"status":"fail","message":"token is error"}') == "token_error", "原有 token_error 判定不变")

# 2) 模拟一次 429 响应（不联网）：只允许一次 _fetch_subscription_once 调用
calls = {"n": 0}


async def fake_once(url, timeout, ua):
    calls["n"] += 1
    until = int(time.time()) + 60
    return [], {"_retry_after": 60, "_rate_limit_until": until,
                "_error_evidence": "rate_limited", "_error_evidence_at": int(time.time())}, "HTTP 429"


convert._fetch_subscription_once = fake_once
convert._RATE_LIMIT_UNTIL.clear()

nodes, meta, err = asyncio.run(convert.fetch_subscription(URL))
ck(err == "HTTP 429", f"首次 429 返回错误文本: {err}")
ck(calls["n"] == 1, f"429+Retry-After 只打 1 次，不轮询 5 个 UA（实际 {calls['n']}）")
ck(int(meta.get("_rate_limit_until") or 0) > time.time(), "meta 带解锁时刻")
ck(convert.rate_limit_remaining(URL) > 0, "冷却表记下解锁时间")

# 3) 冷却期内再拉 → 不发请求
nodes2, meta2, err2 = asyncio.run(convert.fetch_subscription(URL))
ck(calls["n"] == 1, "冷却期内 fetch_subscription 不发请求")
ck(err2 == "HTTP 429" and int(meta2.get("_rate_limit_until") or 0) > time.time(), "冷却期返回同一解锁时刻")

# 4) 健康文案带解锁时刻（用真实 meta 写进 sub dict）
sub = {"last_error": "HTTP 429", "fail_streak": 1, "last_ok_at": 0,
       "hints_json": bot._hints_of(meta, ""), "nodes_json": "[]"}
cat, why, hard = bot.subscription_health_full(sub)
ck(cat == "temporary" and hard is False, f"429 判为 temporary: {cat}")
ck("源站限流" in why and "后自动恢复" in why, f"健康文案带解锁时刻: {why}")

# 5) 添加失败文案带解锁时刻
msg = bot._add_err_text("HTTP 429", meta)
ck("北京时间" in msg and "后可重试" in msg, f"添加失败文案: {msg}")

# 6) 冷却到期后恢复正常（把解锁时间拨到过去）
convert._RATE_LIMIT_UNTIL[URL] = time.time() - 1
calls["n"] = 0


async def fake_ok(url, timeout, ua):
    calls["n"] += 1
    return [{"type": "vless", "server": "a.example", "port": 443, "name": "n1"}], {"traffic_used": 0}, None


convert._fetch_subscription_once = fake_ok
nodes3, meta3, err3 = asyncio.run(convert.fetch_subscription(URL))
ck(err3 is None and len(nodes3) == 1 and calls["n"] == 1, "解锁后恢复正常拉取")

print(f"\nPASS {CHECKS} checks")
