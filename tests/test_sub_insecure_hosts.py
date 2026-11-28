#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SUB_INSECURE_HOSTS（自签证书源站白名单）的契约。

为什么要这个开关：wb2api.haohannb.cc.cd 回的是 CN=michaelsub.ipv64.de 的自签证书，
浏览器点「继续」能看，脚本直接 TLS 失败，三条订阅（含 1282 个节点）被标不可用。
默认必须仍然校验证书；只有显式列进白名单的域名才放行，并留下 warning。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import convert as C  # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ✅ " if ok else "  ❌ ") + name + (f"  {detail}" if detail and not ok else ""))


def case_host_extract():
    print("\n[host] 从 URL 取域名")
    check("普通 https", C._url_host("https://A.Example.com/x?y=1") == "a.example.com",
          C._url_host("https://A.Example.com/x?y=1"))
    check("带端口", C._url_host("https://api.example.com:8443/sub") == "api.example.com",
          C._url_host("https://api.example.com:8443/sub"))
    check("畸形串不炸", C._url_host("not a url") == "", C._url_host("not a url"))
    check("空值不炸", C._url_host(None) == "")


def case_allow_list():
    print("\n[allow] 白名单匹配")
    saved = C.SUB_INSECURE_HOSTS
    try:
        C.SUB_INSECURE_HOSTS = frozenset({"wb2api.haohannb.cc.cd"})
        check("命中的域名 → 关校验（False）",
              C._insecure_ssl_for("https://wb2api.haohannb.cc.cd/subtop100") is False)
        check("未命中 → None（交给默认校验）",
              C._insecure_ssl_for("https://other.example.com/sub") is None)
        check("大小写不敏感",
              C._insecure_ssl_for("https://WB2API.Haohannb.CC.CD/x") is False)

        C.SUB_INSECURE_HOSTS = frozenset({"haohannb.cc.cd"})
        check("父域覆盖子域", C._insecure_ssl_for("https://wb2api.haohannb.cc.cd/x") is False)
        check("不能误伤相似域",
              C._insecure_ssl_for("https://evilhaohannb.cc.cd/x") is None,
              str(C._insecure_ssl_for("https://evilhaohannb.cc.cd/x")))

        C.SUB_INSECURE_HOSTS = frozenset({"*.example.com"})
        check("*.example.com 命中子域", C._insecure_ssl_for("https://a.example.com/x") is False)

        C.SUB_INSECURE_HOSTS = frozenset()
        check("白名单为空 → 全部走校验", C._insecure_ssl_for("https://a.example.com/x") is None)
    finally:
        C.SUB_INSECURE_HOSTS = saved


def case_warn_once():
    print("\n[warn] 放行只提醒一次")
    saved_hosts, saved_warned = C.SUB_INSECURE_HOSTS, set(C._INSECURE_WARNED)
    try:
        C.SUB_INSECURE_HOSTS = frozenset({"warn.example.com"})
        C._INSECURE_WARNED.clear()
        C._insecure_ssl_for("https://warn.example.com/a")
        first = set(C._INSECURE_WARNED)
        C._insecure_ssl_for("https://warn.example.com/b")
        check("首次放行记录域名", first == {"warn.example.com"}, str(first))
        check("第二次不重复记录", C._INSECURE_WARNED == first, str(C._INSECURE_WARNED))
    finally:
        C.SUB_INSECURE_HOSTS = saved_hosts
        C._INSECURE_WARNED.clear()
        C._INSECURE_WARNED.update(saved_warned)


def case_tls_hint():
    print("\n[hint] 证书报错要告诉人怎么办")
    hint = C._tls_help("https://wb2api.haohannb.cc.cd/subtop100")
    check("提示里带域名", "wb2api.haohannb.cc.cd" in hint, hint)
    check("提示里带环境变量名", "SUB_INSECURE_HOSTS" in hint, hint)
    check("空 URL 也有兜底文案", "该域名" in C._tls_help(""), C._tls_help(""))


def main():
    case_host_extract()
    case_allow_list()
    case_warn_once()
    case_tls_hint()
    print(f"\n=== 自签证书白名单：{len(PASS)} 通过 / {len(FAIL)} 失败 ===")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
