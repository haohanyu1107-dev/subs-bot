#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""2026-12-26: anytls+Reality 参数保留 & Clash 正文条数与 X-Node-Count 一致。

事故：合集 460 条，Sub-Store ClashMeta 渲染静默丢掉 anytls+reality 那条 → 正文 459；
聚合 2000 条正文 1976（丢 24 条 mieru）。计数取自节点列表，与正文脱节。
本文件锁定：
  [1] convert.parse_share_link 保留 anytls 的 pbk/sid → reality-opts；
  [2] to_clash 输出含 reality-opts；node_to_share 回写 pbk/sid/fp；
  [3] bot._clash_proxy_count 对块式/流式正文都能数对；
  [4] bot._CLASH_DROP_TYPES 含 ninja + mieru，http_agg/http_collect 先剔除再计数。
"""
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="anytls-reality-")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("BOT_TOKEN", "TEST:NO-SEND")
os.environ.setdefault("ALLOWED_USER_IDS", "8599860611")
os.environ.setdefault("SUBSTORE_URL", "http://127.0.0.1:18990")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import convert as C  # noqa: E402
import bot as B  # noqa: E402

PBK = "vg1lHfQtIEvhh7xqAotkfGp_AQU0lYGNpooc40YoFQY"
SID = "afcd9c9cf3ade446"
URI = ("anytls://ZGVmYXVsdHBhc3N3b3JkMTIz@47.181.26.122:20004/?sni=addons.mozilla.org"
       f"&fp=chrome&insecure=1&pbk={PBK}&sid={SID}#anytls-nat5")

n = C.parse_share_link(URI)
assert n and n["type"] == "anytls", n
assert n.get("reality-opts") == {"public-key": PBK, "short-id": SID}, n.get("reality-opts")
assert n.get("client-fingerprint") == "chrome"
assert n.get("skip-cert-verify") is True and n.get("sni") == "addons.mozilla.org"

y = C.to_clash([n])
assert "type: anytls" in y and "reality-opts:" in y and PBK in y and SID in y, "to_clash must keep anytls reality-opts"

rebuilt = C.node_to_share(n)
assert f"pbk={PBK}" in rebuilt and f"sid={SID}" in rebuilt and "fp=chrome" in rebuilt, rebuilt
assert C.parse_share_link(rebuilt)["reality-opts"]["public-key"] == PBK

plain = C.parse_share_link("anytls://pw@example.invalid:443/?sni=a.example#p")
assert plain and "reality-opts" not in plain, "no pbk -> no reality-opts"
assert "pbk=" not in C.node_to_share(plain)

body = C.to_clash([n, plain])
assert B._clash_proxy_count(body) == 2, B._clash_proxy_count(body)

flow = ('proxies:\n  - {"name":"a","type":"anytls"}\n  - {"name":"b","type":"vless"}\n'
        'proxy-groups:\n  - {"name":"g","proxies":["a"]}\n')
assert B._clash_proxy_count(flow) == 2, B._clash_proxy_count(flow)
assert B._clash_proxy_count('proxies:\n  - {"name":"a","type":"anytls"}\n') == 1
assert B._clash_proxy_count('proxies:\n  - {name: "a", type: "ss"}\n  - {name: "b", type: "ss"}\n') == 2

assert B._CLASH_DROP_TYPES == ("ninja", "mieru")
assert all(t not in B._CLASH_DROP_TYPES for t in ("anytls", "vless", "hysteria2", "tuic", "ss", "vmess", "trojan"))
print("anytls reality + clash count: assertions passed")
