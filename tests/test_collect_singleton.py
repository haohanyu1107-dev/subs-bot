#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单节点合集只允许一条指针：DB 去重 + 订阅列表不再给它留行。

用户截图（m01555）：订阅列表里出现两行「单节点合集 [? GB] 未知」。
根因：collect://singlenodes 这条「订阅行」只是给列表/详情页用的指针，节点本体在
temp_nodes；旧备份恢复与并发脚本各建了一条，于是列表里出现两份。

本文件锁定三件事：
  [1] collapse_collect_rows 收敛到最小 id，其余硬删，普通订阅一条不动；
  [2] render_list 过滤 collect://，且「共N个」只数真实订阅；
  [3] 合集面板照旧从 temp_nodes 读（删指针不影响节点），按钮可达。
"""
import asyncio
import os
import re
import sys
import tempfile
from types import SimpleNamespace

TMP = tempfile.mkdtemp(prefix="collect-singleton-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import bot as B  # noqa: E402

UID = 8599860611
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ✅ " if ok else "  ❌ ") + name + (f"  {detail}" if detail and not ok else ""))


async def main() -> int:
    store = B.store
    await store.init()

    print("\n[1] collapse_collect_rows：只留最小 id 的指针")
    await store.add_sub(UID, B.COLLECT_NAME, B.COLLECT_URL)
    await store.add_sub(UID, "正常订阅A", "https://example.com/sub-a")
    await store.add_sub(UID, B.COLLECT_NAME, B.COLLECT_URL)
    await store.add_sub(UID, "正常订阅B", "https://example.com/sub-b")
    await store.add_sub(UID, B.COLLECT_NAME, B.COLLECT_URL)
    rows = await store.list_subs(UID, with_nodes=False)
    ptrs = [s["id"] for s in rows if s["url"] == B.COLLECT_URL]
    check("前置：造出 3 条 collect 指针", len(ptrs) == 3, str(ptrs))

    gone = await B.collapse_collect_rows(UID)
    rows = await store.list_subs(UID, with_nodes=False)
    left = [s["id"] for s in rows if s["url"] == B.COLLECT_URL]
    check("删掉 2 条重复指针", gone == 2, str(gone))
    check("只剩 1 条，且是 id 最小的那条", left == [min(ptrs)], f"{left} vs {min(ptrs)}")
    others = sorted(s["name"] for s in rows if s["url"] != B.COLLECT_URL)
    check("普通订阅一条没动", others == ["正常订阅A", "正常订阅B"], str(others))
    check("再跑一次是幂等的", await B.collapse_collect_rows(UID) == 0)

    print("\n[2] render_list：列表里不该出现合集指针")
    text, kb = await B.render_list(UID, 0)
    flat = [btn.text for row in kb.inline_keyboard for btn in row]
    check("标题只数真实订阅（2 个）", "共2个" in text, text[:80])
    check("列表正文不提「单节点合集」", "单节点合集" not in text, text[:120])
    check("列表按钮里也没有合集行", not any("单节点合集" in t for t in flat), str(flat))
    check("但指针仍在库里（面板要靠它取链接）",
          any(s["url"] == B.COLLECT_URL for s in await store.list_subs(UID, with_nodes=False)))

    print("\n[3] 合集面板仍读 temp_nodes，删指针不影响节点")
    await store.add_temp(
        UID,
        "anytls://b1dab221-5e39-4a89-b4a3@1.2.3.4:8443#HK01",
        "🇭🇰香港01",
    )
    sent: list[str] = []

    async def reply(t, **kw):
        sent.append(re.sub(r"<[^>]+>", "", str(t)))
        return SimpleNamespace(message_id=1)

    msg = SimpleNamespace(text="🧩 节点合集", reply_text=reply, reply_html=reply,
                          chat_id=UID, message_id=1, chat=SimpleNamespace(id=UID))
    upd = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=UID),
                          effective_chat=SimpleNamespace(id=UID), callback_query=None)
    ctx = SimpleNamespace(user_data={}, args=[], bot=SimpleNamespace(send_message=reply))
    await asyncio.wait_for(B.handle_text(upd, ctx), timeout=30)
    out = sent[0] if sent else ""
    check("点「🧩 节点合集」进面板", "单节点合集" in out and "未识别内容" not in out, out[:80])
    check("面板里有节点", "香港01" in out or "共 1" in out, out[:120])

    print("\n[4] 启动自愈接线还在（源码级）")
    src = open(getattr(B, "__file__"), "r", encoding="utf-8").read()
    check("amain 里调用 collapse_collect_rows", "启动自愈：收敛" in src)
    check("ensure_collect_sub 入口先收敛", "await collapse_collect_rows(user_id)" in src)
    check("render_list 过滤 collect://", 'startswith("collect://")' in src)

    print(f"\n=== 单节点合集唯一性：{len(PASS)} 通过 / {len(FAIL)} 失败 ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
