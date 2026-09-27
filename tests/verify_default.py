import asyncio, sys, os
sys.path.insert(0, "/opt/subs-bot")
os.chdir("/opt/subs-bot")
import bot as B

async def main():
    uid = 123456789
    # 1. 当前用户的状态（之前测试时设过 off）
    cur = await B.route_mode_of(uid)
    print("=== 1. 当前用户状态 ===")
    print("  uid %d 的分流状态: %s" % (uid, cur))
    # 查 DB
    v = await B.store.get_feature_setting(uid, "routing")
    print("  DB 里存的值: %r" % v)
    print()

    # 2. 模拟新用户（从未设置过）
    print("=== 2. 新用户（从未设置）默认值 ===")
    fake_uid = 9999999999
    v2 = await B.store.get_feature_setting(fake_uid, "routing")
    print("  DB 值: %r (空 = 未设置)" % v2)
    mode2 = await B.route_mode_of(fake_uid)
    print("  生效模式: %s  ← 应为 on" % mode2)
    print()

    # 3. 显式关闭的用户仍保持 off
    print("=== 3. 已显式关闭的用户 ===")
    test_uid = 8888888888
    await B.store.set_feature_setting(test_uid, "routing", "off")
    mode3 = await B.route_mode_of(test_uid)
    print("  显式设 off 后: %s  ← 应为 off（尊重用户选择）" % mode3)
    # 清理
    async with B.store.connection() as db:
        await db.execute("DELETE FROM feature_settings WHERE user_id=?", (test_uid,))
        await db.commit()
    print("  (已清理测试数据)")
    print()

    # 4. 新用户的配置是否真带分流
    print("=== 4. 新用户的聚合配置 ===")
    import aiohttp
    async with aiohttp.ClientSession() as s:
        async with s.get("http://127.0.0.1:8787/agg/%d/clash" % fake_uid, timeout=aiohttp.ClientTimeout(total=30)) as r:
            print("  HTTP %d (uid 不在白名单时返回 403 属正常)" % r.status)

asyncio.run(main())
