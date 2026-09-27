import asyncio, sys, os
sys.path.insert(0, "/opt/subs-bot")
os.chdir("/opt/subs-bot")
import bot as B
import routing_ext as RT

async def main():
    uid = 123456789
    cur = await B.route_mode_of(uid)
    print("当前分流状态:", cur)
    print()
    print("=== 模拟开启分流（前 50 节点快速测试）===")
    for kind in ("clash", "singbox", "surge", "qx"):
        nodes = await B.mapped_nodes_for_user(uid)
        nodes = nodes[:50]
        body = B.render_nodes(nodes, kind)
        before = len(body)
        try:
            routed = RT.inject_route_rules(body, kind, "on")
            after = len(routed)
            changed = after != before
            has_rule = any(k in routed for k in ("RULE-SET", "route-cn", "rule_set", "DOMAIN-SUFFIX,cn", "geoip"))
            print("  %-10s changed=%s (%d -> %d bytes), has_rule=%s" % (kind, changed, before, after, has_rule))
        except Exception as e:
            print("  %-10s ERROR %s: %s" % (kind, type(e).__name__, e))
    print()
    print("=== 支持的格式检查 ===")
    supported = getattr(RT, "SUPPORTED_KINDS", None) or getattr(RT, "ROUTE_KINDS", None)
    print("  SUPPORTED_KINDS:", supported)
    # 看看有哪些函数
    fns = [n for n in dir(RT) if not n.startswith("_") and callable(getattr(RT, n))]
    print("  公开函数:", fns)

asyncio.run(main())
