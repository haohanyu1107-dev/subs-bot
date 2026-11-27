#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""db.py 连接池回归：复用、事务回滚、并发不串事务、池上限。"""
import asyncio
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="db-pool-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import db as dbmod  # noqa: E402

FAIL = 0


def check(name, cond, detail=""):
    global FAIL
    print(("  ✅ " if cond else "  ❌ ") + name)
    if not cond:
        FAIL += 1
        if detail:
            print(f"     {detail}")


async def main():
    store = dbmod.Store()
    await store.init()

    # 1) 串行复用同一条连接
    async with store.connection() as a:
        await a.execute("SELECT 1")
    async with store.connection() as b:
        await b.execute("SELECT 1")
    check("串行两次借用复用同一连接", a is b, f"{id(a)} != {id(b)}")

    # 2) 异常路径把事务回滚后再入池
    try:
        async with store.connection() as c:
            await c.execute("BEGIN IMMEDIATE")
            await c.execute("CREATE TABLE IF NOT EXISTS _probe(x INTEGER)")
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    async with store.connection() as d:
        check("异常事务已回滚（连接未处于事务中）", not d.in_transaction)

    # 3) 并发借用不串事务、不死锁
    async with store.connection() as t:
        await t.execute("CREATE TABLE IF NOT EXISTS _probe(x INTEGER)")
        await t.commit()

    async def worker(i):
        async with store.connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await conn.execute("INSERT INTO _probe(x) VALUES (?)", (i,))
            await asyncio.sleep(0.01)
            await conn.commit()
            return True

    results = await asyncio.wait_for(asyncio.gather(*[worker(i) for i in range(10)]), 10)
    check("10 个并发事务全部完成", all(results))
    async with store.connection() as e:
        n = (await (await e.execute("SELECT COUNT(*) FROM _probe")).fetchone())[0]
    check("10 条记录都在（没有互相覆盖）", n == 10, str(n))

    # 4) 池上限：瞬间开 12 条，最多留 4 条空闲
    conns = []
    for _ in range(12):
        async with store.connection() as c:
            conns.append(c)
            await c.execute("SELECT 1")
    check("空闲连接数不超过 POOL_SIZE", len(store.__dict__.get("_pool", [])) <= store.POOL_SIZE,
          str(len(store.__dict__.get("_pool", []))))

    await store.close()
    check("close() 清空池", store.__dict__.get("_pool", []) == [])


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{'✅ 全部通过' if not FAIL else '❌ 有失败'}")
    sys.exit(1 if FAIL else 0)
