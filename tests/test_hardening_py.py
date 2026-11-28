"""本轮加固的回归测试（2026-11-27 第二轮审计修复）。

覆盖：
  1. 鉴权 fail-closed：ADMIN/APPROVED 都为空时，allowed()/is_admin() 必须返回 False
     （原来返回 True，漏配一次环境变量就等于把 bot 开放给全网）。
  2. 交互状态机：set_await/take_await/clear_await 的 TTL 与导航清理。
  3. 内网闸门异步版：guard_url_async 对字面量 loopback/私网必须拒绝，
     并且不在事件循环里做同步 DNS。
  4. 连接池上界：并发 10 个 connection() 时同时打开的连接数 ≤ POOL_SIZE。
  5. claim_share 原子性：max_views=1 时并发 6 次领取，只能成功 1 次。
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="hardening-"))
os.environ.setdefault("BOT_TOKEN", "TEST:TOKEN")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ["DB_PATH"] = str(_TMP / "subs.db")
os.environ["DATA_DIR"] = str(_TMP)
sys.path.insert(0, "/opt/subs-bot")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bot as B            # noqa: E402
import convert as C        # noqa: E402
from db import Store       # noqa: E402

PASS = 0
FAIL = 0


def ck(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  \u2705 {label}")
    else:
        FAIL += 1
        print(f"  \u274c {label}")


async def t_auth_failclosed() -> None:
    print("\n=== 鉴权 fail-closed ===")
    saved_admin, saved_appr = set(B.ADMIN_IDS), set(B.APPROVED_IDS)
    try:
        B.ADMIN_IDS.clear()
        B.APPROVED_IDS.clear()
        ck(B.allowed(123) is False, "名单全空时 allowed() 拒绝陌生人")
        ck(B.is_admin(123) is False, "名单全空时 is_admin() 拒绝陌生人")
        B.APPROVED_IDS.add(123)
        ck(B.allowed(123) is True, "已审批用户放行")
        ck(B.is_admin(123) is False, "已审批用户不是管理员")
        B.ADMIN_IDS.add(456)
        ck(B.is_admin(456) is True, "管理员 env 里的人可审批")
        ck(B.allowed(456) is True, "管理员天然可用")
        ck(B.allowed(None) is False, "None 用户直接拒绝")
    finally:
        B.ADMIN_IDS.clear()
        B.ADMIN_IDS.update(saved_admin)
        B.APPROVED_IDS.clear()
        B.APPROVED_IDS.update(saved_appr)


def t_await_ttl() -> None:
    print("\n=== 交互状态机 TTL ===")
    ud: dict = {}
    B.set_await(ud, "sub_setflow")
    ck(ud.get("await") == "sub_setflow", "set_await 写入类型")
    ck(B.take_await(ud) == "sub_setflow", "未过期时能取到")
    ud["await_at"] = int(time.time()) - B.AWAIT_TTL - 1
    ck(B.take_await(ud) is None, "超过 TTL 视为过期")
    ck("await" not in ud and "await_at" not in ud, "过期后状态被清理")
    B.set_await(ud, "sub_rename")
    B.clear_await(ud)
    ck(B.take_await(ud) is None, "导航清理后不再等待输入")
    ck(B.set_await(None, "x") is None, "user_data 为 None 时不炸")


async def t_guard_async() -> None:
    print("\n=== 内网闸门（异步版）===")
    for bad in ("http://127.0.0.1/x", "http://localhost/y", "http://10.0.0.5/z",
                "http://[::1]/a", "http://169.254.169.254/meta"):
        try:
            await C.guard_url_async(bad)
            ck(False, f"应拒绝 {bad}")
        except ValueError:
            ck(True, f"拒绝 {bad}")
    try:
        await C.guard_url_async("file:///etc/passwd")
        ck(False, "应拒绝 file://")
    except ValueError:
        ck(True, "拒绝非 http(s) 协议")
    ck(hasattr(C, "guard_url_async"), "guard_url_async 已导出")
    ck(C._public_resolve_sync is not None, "同步版仍在（非 async 调用点用）")


async def t_pool_bound() -> None:
    print("\n=== 连接池上界 ===")
    st = Store()
    await st.init()
    opened = 0
    real_new = st._new_connection

    async def counting_new():
        nonlocal opened
        opened += 1
        return await real_new()

    st._new_connection = counting_new  # type: ignore[method-assign]
    peak = 0
    live = 0
    lock = asyncio.Lock()

    async def worker():
        nonlocal peak, live
        async with st.connection() as db:
            async with lock:
                live += 1
                peak = max(peak, live)
            await asyncio.sleep(0.02)
            await db.execute("SELECT 1")
            async with lock:
                live -= 1

    await asyncio.gather(*(worker() for _ in range(10)))
    ck(peak <= st.POOL_SIZE, f"同时借出 ≤ {st.POOL_SIZE}（实测 {peak}）")
    ck(opened <= st.POOL_SIZE, f"最多只建 {st.POOL_SIZE} 条连接（实测 {opened}）")
    await st.close()
    # close 之后还能继续用（close 把池重置为空列表而不是删掉属性）
    async with st.connection() as db:
        await db.execute("SELECT 1")
    ck(True, "close() 后仍可重新借连接")
    await st.close()


async def t_claim_share_atomic() -> None:
    print("\n=== 分享领取原子性 ===")
    st = Store()
    await st.init()
    code = await st.create_share(1, "测试", "内容", max_views=1, duration_minutes=10)
    results = await asyncio.gather(*(st.claim_share(code, 900 + i) for i in range(6)))
    ok = [r for r in results if r[0]]
    ck(len(ok) == 1, f"max_views=1 时并发 6 次只成功 1 次（实际 {len(ok)}）")
    async with st.connection() as db:
        cur = await db.execute("SELECT claimed_count, max_views FROM shares WHERE code=?", (code,))
        row = await cur.fetchone()
        cur = await db.execute("SELECT COUNT(*) FROM share_claims WHERE share_code=?", (code,))
        claims = (await cur.fetchone())[0]
    ck(row["claimed_count"] == 1 and claims == 1,
       f"claimed_count={row['claimed_count']} / claims={claims} 未超发")
    # 同一个用户重复领取：不报错、不扣份数（用真正的赢家，不是写死的 900）
    async with st.connection() as db:
        cur = await db.execute("SELECT user_id FROM share_claims WHERE share_code=?", (code,))
        winner = (await cur.fetchone())["user_id"]
    ok2, msg2, _ = await st.claim_share(code, winner)
    ck(ok2 is True and "再次" in msg2, "已领过的人重复查看不报错")
    await st.close()


async def main() -> int:
    await t_auth_failclosed()
    t_await_ttl()
    await t_guard_async()
    await t_pool_bound()
    await t_claim_share_atomic()
    print(f"\n=== 加固回归: {PASS} 通过 / {FAIL} 失败 ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
