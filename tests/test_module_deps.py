#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拆分模块 ↔ bot 顶层的依赖契约。

六个模块（subs_admin / subs_auto / subs_guard / subs_list / subs_route /
subs_share）不 `import bot`，而是运行时用 `_b.<name>` 反向借用 bot 顶层符号
（因为生产是 `python bot.py`，模块名是 __main__，直接 import 会二次执行整份 bot）。

代价是：谁把 bot 顶层函数改名，代码照样启动，直到用户点到那个按钮才 NameError。
2026-11-27 线上「⚠️ 操作失败」就是这个形状。这个测试锁三件事：
  1) 每个模块声明的 REQUIRES_BOT 必须真的存在于 bot 模块；
  2) 源码里实际借用的名字必须已被 REQUIRES_BOT 声明（新增借用不声明 → 红）；
  3) _verify_module_deps 真的会拒绝缺失依赖（不通过就说明自检是摆设）。
"""
import os
import re
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="module-deps-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import bot  # noqa: E402
import subs_admin  # noqa: E402
import subs_auto  # noqa: E402
import subs_guard  # noqa: E402
import subs_list  # noqa: E402
import subs_route  # noqa: E402
import subs_share  # noqa: E402

MODULES = (subs_admin, subs_auto, subs_guard, subs_list, subs_route, subs_share)

FAIL = 0
OK = 0

# 借用语法：`_b.NAME` / `getattr(_b, "NAME")` / `L("NAME")` / `_parent("NAME")`
PATTERNS = (
    re.compile(r"_b\.([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r'getattr\(_b,\s*"([A-Za-z_][A-Za-z0-9_]*)"'),
    re.compile(r'\bL\("([A-Za-z_][A-Za-z0-9_]*)"\)'),
    re.compile(r'\b_parent\("([A-Za-z_][A-Za-z0-9_]*)"\)'),
)
# 借用辅助函数自身的实现细节，不算「借 bot 的符号」
IGNORE = {"bot_module", "get", "items", "keys", "values"}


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


def borrowed(mod) -> set[str]:
    src = open(mod.__file__, encoding="utf-8").read()
    out = set()
    for pat in PATTERNS:
        out |= set(pat.findall(src))
    return out - IGNORE


def main() -> int:
    here = sys.modules[bot.__name__]

    for mod in MODULES:
        declared = tuple(getattr(mod, "REQUIRES_BOT", ()))
        missing_attr = [n for n in declared if not hasattr(mod, "REQUIRES_BOT")]
        check(f"{mod.__name__}: 声明了 REQUIRES_BOT", not missing_attr, str(missing_attr))

        absent = [n for n in declared if not hasattr(here, n)]
        check(f"{mod.__name__}: 声明的依赖在 bot 顶层都存在", not absent, f"缺失: {absent}")

        actual = borrowed(mod)
        undeclared = sorted(actual - set(declared))
        check(f"{mod.__name__}: 实际借用全部已声明", not undeclared,
              f"未声明: {undeclared}（实际借用: {sorted(actual)}）")

    # 反向：声明了却没人借 —— 只是噪音，但说明清单在腐化
    stale = []
    for mod in MODULES:
        unused = set(getattr(mod, "REQUIRES_BOT", ())) - borrowed(mod)
        if unused:
            stale.append(f"{mod.__name__}: {sorted(unused)}")
    check("REQUIRES_BOT 没有僵尸条目", not stale, "\n     ".join(stale))

    # 自检函数本身要真能拦住缺失
    class FakeMod:
        __name__ = "fake_mod"
        REQUIRES_BOT = ("totally_missing_symbol_xyz",)

    raised = False
    try:
        bot._verify_module_deps([FakeMod])
    except RuntimeError as exc:
        raised = "totally_missing_symbol_xyz" in str(exc)
    check("_verify_module_deps 拒绝缺失依赖", raised)

    # bot 模块自己必须能通过自检（导入时已经跑过一次，这里显式再确认）
    try:
        bot._verify_module_deps()
        check("bot 导入时自检通过", True)
    except RuntimeError as exc:
        check("bot 导入时自检通过", False, str(exc))

    print(f"\n=== 模块依赖契约: {OK} 通过 / {FAIL} 失败 ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
