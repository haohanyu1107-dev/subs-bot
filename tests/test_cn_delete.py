"""中国侧不可用节点删除 —— 回归测试。

覆盖：
  1) cn_dead_keys：delay 为空/0 判不可用，server 空条目丢弃
  2) clean_cn_dead 合集路径：删 temp_nodes 不可用条目，存活保留
  3) clean_cn_dead 普通订阅路径：删 nodes_json，存活与规则流水线正常
  4) 无结果 / 全存活 / 订阅不存在 → reason 非空且不改数据
  5) 按钮与回调接线（源码级）：报告页有 cndeletask，回调 cndelete 已注册
用法:
  cd /var/minis/shared/vps-subs-bot && python3 tests/test_cn_delete.py
"""
import asyncio
import json
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="cn-delete-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

_mod = os.environ.get("BOT_MODULE_PATH")
if _mod:
    import importlib.util
    spec = importlib.util.spec_from_file_location("bot", _mod)
    bot = importlib.util.module_from_spec(spec)
    sys.modules["bot"] = bot
    spec.loader.exec_module(bot)
else:
    import bot

PASS = FAIL = 0


def ok(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", name)
    else:
        FAIL += 1
        print("  FAIL", name, "::", str(extra)[:300])


UID = 8599860611


def rec(results, alive, ts=None):
    import time
    return {"ts": ts or time.time(), "id": "JOB1", "ok": True, "alive": alive,
            "dead": len(results) - alive, "results": results, "title": "测试订阅"}


async def main():
    print("module under test:", getattr(bot, "__file__", "?"))

    print("\n[1] cn_dead_keys")
    r = rec([
        {"name": "a", "delay": 88, "server": "h1.example.com", "port": 443},
        {"name": "b", "delay": 0, "server": "h2.example.com", "port": 443},
        {"name": "c", "delay": None, "server": "h3.example.com", "port": 8080},
        {"name": "d", "server": "", "port": 443},
        {"name": "e", "delay": 500, "server": "h4.example.com", "port": ""},
    ], 2)
    keys = bot.cn_dead_keys(r)
    ok(keys == {("h2.example.com", 443), ("h3.example.com", 8080)}, "只挑出 2 个不可用", keys)

    print("\n[2] 合集路径")
    links = [
        "vless://uuid1@h1.example.com:443?type=tcp#存活1",
        "vless://uuid2@h2.example.com:443?type=tcp#死2",
        "vless://uuid3@h3.example.com:8080?type=tcp#死3",
        "vless://uuid4@h4.example.com:8443?type=tcp#无关4",
    ]
    await bot.add_nodes_to_collect(UID, links)
    before = await bot.store.list_temp(UID)
    ok(len(before) == 4, "入库 4 条", len(before))
    await bot._cn_save(UID, 0, r)
    res = await bot.clean_cn_dead(UID, 0)
    after = await bot.store.list_temp(UID)
    ok(res["removed"] == 2 and not res["reason"], "删除 2 条", res)
    ok(len(after) == 2, "剩 2 条", len(after))
    keep = {row["url"] for row in after}
    ok(any("h1.example.com" in u for u in keep), "存活 h1 保留")
    ok(any("h4.example.com" in u for u in keep), "端口不匹配的 h4 保留")
    ok(res["remain"] == 2, "remain = 2", res["remain"])

    print("\n[3] 普通订阅路径")
    sub = await bot.store.add_sub(UID, "普通订阅", "")
    nodes = [
        {"name": "n1", "type": "vless", "server": "h1.example.com", "port": 443, "uuid": "u1"},
        {"name": "n2", "type": "vless", "server": "h2.example.com", "port": 443, "uuid": "u2"},
        {"name": "n3", "type": "vless", "server": "h3.example.com", "port": 8080, "uuid": "u3"},
        {"name": "n4", "type": "vless", "server": "h4.example.com", "port": 8443, "uuid": "u4"},
    ]
    await bot.store.update_sub(UID, int(sub["id"]), nodes_json=json.dumps(nodes))
    await bot._cn_save(UID, int(sub["id"]), r)
    res2 = await bot.clean_cn_dead(UID, int(sub["id"]))
    fresh = await bot.store.get_sub(UID, int(sub["id"]))
    left = bot.nodes_of(fresh)
    ok(res2["removed"] == 2, "删除 2 条", res2)
    ok({n["name"] for n in left} == {"n1", "n4"}, "剩 n1/n4", [n["name"] for n in left])
    ok(res2["remain"] == 2, "remain = 2", res2["remain"])

    print("\n[4] 边界")
    async def clean_again():
        return await bot.clean_cn_dead(UID, int(sub["id"]))
    again = await clean_again()
    ok(again["removed"] == 0 and "无需删除" in again["reason"], "重复点 → 无需删除", again)
    await bot._cn_save(UID, 999, r)
    missing = await bot.clean_cn_dead(UID, 999)
    ok("不存在" in missing["reason"], "订阅不存在 → reason", missing)
    await bot.store.set_feature_setting(UID, bot._cn_store_key(UID, 777), "")
    none = await bot.clean_cn_dead(UID, 777)
    ok("先复测" in none["reason"], "无结果 → 先复测", none)
    await bot._cn_save(UID, 778, rec([
        {"name": "ok", "delay": 50, "server": "h1.example.com", "port": 443}], 1))
    allalive = await bot.clean_cn_dead(UID, 778)
    ok("没有不可用" in allalive["reason"], "全存活 → 无需删除", allalive)

    print("\n[5] 按钮与回调接线（源码级）")
    src = open(getattr(bot, "__file__"), encoding="utf-8").read()
    ok('callback_data=f"cndeletask:{sub_id}"' in src, "报告页/面板有删除按钮")
    ok('data.startswith("cndeletask:")' in src, "确认回调已注册")
    ok('data.startswith("cndelete:")' in src, "执行回调已注册")
    ok('callback_data=f"cndelete:{sub_id}"' in src, "确认按钮指向 cndelete")
    ok("async def cn_show" in src and "async def cn_buttons" in src, "入口函数仍在")

    print(f"\n结果: {PASS} passed, {FAIL} failed")
    return FAIL == 0


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
