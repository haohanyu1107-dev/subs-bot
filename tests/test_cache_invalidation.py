"""P0#3 回归：update_sub 失效 / 代次守卫 / 聚合清理。离线运行，无网络。

2026-11-27 P1#9：此前 3 个断言靠 `src.split("...")[1]` 猜位置，
`mapped_nodes_for_user(user_id)` 在 bot.py 里出现 3 次（line 2225/5356/6406），
`[1]` 取到的是**订阅详情页**那段，不是 http_agg —— 断言看错函数，
测试永远 FAIL，于是整个文件被排除在 run_all 之外，P0#3 的守卫再没人守。
现在改为按函数名精确切段。
"""
import ast, os, sys, pathlib

# 2026-11-27 P1#9：原来硬编码 /opt/subs-bot/bot.py，换个目录跑（比如补丁预览
# 目录）就永远测到老代码。改为跟随 run_all.sh 的 BOT_ROOT。
BOT = pathlib.Path(os.environ.get("BOT_ROOT", "/opt/subs-bot")) / "bot.py"
src = BOT.read_text()
tree = ast.parse(src)
ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok = ok and cond


def func_body(name):
    """按 AST 精确定位函数体源码（同级同名只取第一个定义）。"""
    for node in tree.body:
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == name:
            start = node.body[0].lineno - 1
            end = getattr(node, "end_lineno", None) or node.body[-1].end_lineno
            return "\n".join(src.splitlines()[start:end])
    return ""


# 1) invalidate_sub_cache 递增代次 + 清聚合
inv = func_body("invalidate_sub_cache")
check("invalidate_sub_cache 找到了", bool(inv))
check("invalidate 清 _AGG_CACHE", "_AGG_CACHE.clear()" in inv)
check("代次递增", "_CACHE_GEN += 1" in inv)

# 2) http_sub 写回有代次守卫
sub_http = func_body("http_sub")
check("http_sub 找到了", bool(sub_http))
check("http_sub 写回守卫", "_gen == _CACHE_GEN" in sub_http)
check("http_sub 捕获代次", "_gen = _CACHE_GEN" in sub_http)

# 3) http_agg 写回守卫（渲染前捕获代次 + 写回前比对）
agg = func_body("http_agg")
check("http_agg 找到了", bool(agg))
check("agg 捕获代次", "_gen = _CACHE_GEN" in agg)
check("agg 写回守卫", "if _gen == _CACHE_GEN" in agg)

# 4) update_sub 包装失效
check("update_sub 包装", "_update_sub_and_invalidate" in src and 'invalidate_sub_cache("update_sub:' in src)

# 5) 语法
check("AST 可解析", bool(tree))
sys.exit(0 if ok else 1)
