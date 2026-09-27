import asyncio, sys, os
sys.path.insert(0, "/opt/subs-bot")
os.chdir("/opt/subs-bot")
import bot as B

async def main():
    print("=== 1. 新用户默认值 ===")
    fake = 9999999999
    ad = await B.ad_mode_of(fake)
    rt = await B.route_mode_of(fake)
    print("  去广告默认: %s  ← 应为 lite" % ad)
    print("  分流默认:   %s  ← 应为 on" % rt)
    print()

    print("=== 2. 当前用户状态 ===")
    uid = 123456789
    v_ad = await B.store.get_feature_setting(uid, "adblock")
    v_rt = await B.store.get_feature_setting(uid, "routing")
    print("  DB 去广告值: %r" % v_ad)
    print("  DB 分流值:   %r" % v_rt)
    print("  生效去广告: %s" % await B.ad_mode_of(uid))
    print("  生效分流:   %s" % await B.route_mode_of(uid))
    print()

    print("=== 3. 显式关闭的用户仍保持 off ===")
    t = 8888888888
    await B.store.set_feature_setting(t, "adblock", "off")
    await B.store.set_feature_setting(t, "routing", "off")
    print("  显式 off 后 去广告: %s" % await B.ad_mode_of(t))
    print("  显式 off 后 分流:   %s" % await B.route_mode_of(t))
    async with B.store.connection() as db:
        await db.execute("DELETE FROM feature_settings WHERE user_id=?", (t,))
        await db.commit()
    print("  (已清理)")
    print()

    print("=== 4. 按钮状态 ===")
    for m in ("off", "lite"):
        label = "🛡 一键开启去广告（精简版）" if m == "off" else "🚫 关闭去广告"
        nxt = "lite" if m == "off" else "off"
        print("  当前 %-5s → 按钮「%s」回调 ad:toggle:%s" % (m, label, nxt))
    print()
    for m in ("off", "on"):
        label = "🟢 一键开启分流规则" if m == "off" else "🔴 关闭分流规则"
        nxt = "on" if m == "off" else "off"
        print("  当前 %-5s → 按钮「%s」回调 route:toggle:%s" % (m, label, nxt))

asyncio.run(main())
