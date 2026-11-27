"""probe_image 回归测试（本地，stub convert）。"""
import json
import sys
import types
from pathlib import Path

stub = types.ModuleType("convert")
stub.dedup_names = lambda n: n
stub.sanitize_nodes = lambda n: n
# 2026-11-27 P1#9：probe_ext 依赖它剔除 SS2022 密钥不合法的节点，
# 缺了会 ImportError，整个测试文件失效。
stub.ss2022_key_error = lambda node: ""
sys.modules["convert"] = stub

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import probe_ext as EP   # noqa: E402
import probe_image as PI  # noqa: E402

PASS = FAIL = 0


def ck(cond, label, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", label)
    else:
        FAIL += 1
        print("  FAIL", label, extra)


geo = {
    "1.1.1.1": {"countryCode": "HK", "isp": "Alibaba", "org": "Alibaba Cloud - HK", "as": "AS45102 Alibaba"},
    "2.2.2.2": {"countryCode": "CA", "isp": "Rica Web", "org": "Rica Web Services", "as": "AS26832 Rica"},
}
results = [
    {"name": "n1", "node": {"name": "🇭🇰 香港 01", "server": "a.com"}, "exit": {"ip": "1.1.1.1"}},
    {"name": "n2", "node": {"name": "🇺🇸 美国 02", "server": "b.com"}, "exit": {"ip": "2.2.2.2"}},
    {"name": "n3", "node": {"name": "🇩🇪 德国 03", "server": "c.com"}, "exit": {"err": "timeout"}},
]
entry = {"n1": {"ips": ["1.1.1.1"], "via": "DoH"}, "n2": {"ips": [], "via": ""}}
rows = EP._calc_rows(results, entry, geo)
data = {"rows": rows, "stat": EP._calc_stat(rows), "total": 3, "truncated": False,
        "dns": {"doh": ["DoH 1.1.1.1"], "system": 1, "unresolved": 0}}

print("\n[1] payload 结构")
p = PI.probe_image_payload("测试订阅", data, rows, data["stat"], 1, 1)
ck(p["title"] == "入口 / 出口探测 · 测试订阅", "标题")
ck(len(p["sections"]) == 2, "两段表格")
s0 = p["sections"][0]
ck(s0["headers"] == ["节点", "入口 IP", "入口地区", "入口运营商", "企业", "入口 ASN"], "入口表头 6 列")
ck(len(s0["widths"]) == 6 and len(s0["maxLines"]) == 6, "widths/maxLines 对齐")
names = [r[0] for r in s0["rows"]]
ck(not any("\U0001F1E6" <= ch <= "\U0001F1FF" for n in names for ch in n), "节点名无国旗 emoji", str(names))
ck(names[0] == "香港 01", "节点名保留正文", names[0])
ck(names[1].startswith("!"), "落地不符加 ! 前缀", names[1])
cell = p["sections"][1]["rows"][1][2]
ck(isinstance(cell, dict) and isinstance(cell.get("p"), list), "出口地区是 {p:[...]}")
ck(all(isinstance(x, list) and len(x) == 2 for x in cell["p"]), "每项 [text,color]")
ck(cell["p"][0][0] == "加拿大", "地区中文名", str(cell["p"]))

print("\n[2] 判定颜色")
v_direct = PI._region_cell({"countryCode": "HK"}, "直连")
ck(v_direct["p"][1] == ["直连", "#059669"], "直连绿色", str(v_direct["p"]))
v_relay = PI._region_cell({"countryCode": "HK"}, "中转")
ck(v_relay["p"][1][1] == "#d97706", "中转橙色")
v_fail = PI._region_cell(None, "失败")
ck(v_fail["p"][1][1] == "#b91c1c", "失败红色")
ck(v_fail["p"][0][0] == "-", "无 geo 显示 -")

print("\n[3] 真实渲染（依赖 /opt/subs-bot/table_image.py，本地缺失则跳过）")
if Path(PI.TABLE_PY).exists():
    files, head = PI.render_probe_images("渲染测试", data)
    ck(len(files) >= 1, f"渲染出 {len(files)} 张图")
    ck(all(Path(f).exists() and Path(f).stat().st_size > 800 for f in files), "PNG 非空")
    ck(head and "入口 / 出口探测" in head[0], "头部文案")
    ck(any("直连" in h for h in head), "头部含统计")
    for f in files:
        Path(f).unlink(missing_ok=True)
else:
    print("  SKIP 本地无 table_image.py")

print("\n[4] 分页")
many = {"rows": [dict(rows[0], name=f"n{i}", node={"name": f"节点{i}"}) for i in range(30)],
        "stat": data["stat"], "total": 30, "truncated": True, "dns": {}}
if Path(PI.TABLE_PY).exists():
    files, head = PI.render_probe_images("分页测试", many)
    ck(len(files) == 3, f"30 行 → 3 页（实际 {len(files)}）")
    ck(any("仅查前" in " ".join(head) or "第 1/3 页" in " ".join(head) for _ in [0]), "头部含分页信息", " ".join(head))
    for f in files:
        Path(f).unlink(missing_ok=True)

print("\n[5] 探测图滚动清理（TTL + 数量封顶）")
import os as _os
import tempfile as _tf
import time as _t

with _tf.TemporaryDirectory() as _td:
    _d = Path(_td)
    _old = []
    for _i in range(2):
        _p = _d / f"probe-old-{_i}.png"
        _p.write_bytes(b"x")
        _os.utime(_p, (_t.time() - 8 * 86400, _t.time() - 8 * 86400))
        _old.append(_p)
    _fresh = []
    for _i in range(3):
        _p = _d / f"probe-new-{_i}.png"
        _p.write_bytes(b"x")
        _os.utime(_p, (_t.time() - _i * 60, _t.time() - _i * 60))
        _fresh.append(_p)
    _other = _d / "keep-me.txt"
    _other.write_bytes(b"x")
    _max = PI.IMG_KEEP_MAX
    PI.IMG_KEEP_MAX = 200
    PI._prune_img_dir(_d)
    ck(not any(p.exists() for p in _old), "超过 TTL 的探测图被删")
    ck(all(p.exists() for p in _fresh), "未过期探测图保留")
    ck(_other.exists(), "非 probe-*.png 的文件不被动")

    for _p in list(_d.glob("probe-*.png")):   # 先清场，避免 mtime 相同导致顺序不定
        _p.unlink(missing_ok=True)
    for _i in range(4):
        _p = _d / f"probe-cap-{_i}.png"
        _p.write_bytes(b"x")
        _os.utime(_p, (_t.time() - (_i + 1) * 100, _t.time() - (_i + 1) * 100))
    PI.IMG_KEEP_MAX = 2
    PI._prune_img_dir(_d)
    _left = sorted(p.name for p in _d.glob("probe-*.png"))
    ck(len(_left) == 2, f"数量封顶后只剩 2 张（实际 {len(_left)}: {_left}）")
    ck("probe-cap-0.png" in _left and "probe-cap-1.png" in _left,
       "封顶时保留最新两张", str(_left))
    PI.IMG_KEEP_MAX = _max

    try:
        PI._prune_img_dir(_d / "not-exist")
        ck(True, "目录不存在时静默返回")
    except Exception as _exc:  # noqa: BLE001
        ck(False, "目录不存在时静默返回", repr(_exc))

print(f"\n=== probe_image: {PASS} passed, {FAIL} failed ===")
sys.exit(1 if FAIL else 0)
