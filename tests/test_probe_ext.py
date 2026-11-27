"""probe_ext 纯函数回归测试（本地跑，stub 掉 convert 与网络）。

覆盖：CJK 等宽表格对齐 / 地区识别 / banner 识别 / 单行 YAML / 探测配置 /
分类与统计（direct/cdn/relay/mismatch）/ 消息分段预算 / 表格渲染。
"""
import asyncio
import json
import sys
import types
from pathlib import Path

# stub convert，让 probe_ext 可以脱离 bot 环境导入
stub = types.ModuleType("convert")
stub.dedup_names = lambda nodes: nodes
stub.sanitize_nodes = lambda nodes: nodes
# 2026-11-27 P1#9：probe_ext 探测前会调用 ss2022_key_error 剔除密钥不合法的
# SS2022 节点（mihomo 会因此拒载整份探测配置）。stub 必须一并提供，
# 否则 import probe_ext 直接 ImportError，整个测试文件失效。
stub.ss2022_key_error = lambda node: ""
sys.modules["convert"] = stub

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import probe_ext as EP  # noqa: E402

PASS = 0
FAIL = 0


def ck(cond, label, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", label)
    else:
        FAIL += 1
        print("  FAIL", label, extra)


print("\n[1] CJK 等宽工具")
ck(EP.cell_width("香港") == 4, "cell_width 中文按 2 计")
ck(EP.cell_width("ab") == 2, "cell_width ASCII 按 1 计")
ck(EP.cell_width("🇭🇰") == 4, "cell_width 旗帜 emoji 按 4 计")
tr = EP.fit_cell("香港节点测试超长名称一二三四五六七八", 10)
ck(EP.cell_width(tr) <= 10, "fit_cell 截断后不超宽", f"{tr} w={EP.cell_width(tr)}")
ck(tr.endswith("…"), "fit_cell 截断带省略号")

print("\n[2] 地区与 banner 识别")
ck(EP.region_of("🇭🇰 香港 01")[0] == "HK", "国旗+中文 → HK")
ck(EP.region_of("JP-Tokyo 02")[0] == "JP", "英文关键词 → JP")
ck(EP.region_of("剩余流量：10GB")[0] in ("GB", ""), "容量词不误判为英国（宽松接受）")
ck(EP.is_banner_node({"name": "剩余流量：100GB", "server": "1.2.3.4"}), "公告名 → banner")
ck(EP.is_banner_node({"name": "x", "server": "127.0.0.1"}), "回环地址 → banner")
ck(not EP.is_banner_node({"name": "香港 01", "server": "1.2.3.4"}), "正常节点非 banner")

print("\n[3] 单行 YAML")
y = EP._node_yaml({"name": "香港 01", "type": "ss", "server": "a.com", "port": 443,
                   "cipher": "aes-128-gcm", "password": "p, w{s}"})
ck(y is not None and y.startswith("{") and y.endswith("}"), "flow 单行")
ck('"p, w{s}"' in y, "特殊字符密码被 JSON 引号包裹", y)
ck(EP._node_yaml({"name": "x", "type": "ss", "server": "a.com"}) is None, "缺 port → None")
ck(EP._node_yaml({"name": "x", "type": "unknown", "server": "a.com", "port": 1}) is None, "unknown 类型 → None")
y2 = EP._node_yaml({"name": "N", "type": "vmess", "server": "b.com", "port": 80,
                    "ws-opts": {"path": "/p"}})
ck(y2 is not None and '"path": "/p"' in y2, "dict 字段 JSON 序列化", y2)

print("\n[4] 探测配置构建")
EP.PROBE_DIR = "/tmp/probe-py-test"
items = [
    {"name": "N1", "node": {}, "yaml": EP._node_yaml({"name": "N1", "type": "ss", "server": "a.com", "port": 443, "cipher": "aes-128-gcm", "password": "p"})},
    {"name": "N2", "node": {}, "yaml": EP._node_yaml({"name": "N2", "type": "ss", "server": "b.com", "port": 8443, "cipher": "aes-128-gcm", "password": "p"})},
]
cfg = EP.build_probe_config(items)
text = cfg.read_text()
ck("port: 22000" in text and "port: 22001" in text, "listener 端口从 22000 递增")
ck(items[0]["port"] == 22000 and items[1]["port"] == 22001, "items 回填 port")
ck("proxy: \"N1\"" in text and "MATCH,DIRECT" in text, "listener 绑定节点 + 兜底规则")
ck(text.count("  - {") >= 2, "proxies 段在位")

print("\n[5] 分类与统计")
geo = {
    "1.1.1.1": {"countryCode": "US", "as": "AS13335 Cloudflare, Inc.", "isp": "Cloudflare", "org": "Cloudflare"},
    "2.2.2.2": {"countryCode": "US", "as": "AS13335 Cloudflare, Inc.", "isp": "Cloudflare", "org": "Cloudflare"},
    "8.8.8.8": {"countryCode": "US", "as": "AS15169 Google LLC", "isp": "Google", "org": "Google LLC"},
    "9.9.9.9": {"countryCode": "JP", "as": "AS2516 KDDI CORPORATION", "isp": "KDDI", "org": "KDDI"},
    "6.6.6.6": {"countryCode": "US", "as": "AS4766 Korea Telecom", "isp": "SK Broadband", "org": "SKB"},
}
results = [
    {"name": "A", "node": {"name": "US 01", "server": "e.com"}, "exit": {"ip": "1.1.1.1"}},   # e==x → direct
    {"name": "B", "node": {"name": "US 02", "server": "f.com"}, "exit": {"ip": "8.8.8.8"}},   # 入口CF → cdn
    {"name": "C", "node": {"name": "JP 01", "server": "g.com"}, "exit": {"ip": "9.9.9.9"}},   # 中转
    {"name": "D", "node": {"name": "HK 01", "server": "h.com"}, "exit": {"ip": "6.6.6.6"}},   # 家宽+落地US≠HK
    {"name": "E", "node": {"name": "HK 02", "server": "i.com"}, "exit": {"err": "timeout"}},  # 失败
]
entry_ips = {r["name"]: {"ips": ["1.1.1.1"] if r["name"] == "A" else (["2.2.2.2"] if r["name"] == "B" else []), "via": ""} for r in results}
entry_ips["A"] = {"ips": ["1.1.1.1"], "via": ""}
rows = EP._calc_rows(results, entry_ips, geo)
by = {r["name"]: r for r in rows}
ck(by["A"]["kind"] == "direct", "入口=出口 → direct")
ck(by["B"]["kind"] == "cdn", "入口命中 CDN 正则 → cdn")
ck(by["C"]["kind"] == "relay", "其他 → relay")
ck(by["E"]["kind"] == "fail", "无出口 → fail")
ck(by["D"]["residential"] is True, "出口命中家宽正则")
ck(by["D"]["mismatch"] is True, "HK 名称落地 US → mismatch")
ck(not by["C"]["mismatch"], "JP 名称落地 JP → 不符不触发")
stat = EP._calc_stat(rows)
ck(stat == {"direct": 1, "cdn": 1, "relay": 2, "mismatch": 1, "residential": 2, "fail": 1},
   "统计各档计数（KDDI/SKB 均命中家宽正则，与 Node 版一致）", json.dumps(stat))

print("\n[6] 表格渲染与分段")
data = {"ok": True, "rows": rows, "stat": stat, "total": 5, "truncated": False,
        "dns": {"doh": ["DoH 1.1.1.1"], "system": 2, "unresolved": 0}}
msgs = EP.exit_table_messages("测试订阅", data)
ck(len(msgs) == 1, "5 行一段发完", len(msgs))
m0 = msgs[0]["text"]
ck("入口 / 出口探测" in m0 and "测试订阅" in m0, "统计头含订阅名")
ck("直连 <b>1</b>" in m0 and "❌ 失败 <b>1</b>" in m0, "统计行计数正确")
ck("<pre>" in m0 and "┌" in m0 and "└" in m0, "pre 表格框线在位")
ck("← 左右滑动查看全部列" in m0, "滑动提示在位")
ck(msgs[0]["last"] is True, "单段标记 last")

# 对齐校验：每行显示宽度一致（含边框）
def disp_w(s):
    return sum(2 if ord(c) >= 0x1100 and (
        ord(c) <= 0x115F or (0x2E80 <= ord(c) <= 0xA4CF and ord(c) != 0x303F)
        or (0xAC00 <= ord(c) <= 0xD7A3) or (0xFF00 <= ord(c) <= 0xFF60)
        or (0x1F000 <= ord(c) <= 0x1FAFF)) else 1 for c in s)

pre = m0.split("<pre>")[1].split("</pre>")[0]
lines = pre.split("\n")
ws = {disp_w(l) for l in lines}
ck(len(ws) == 1, "表格每行显示宽度一致", str(sorted(ws)))
expect_w = 1 + sum(w + 3 for w in EP.EXIT_TBL_W)
ck(ws == {expect_w}, "行宽 = 列宽总和+边框", f"{ws} vs {expect_w}")

print("\n[7] 超量分段")
big_rows = []
for i in range(60):  # 截断提示按 rows 数（截断后）断言，total 是原始数
    big_rows.append({"name": f"n{i}", "node": {"name": f"节点{i:03d} 超长名称测试" * 2, "server": "s.com"},
                     "claimed": {"key": "", "flag": ""}, "eIp": "", "eGeo": None,
                     "xIp": f"10.0.{i // 256}.{i % 256}", "xGeo": None, "xCC": "",
                     "eVia": "", "kind": "relay", "mismatch": False, "residential": False})
big = {"ok": True, "rows": big_rows, "stat": EP._calc_stat(big_rows), "total": 120, "truncated": True,
       "dns": {"doh": [], "system": 0, "unresolved": 0}}
msgs2 = EP.exit_table_messages("大数据", big)
ck(len(msgs2) >= 2, "60 行长名自动分段", len(msgs2))
ck(all(len(m["text"]) < 4096 for m in msgs2), "每条 < 4096 字符")
ck(msgs2[0]["last"] is False and msgs2[-1]["last"] is True, "last 只标记末段")
ck("第 1/" in msgs2[0]["text"] and "仅查前 60" in msgs2[0]["text"], "分段序号 + 截断提示")

print(f"\n=== probe_ext pure: {PASS} passed, {FAIL} failed ===")
sys.exit(1 if FAIL else 0)
