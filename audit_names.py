#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""静态「未定义名」审计：找出所有可能 NameError 的全局引用。

背景：2026-11-27 把 bot.py 的函数搬到 subs_list.py 时漏搬 import，
线上表现为「📦 订阅列表」回「⚠️ 操作失败」。pyflakes 当时被两条
star-import 的 43 条 may-be-undefined 噪音盖住，没能定位。

这个脚本不依赖 pyflakes：自己做作用域分析，把「load 了但任何作用域
都绑不到、也不是 builtins」的名字全部列出来。零依赖，可当 CI 门禁。

用法: python audit_names.py [目录，默认当前目录]
退出码: 0 = 干净, 1 = 有可疑未定义名
"""
from __future__ import annotations

import ast
import builtins
import sys
from pathlib import Path

BUILTINS = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__",
                                 "__spec__", "__loader__", "__builtins__", "__debug__"}


class Scope:
    def __init__(self, kind: str, parent: "Scope | None" = None):
        self.kind = kind            # module | function | class | comprehension
        self.parent = parent
        self.names: set[str] = set()
        self.globals: set[str] = set()
        self.nonlocals: set[str] = set()


def _target_names(node: ast.AST, out: set[str]) -> None:
    """收集赋值目标里的名字（支持 tuple/list/starred/Attribute 忽略）。"""
    if isinstance(node, ast.Name):
        out.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for e in node.elts:
            _target_names(e, out)
    elif isinstance(node, ast.Starred):
        _target_names(node.value, out)
    elif isinstance(node, ast.Subscript):
        _target_names(node.value, out)


def _bind_from_stmt(stmt: ast.stmt, out: set[str]) -> None:
    """语句在「当前作用域」里绑定了哪些名字（不进入嵌套 function/class）。"""
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        out.add(stmt.name)
        for d in stmt.decorator_list:
            _bind_from_stmt_expr(d, out)
        return
    if isinstance(stmt, ast.Assign):
        for t in stmt.targets:
            _target_names(t, out)
    elif isinstance(stmt, ast.AnnAssign):
        _target_names(stmt.target, out)
    elif isinstance(stmt, ast.AugAssign):
        _target_names(stmt.target, out)
    elif isinstance(stmt, ast.For) or isinstance(stmt, ast.AsyncFor):
        _target_names(stmt.target, out)
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            if item.optional_vars is not None:
                _target_names(item.optional_vars, out)
    elif isinstance(stmt, ast.Try):
        for h in stmt.handlers:
            if h.name:
                out.add(h.name)
    elif isinstance(stmt, ast.Import):
        for a in stmt.names:
            out.add(a.asname or a.name.split(".")[0])
    elif isinstance(stmt, ast.ImportFrom):
        for a in stmt.names:
            if a.name != "*":
                out.add(a.asname or a.name)
    elif isinstance(stmt, ast.Global):
        out.update(stmt.names)
    elif isinstance(stmt, ast.Nonlocal):
        out.update(stmt.names)
    elif isinstance(stmt, ast.Match):
        for case in stmt.cases:
            for n in ast.walk(case.pattern):
                if isinstance(n, ast.MatchAs) and n.name:
                    out.add(n.name)
                elif isinstance(n, ast.MatchStar) and n.name:
                    out.add(n.name)
                elif isinstance(n, ast.MatchMapping) and n.rest:
                    out.add(n.rest)


def _bind_from_stmt_expr(expr: ast.AST, out: set[str]) -> None:
    for n in ast.walk(expr):
        if isinstance(n, ast.NamedExpr):
            _target_names(n.target, out)


def _walk_shallow(node: ast.AST):
    """像 ast.walk，但不钻进嵌套 def/class（否则内层 nonlocal 会污染外层作用域）。"""
    stack = [node]
    while stack:
        n = stack.pop()
        if n is not node and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield n
        stack.extend(ast.iter_child_nodes(n))


def _iter_child_blocks(st: ast.stmt):
    """列出语句内部嵌套的语句块（进入 if/for/while/with/try/match，不进入 def/class）。"""
    if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(st, ast.If):
        yield st.body; yield st.orelse
    elif isinstance(st, (ast.For, ast.AsyncFor, ast.While)):
        yield st.body; yield st.orelse
    elif isinstance(st, (ast.With, ast.AsyncWith)):
        yield st.body
    elif isinstance(st, ast.Try):
        yield st.body; yield st.orelse; yield st.finalbody
        for h in st.handlers:
            yield h.body
    elif isinstance(st, ast.Match):
        for case in st.cases:
            yield case.body


def collect_scope(node, parent: Scope) -> Scope:
    """为一棵函数/类建作用域，并把体内所有绑定（含嵌套块）收到本作用域。"""
    kind = "class" if isinstance(node, ast.ClassDef) else "function"
    sc = Scope(kind, parent)
    args = getattr(node, "args", None)
    if args is not None:
        for a in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
            sc.names.add(a.arg)
        if args.vararg:
            sc.names.add(args.vararg.arg)
        if args.kwarg:
            sc.names.add(args.kwarg.arg)
    def walk_bindings(stmts):
        for st in stmts:
            _bind_from_stmt(st, sc.names)
            for block in _iter_child_blocks(st):
                walk_bindings(block)
            for n in ([] if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else _walk_shallow(st)):
                if isinstance(n, ast.Global):
                    sc.globals.update(n.names)
                elif isinstance(n, ast.Nonlocal):
                    sc.nonlocals.update(n.names)
                elif isinstance(n, ast.NamedExpr):
                    _target_names(n.target, sc.names)
                elif isinstance(n, ast.Lambda):
                    for a in list(n.args.posonlyargs) + list(n.args.args) + list(n.args.kwonlyargs):
                        sc.names.add(a.arg)
                    if n.args.vararg:
                        sc.names.add(n.args.vararg.arg)
                    if n.args.kwarg:
                        sc.names.add(n.args.kwarg.arg)

    walk_bindings(node.body)
    return sc


def resolve(name: str, sc: Scope) -> bool:
    cur = sc
    while cur is not None:
        if name in cur.globals or name in cur.nonlocals:
            cur = cur.parent
            continue
        if name in cur.names:
            return True
        cur = cur.parent
    return name in BUILTINS


def check_module(path: Path) -> list[tuple[int, str, str]]:
    src = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        return [(exc.lineno or 0, "<syntax>", f"SyntaxError: {exc.msg}")]
    module = Scope("module")

    def bind_block(stmts):
        """模块级绑定也要进 if/try/for 块里收（别名常在 try/except 里赋值）。"""
        for st in stmts:
            _bind_from_stmt(st, module.names)
            for block in _iter_child_blocks(st):
                bind_block(block)
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for n in _walk_shallow(st):
                if isinstance(n, ast.NamedExpr):
                    _target_names(n.target, module.names)
                elif isinstance(n, ast.Lambda):
                    for a in list(n.args.posonlyargs) + list(n.args.args) + list(n.args.kwonlyargs):
                        module.names.add(a.arg)

    bind_block(tree.body)
    findings: list[tuple[int, str, str]] = []

    def visit(node: ast.AST, sc: Scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            child = collect_scope(node, sc)
            # 装饰器/默认值/注解在「外层作用域」求值
            for d in node.decorator_list:
                visit(d, sc)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args
                for d in list(args.defaults) + [d for d in args.kw_defaults if d]:
                    visit(d, sc)
                for a in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
                    if a.annotation:
                        visit(a.annotation, sc)
            for stmt in node.body:
                visit(stmt, child)
            return
        if isinstance(node, ast.Lambda):
            lsc = Scope("function", sc)
            for a in list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs):
                lsc.names.add(a.arg)
            if node.args.vararg:
                lsc.names.add(node.args.vararg.arg)
            if node.args.kwarg:
                lsc.names.add(node.args.kwarg.arg)
            for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d]:
                visit(d, sc)
            visit(node.body, lsc)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            csc = Scope("comprehension", sc)
            for gen in node.generators:
                for n in ast.walk(gen.target):
                    if isinstance(n, ast.Name):
                        csc.names.add(n.id)
                visit(gen.iter, sc if gen is node.generators[0] else csc)
                for cond in gen.ifs:
                    visit(cond, csc)
            if isinstance(node, ast.DictComp):
                visit(node.key, csc); visit(node.value, csc)
            else:
                visit(node.elt, csc)
            return
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and not resolve(node.id, sc):
                findings.append((node.lineno, node.id, path.name))
            return
        for child in ast.iter_child_nodes(node):
            visit(child, sc)

    for stmt in tree.body:
        visit(stmt, module)
    return findings


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    skip_dirs = {".venv", "archive", "__pycache__", "tests", ".git", "data", "versions"}
    files = [p for p in sorted(root.glob("*.py"))
             if p.is_file() and not any(part in skip_dirs for part in p.parts)]
    total = 0
    for f in files:
        for lineno, name, fname in check_module(f):
            total += 1
            print(f"{fname}:{lineno}: undefined name '{name}'")
    print(f"-- 扫描 {len(files)} 个模块，可疑未定义名 {total} 处")
    return 0 if total == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
