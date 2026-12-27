#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""国内真实延迟测试（speed_real.py）的可证伪契约。

用户口径很明确：这里的数字是**延迟**，不是带宽。所以测试要钉住三件事——
  1) curl -w 只解析 4 个字段，204/200/206 才算测到，其它状态码与 curl 退出码各自有话说；
  2) 每个节点采样多次取最小值（抖动尖峰不该判死一条好节点），换目标采样不作数；
  3) 报告按延迟升序、分档边界写死、小结只挑最低延迟那条。

网络与 mihomo 全部打桩，测试本身不出网。
"""
import asyncio
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import speed_real as SPR  # noqa: E402
import subs_features as F  # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ✅ " if ok else "  ❌ ") + name + (f"  {detail}" if detail and not ok else ""))


def case_sample_parse():
    print("\n[1] curl -w 样本解析")
    s = SPR._parse_curl_sample("204 0.086123 0.086500 0")
    check("四个字段都解析出来", s["code"] == 204
          and abs(s["ttfb"] - 0.086123) < 1e-9
          and abs(s["total"] - 0.0865) < 1e-9, str(s))
    check("真实 curl 带换行也能解析", SPR._parse_curl_sample("\n206 0.12 0.20 1024\n")["code"] == 206)
    check("空输入 → 全 0", SPR._parse_curl_sample("") == {"code": 0, "ttfb": 0.0, "total": 0.0, "size": 0})
    check("垃圾输入 → 全 0（不抛）", SPR._parse_curl_sample("hello world")["code"] == 0)
    check("字段不足 → 全 0", SPR._parse_curl_sample("204 0.1")["code"] == 0)
    check("末尾夹着代理报错文字时取最后 4 段", SPR._parse_curl_sample(
        "curl: (28) timeout\n204 0.09 0.09 0")["code"] == 204)


def case_judge():
    print("\n[2] 样本判定：204/200/206 才算测到延迟")
    ok, why = SPR._judge_sample({"code": 204, "ttfb": 0.086}, 0)
    check("204 → 有效", ok and why == "", why)

    ok, why = SPR._judge_sample({"code": 206, "ttfb": 0.4}, 0)
    check("206（镜像兜底目标）→ 有效", ok, why)

    ok, why = SPR._judge_sample({"code": 200, "ttfb": 0.95}, 0)
    check("200 也算通（部分目标回 200）", ok, why)

    ok, why = SPR._judge_sample({"code": 403, "ttfb": 0.0}, 0)
    check("403 → HTTP 403", (not ok) and "403" in why, why)

    ok, why = SPR._judge_sample({"code": 0, "ttfb": 0.0}, 28)
    check("rc=28 → 连接超时", (not ok) and "超时" in why, why)

    ok, why = SPR._judge_sample({"code": 0, "ttfb": 0.0}, 6)
    check("rc=6 → 域名解析失败", (not ok) and "域名" in why, why)

    ok, why = SPR._judge_sample({"code": 0, "ttfb": 0.0}, 7)
    check("rc=7 → 连接被拒绝", (not ok) and "拒绝" in why, why)

    ok, why = SPR._judge_sample({"code": 0, "ttfb": 0.0}, 35)
    check("rc=35 → TLS 握手失败", (not ok) and "TLS" in why, why)

    ok, why = SPR._judge_sample({"code": 0, "ttfb": 0.0}, 0)
    check("无返回码无状态 → 无响应", (not ok) and "无响应" in why, why)

    ok, why = SPR._judge_sample({"code": 204, "ttfb": 0.0}, 0)
    check("204 但首字节耗时为 0 → 判解析失败", (not ok) and "首字节" in why, why)


def case_format_helpers():
    print("\n[3] 格式化与分档")
    check("86.4 → 86 ms", F.fmt_latency(86.4) == "86 ms", F.fmt_latency(86.4))
    check("999 → 999 ms", F.fmt_latency(999) == "999 ms", F.fmt_latency(999))
    check("1000 → 1.0 s", F.fmt_latency(1000) == "1.0 s", F.fmt_latency(1000))
    check("1500 → 1.5 s", F.fmt_latency(1500) == "1.5 s", F.fmt_latency(1500))
    check("None → —", F.fmt_latency(None) == "—")
    check("120 ms 🟢", F.latency_grade(120) == "🟢", F.latency_grade(120))
    check("121 ms 🟡", F.latency_grade(121) == "🟡", F.latency_grade(121))
    check("250 ms 🟡", F.latency_grade(250) == "🟡", F.latency_grade(250))
    check("251 ms 🟠", F.latency_grade(251) == "🟠", F.latency_grade(251))
    check("500 ms 🟠", F.latency_grade(500) == "🟠", F.latency_grade(500))
    check("501 ms 🔴", F.latency_grade(501) == "🔴", F.latency_grade(501))
    check("None 🔴", F.latency_grade(None) == "🔴")


def case_report():
    print("\n[4] 报告：按延迟升序，不是按速率")
    slow = F.ProbeResult("🇭🇰 香港 C", "trojan", "h3", 443, True, 240.0)
    fast = F.ProbeResult("🇯🇵 日本 A", "ss", "j1", 443, True, 62.0)
    mid = F.ProbeResult("🇸🇬 新加坡 B", "vmess", "s1", 443, True, 130.0)
    dead = F.ProbeResult("🇺🇸 美国 D", "ss", "u1", 443, False, None, "连接超时")
    text = F.format_probe_report([slow, fast, mid, dead], mode="real")
    # 2026-12-05 修：代码标题已改为「📶 真实延迟测试 · 可达 N / 失败 N」，
    # 且注明是经 mihomo 访问国际端点（不是国内目标），断言跟着对齐。
    check("标题写明「真实延迟测试」", "真实延迟测试" in text, text)
    check("标题写明国际端点口径", "国际" in text, text)
    check("可达/失败计数", "可达 3 / 失败 1" in text, text)
    i_fast, i_mid, i_slow = text.find("日本"), text.find("新加坡"), text.find("香港")
    check("按延迟升序排列", 0 <= i_fast < i_mid < i_slow, f"{i_fast},{i_mid},{i_slow}")
    check("每行带毫秒数", "62 ms" in text and "130 ms" in text and "240 ms" in text, text)
    check("失败行标出原因", "失败" in text and "连接超时" in text, text)
    check("末尾给最低/中位", "最低 62 ms" in text and "中位" in text, text)
    check("不再出现带宽单位", "MB/s" not in text and "KB/s" not in text, text)

    check("没有节点时给提示", F.format_probe_report([], mode="real") == "没有可测试的节点。")


def case_summary_line():
    print("\n[5] 一行小结：只挑最低延迟")
    fast = F.ProbeResult("🇯🇵 日本 A", "ss", "j1", 443, True, 62.0)
    slow = F.ProbeResult("🇭🇰 香港 C", "trojan", "h3", 443, True, 240.0)
    dead = F.ProbeResult("🇺🇸 美国 D", "ss", "u1", 443, False, None, "连接超时")
    line = F.latency_summary_line([slow, fast, dead])
    check("挑最快的那条", "日本" in line and "62 ms" in line, line)
    check("前缀是 📶 而不是 🚀", line.startswith("📶 "), line)
    check("全失败时返回空串", F.latency_summary_line([dead]) == "")


def case_targets():
    print("\n[6] 探测目标：默认国内 204 端点")
    urls = SPR.latency_urls()
    check("默认第一个是 vivo generate_204", urls[0] == "http://wifi.vivo.com.cn/generate_204", urls[0])
    check("默认目标里没有境外域名", all("gstatic" not in u and "google" not in u for u in urls), str(urls))
    check("至少 3 个候选", len(urls) >= 3, str(len(urls)))
    old = os.environ.get("LATENCY_URLS")
    os.environ["LATENCY_URLS"] = "http://a.example/204, http://b.example/204"
    try:
        check("LATENCY_URLS 覆盖生效",
              SPR.latency_urls() == ("http://a.example/204", "http://b.example/204"),
              str(SPR.latency_urls()))
    finally:
        if old is None:
            os.environ.pop("LATENCY_URLS", None)
        else:
            os.environ["LATENCY_URLS"] = old


def case_measure_min_of_samples():
    print("\n[7] 每节点多次采样取最小值，且固定同一个目标")
    calls = {"n": 0, "urls": []}
    seq = [0.30, 0.42, 0.28]  # 三次采样，最小是 280 ms

    async def fake_curl(port, url, timeout):
        calls["n"] += 1
        calls["urls"].append(url)
        return {"code": 204, "ttfb": seq[(calls["n"] - 1) % len(seq)], "total": 0.0, "size": 0}, 0, ""

    real = SPR._curl_latency
    SPR._curl_latency = fake_curl
    try:
        ok, ms, err, url = asyncio.get_event_loop().run_until_complete(
            SPR._measure_node(12345, 6, samples=3))
    finally:
        SPR._curl_latency = real
    check("测到延迟", ok and err == "", err)
    check("取三次里的最小值 280 ms", ms == 280.0, str(ms))
    check("采样 3 次", calls["n"] == 3, str(calls["n"]))
    check("三次都用同一个目标（换目标不可比）", len(set(calls["urls"])) == 1, str(calls["urls"]))
    check("记录命中的目标", url == SPR.latency_urls()[0], url)


def case_fallback_on_dead_target():
    print("\n[8] 首个目标不通时换下一个")
    seen = []

    async def fake_curl(port, url, timeout):
        seen.append(url)
        if len(seen) == 1:
            return {"code": 0, "ttfb": 0.0, "total": 0.0, "size": 0}, 6, "域名解析失败"
        return {"code": 204, "ttfb": 0.12, "total": 0.0, "size": 0}, 0, ""

    real = SPR._curl_latency
    SPR._curl_latency = fake_curl
    try:
        ok, ms, err, url = asyncio.get_event_loop().run_until_complete(
            SPR._measure_node(12345, 6, samples=1))
    finally:
        SPR._curl_latency = real
    check("换目标后测到", ok and err == "", err)
    check("延迟来自第二个目标", ms == 120.0, str(ms))
    check("命中目标随之更新", url == SPR.latency_urls()[1], url)


def case_probe_batching():
    print("\n[9] 分批 + 不给被过滤的节点丢结果")
    nodes = [{"name": f"n{i}", "type": "ss", "server": f"1.1.1.{i}", "port": 443} for i in range(1, 6)]
    batches = []

    async def fake_batch(chunk, timeout, samples):
        batches.append([n["name"] for n in chunk])
        out = []
        for n in chunk:
            # 故意漏掉 n2，模拟 to_clash 把它过滤掉
            if n["name"] == "n2":
                continue
            out.append(F.ProbeResult(n["name"], "ss", "1.1.1.1", 443, True, 100.0))
        return out

    real = SPR._probe_batch
    SPR._probe_batch = fake_batch
    try:
        results = asyncio.get_event_loop().run_until_complete(
            SPR.latency_probe(nodes, batch=2, samples=2))
    finally:
        SPR._probe_batch = real
    check("按 batch=2 切成 3 批", [len(b) for b in batches] == [2, 2, 1], str(batches))
    check("结果不丢节点（5 个）", len(results) == 5, str(len(results)))
    dropped = [r for r in results if r.node_name == "n2"]
    check("被过滤的节点补「格式不支持」", bool(dropped) and dropped[0].error == "格式不支持",
          str(dropped))
    check("probe_mode 需要的 available() 存在", isinstance(SPR.available(), bool))
    check("旧名 real_probe / speed_probe 仍可用",
          asyncio.iscoroutinefunction(SPR.real_probe) and asyncio.iscoroutinefunction(SPR.speed_probe))


def case_error_text():
    print()
    print("[error] 失败行的错误文案")
    check("按返回码给出的人话原样保留", F.short_error("服务端空响应") == "服务端空响应")
    check("去掉 curl 原文前缀",
          F.short_error("服务端空响应: curl: (52) Empty reply from server") == "服务端空响应: Empty reply…",
          repr(F.short_error("服务端空响应: curl: (52) Empty reply from server")))
    long = "连接超时: curl: (28) Connection timed out after 6001 milliseconds"
    short = F.short_error(long, 26)
    check("超宽时截断并补省略号", short.endswith("…") and F._disp_width(short) <= 26,
          f"{short!r} 宽 {F._disp_width(short)}")
    check("截断不切出半句 curl 记号", "(5" not in short and "curl:" not in short, repr(short))
    check("空错误不炸", F.short_error(None) == "")
    judge = SPR._judge_sample({"code": 0, "ttfb": 0.0, "total": 0.0, "size": 0}, 52)
    check("rc=52 只给一句人话（不再拼 curl 原文）", judge == (False, "服务端空响应"), str(judge))
    res = [F.ProbeResult("坏节点", "vless", "1.2.3.4", 443, False, None,
                         "服务端空响应: curl: (52) Empty reply from server")]
    report = F.format_probe_report(res, mode="real")
    line = [ln for ln in report.splitlines() if "坏节点" in ln][0]
    check("报告失败行不再出现 curl 原文", "curl:" not in line and "(5)" not in line, line)
    check("报告失败行仍标红并给出原因", line.startswith("🔴") and "服务端空响应" in line, line)


def main():
    case_sample_parse()
    case_judge()
    case_format_helpers()
    case_report()
    case_summary_line()
    case_targets()
    case_measure_min_of_samples()
    case_fallback_on_dead_target()
    case_probe_batching()
    case_error_text()
    print(f"\n真实延迟测试：{len(PASS)} 通过 / {len(FAIL)} 失败")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
