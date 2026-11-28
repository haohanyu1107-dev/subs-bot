#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回调全量巡检 —— 用户截图的「⚠️ 操作失败」就是这条路径。

做法：起一个隔离 SQLite，塞进真实形状的数据（订阅/节点/短链/路径对应/回收站），
然后用 SimpleNamespace 造 Update/CallbackQuery，把键盘上真实会发出去的
callback_data 逐个点一遍，断言：

  1) 不抛异常（抛了就等价线上 on_error 吞成「操作失败」）；
  2) 至少产生一次用户可见动作（answer / edit / reply / send），
     否则就是「点了没反应」；
  3) 回复文案里不出现「操作失败」；
  4) 键盘里出现的静态 callback_data 必须在本巡检里被覆盖，
     新增按钮不补用例就红 —— 防「菜单漂移」。

不覆盖需要出网/起内核的分支（refresh / ping / exit 探测 / agg / upd / collect），
它们由各自的专项测试覆盖（test_refresh_singleflight / test_probe_* / test_layer3 …）。
"""
import asyncio
import json
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

TMP = tempfile.mkdtemp(prefix="cb-sweep-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import bot  # noqa: E402

UID = 8599860611
FAIL = 0
OK = 0

NODES = [
    {"name": "🇭🇰 香港 01", "type": "ss", "server": "1.1.1.1", "port": 443},
    {"name": "🇯🇵 日本 01", "type": "vmess", "server": "2.2.2.2", "port": 8443},
]


def check(name, cond, detail=""):
    global FAIL, OK
    if cond:
        OK += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}")
        if detail:
            print(f"     {detail}")


class FakeMsg:
    def __init__(self):
        self.chat_id = UID
        self.message_id = 1
        self.chat = SimpleNamespace(id=UID, type="private")
        self.reply_text = AsyncMock(return_value=None)
        self.reply_html = AsyncMock(return_value=None)
        self.edit_text = AsyncMock(return_value=None)
        self.edit_reply_markup = AsyncMock(return_value=None)
        self.delete = AsyncMock(return_value=None)


class FakeQuery:
    def __init__(self, data):
        self.data = data
        self.message = FakeMsg()
        self.answer = AsyncMock(return_value=None)
        self.edit_message_text = AsyncMock(return_value=None)
        self.edit_message_reply_markup = AsyncMock(return_value=None)
        self.from_user = SimpleNamespace(id=UID, first_name="T", username="t", language_code="zh")

    def effects(self):
        """用户可见动作计数 + 全部文案。"""
        acts = 0
        texts = []
        for name in ("answer", "edit_message_text", "edit_message_reply_markup"):
            m = getattr(self, name)
            acts += m.await_count
            for c in m.await_args_list:
                texts += [str(a) for a in c.args] + [str(v) for v in c.kwargs.values()]
        for name in ("reply_text", "reply_html", "edit_text", "edit_reply_markup"):
            m = getattr(self.message, name)
            acts += m.await_count
            for c in m.await_args_list:
                texts += [str(a) for a in c.args] + [str(v) for v in c.kwargs.values()]
        return acts, " ".join(texts)


def make_update(data, bot_obj=None):
    q = FakeQuery(data)
    upd = SimpleNamespace(
        callback_query=q,
        effective_user=q.from_user,
        effective_chat=SimpleNamespace(id=UID, type="private"),
        effective_message=q.message,
        inline_query=None,
    )
    ctx = SimpleNamespace(
        user_data={},
        chat_data={},
        bot=bot_obj or SimpleNamespace(
            send_message=AsyncMock(return_value=None),
            send_document=AsyncMock(return_value=None),
            send_photo=AsyncMock(return_value=None),
            edit_message_text=AsyncMock(return_value=None),
            get_me=AsyncMock(return_value=SimpleNamespace(username="test_bot")),
        ),
    )
    return upd, q, ctx


async def seed() -> dict:
    await bot.store.init()
    s1 = await bot.store.add_sub(UID, "机场A", "https://example.com/sub?token=abc")
    s1_id = int(s1["id"])
    await bot.store.update_sub(
        UID, s1_id,
        nodes_json=json.dumps(NODES, ensure_ascii=False),
        traffic_used=12.0, traffic_total=100.0,
        expire_at=4102416000,
        last_error=None,
    )
    s2 = await bot.store.add_sub(UID, "机场B", "https://example.com/sub2")
    s2_id = int(s2["id"])
    await bot.store.update_sub(
        UID, s2_id,
        nodes_json=json.dumps(NODES[:1], ensure_ascii=False),
        traffic_used=98.0, traffic_total=100.0,
        expire_at=1000000000,     # 已过期
        last_error="上一次刷新 403",
    )
    await bot.store.upsert_path_map(UID, NODES[0]["name"], "HK-01")
    maps = await bot.store.list_path_maps(UID)
    map_id = int(maps[0]["id"]) if maps else 0
    code = await bot.store.create_short(UID, "https://example.com/s/abc/clash")
    return {"s1": s1_id, "s2": s2_id, "code": str(code), "map_id": map_id}


async def run_case(data: str, expect_kb: bool = False) -> tuple[bool, str]:
    upd, q, ctx = make_update(data)
    err = ""
    try:
        await bot.on_callback(upd, ctx)
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
    acts, texts = q.effects()
    if err:
        return False, f"抛异常 {err}"
    if acts == 0:
        return False, "没有任何用户可见动作（点了没反应）"
    if "操作失败" in texts:
        return False, f"落到通用失败提示: {texts[:160]}"
    if expect_kb:
        kb = None
        for m in (q.edit_message_text, q.message.reply_html, q.message.reply_text):
            if m.await_count and "reply_markup" in m.await_args.kwargs:
                kb = m.await_args.kwargs["reply_markup"]
                break
        if kb is None:
            return False, "没有下发键盘"
    return True, ""


def build_cases(ids: dict) -> list[tuple[str, bool]]:
    """所有要点的 callback_data（依赖 seed 出来的真实 id）。"""
    s1, s2, code = ids["s1"], ids["s2"], ids["code"]
    map_id = ids["map_id"]
    return [
    ("noop", False),
    ("fmt:c:smart", False),
    ("fmt:all", False),
    ("list:home", True),
    ("list:page:0", True),
    ("list:jump", False),
    (f"sub:open:{s1}:0", True),
    (f"sub:open:{s2}:0", True),
    (f"sub:back:{s1}", True),
    (f"sub:vn:{s1}:0:0", True),
    (f"sub:vn:{s1}:1:0", True),
    (f"sub:short:{s1}", True),
    (f"sub:tokenask:{s1}", True),
    (f"sub:tokenask:{s1}:{s1}", True),
    (f"sub:token:{s1}", True),
    (f"sub:rename:{s1}:{s1}", False),
    (f"sub:editurl:{s1}:{s1}", False),
    (f"sub:setflow:{s1}:{s1}", False),
    (f"sub:setexp:{s1}:{s1}", False),
    (f"sub:mflow:{s1}:unlimited:{s1}", True),
    (f"sub:mflow:{s1}:clear:{s1}", True),
    (f"sub:mexp:{s1}:unlimited:{s1}", True),
    (f"sub:mexp:{s1}:clear:{s1}", True),
    (f"sub:delask:{s2}:{s2}", True),
    ("list:updateall", False),
    ("path:add", False),
    (f"path:delete:{map_id}", True),
    ("ad:toggle:off", True),
    ("ad:toggle:lite", True),
    ("route:toggle:off", True),
    ("route:toggle:on", True),
    ("anytls:toggle:off", True),
    ("auto:openpanel", True),
    ("guard:panel", True),
    ("guard:toggle:ua", True),
    ("guard:toggle:ip", True),
    ("guard:log", False),
    ("guard:resetip", False),
    ("auth:no:0", False),
    ("auth:req", False),
    ("auth:st", False),
    ("auth:re", False),
    ("cpdel:no:0", False),
    (f"share:c:{code}", False),
    ]


async def main():
    ids = await seed()
    s1, s2, code = ids["s1"], ids["s2"], ids["code"]
    map_id = ids["map_id"]
    print(f"seed: sub1={s1} sub2={s2} short={code} map={map_id}")

    cases = build_cases(ids)

    for data, kb in cases:
        ok, why = await run_case(data, expect_kb=kb)
        check(f"{data}", ok, why)

    # 静态覆盖：键盘里出现的固定 callback_data 必须在上面点过
    covered = {d for d, _ in cases}
    static = set()
    skip_prefix = ("upd:", "collect:", "rule:", "agg:", "cnretest:", "deadnodes:",
                   "sub:refresh:", "sub:ping:", "sub:exit", "share:c:", "auth:ok:",
                   "auto:", "guard:", "list:page:", "deadnodes:page:")
    for path in sorted(os.listdir(ROOT)):
        # 跳过 bot.py（自有专项覆盖）与一次性脚本（_patch_*/_probe_* 等），
        # 它们不参与运行时键盘；归档脚本更不该被当成未覆盖的菜单。
        if not path.endswith(".py") or path in ("bot.py",) or path.startswith("_"):
            continue
        src = open(os.path.join(ROOT, path), encoding="utf-8").read()
        for line in src.splitlines():
            if "callback_data=" not in line:
                continue
            for quote in ('"', "'"):
                idx = line.find("callback_data=" + quote)
                if idx < 0:
                    continue
                rest = line[idx + len("callback_data=") + 1:]
                end = rest.find(quote)
                if end < 0:
                    continue
                val = rest[:end]
                if "{" in val or not val or not val.replace(":", "").replace("-", "").isalnum():
                    continue
                if val.startswith(skip_prefix):
                    continue
                static.add(val)
    missing = sorted(static - covered)
    check("键盘静态 callback 全部被巡检覆盖", not missing, f"未覆盖: {missing}")

    print(f"\n=== 回调巡检: {OK} 通过 / {FAIL} 失败 ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
