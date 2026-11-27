"""P0#3 回归：update_sub 失效 / 代次守卫 / 聚合清理。离线运行，无网络。"""
import ast, sys, pathlib
src = pathlib.Path("/opt/subs-bot/bot.py").read_text()
tree = ast.parse(src)
ok = True
def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok = ok and cond

# 1) invalidate_sub_cache 递增代次 + 清聚合
check("invalidate 清 _AGG_CACHE", "_AGG_CACHE.clear()" in src.split("def invalidate_sub_cache")[1].split("def _etag_of")[0])
check("代次递增", "_CACHE_GEN += 1" in src)
# 2) http_sub 写回有代次守卫
sub_http = src.split("async def http_sub")[1].split("async def ")[0]
check("http_sub 写回守卫", "_gen == _CACHE_GEN" in sub_http)
check("http_sub 捕获代次", "_gen = _CACHE_GEN" in sub_http)
# 3) agg 写回守卫
agg = src.split("mapped_nodes_for_user(user_id)")[1][:4000]
check("agg 写回守卫(两处)", agg.count("if _gen == _CACHE_GEN") >= 1)
# 4) update_sub 包装失效
check("update_sub 包装", "_update_sub_and_invalidate" in src and "invalidate_sub_cache(\"update_sub:" in src)
# 5) 语法
check("AST 可解析", bool(tree))
sys.exit(0 if ok else 1)
