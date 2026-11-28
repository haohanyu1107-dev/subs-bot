#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""国内真实测速（speed_real.py）与速率渲染的可证伪契约。

这一层最容易被「看起来能跑」骗过去：curl 的 -w 输出解析错一位，报告里就会拿
首字节耗时冒充速率；测速源忽略 Range 返回 200 全量时，报告会显示一个漂亮但
完全虚假的数字。所以这里逐条钉住判定规则，网络与 mihomo 全部打桩：
  1) _parse_curl_sample 只认 5 个字段，垃圾输入一律返回全 0；
  2) _judge_sample：206 + 足够字节才算有效；200 = 测速源忽略 Range，必须拒；
     超时(rc=28) 但已下够字节 → 仍采用（慢节点也能量出速率）；
  3) fmt_speed / speed_grade 分档边界；
  4) format_probe_report(mode="speed") 按速率降序，而不是按延迟；
  5) _probe_batch 把速率/字节数/命中 URL 原样透传进 ProbeResult，并清理临时目录；
  6) speed_probe 分批、并给被过滤掉的节点补「格式不支持」，报告不丢节点。
"""
import asyncio
import os
import sys
import tempfile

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
    s = SPR._parse_curl_sample("206 0.421 1.873 4451234.5 8388608")
    check("五个字段都解析出来", s["code"] == 206 and s["size"] == 8388608
          and abs(s["bps"] - 4451234.5) < 1e-6 and abs(s["ttfb"] - 0.421) < 1e-9, str(s))
    check("真实 curl 带换行也能解析", SPR._parse_curl_sample("\n206 0.1 1.0 999.0 300000\n")["code"] == 206)
    check("空输入 → 全 0", SPR._parse_curl_sample("")["code"] == 0
          and SPR._parse_curl_sample("")["size"] == 0)
    check("垃圾输入 → 全 0（不抛）", SPR._parse_curl_sample("hello world")["bps"] == 0.0)
    check("字段不足 → 全 0", SPR._parse_curl_sample("206 0.1")["code"] == 0)
    check("末尾是代理报错文字时取最后 5 段", SPR._parse_curl_sample(
        "curl: (28) timeout\n206 0.2 2.0 1048576.0 8388608")["size"] == 8388608)


def case_judge():
    print("\n[2] 样本判定：只有真下到数据才算速率")
    big = {"code": 206, "size": SPR.SPEED_MIN_BYTES + 1, "bps": 3.5 * 1024 * 1024, "ttfb": 0.2}
    ok, why = SPR._judge_sample(big, 0, 12)
    check("206 + 足够字节 → 有效", ok and why == "")

    ok, why = SPR._judge_sample({"code": 200, "size": 20 * 1024 * 1024, "bps": 1e7}, 0, 12)
    check("200（忽略 Range）→ 拒绝且说明原因", (not ok) and "Range" in why, why)

    ok, why = SPR._judge_sample({"code": 403, "size": 0, "bps": 0.0}, 22, 12)
    check("403 → HTTP 403", (not ok) and "403" in why, why)

    ok, why = SPR._judge_sample({"code": 0, "size": 0, "bps": 0.0}, 28, 12)
    check("超时且没数据 → 连接超时", (not ok) and "超时" in why, why)

    ok, why = SPR._judge_sample(dict(big), 28, 12)
    check("超时但已下够字节 → 仍采用（慢节点也能量出速率）", ok, why)

    ok, why = SPR._judge_sample({"code": 206, "size": 1024, "bps": 512.0}, 28, 12)
    check("206 但样本过小 + 超时 → 速度过低/中断", (not ok) and "速度过低" in why, why)

    ok, why = SPR._judge_sample({"code": 206, "size": 100, "bps": 1.0}, 0, 12)
    check("206 但样本过小 → 样本过小", (not ok) and "样本过小" in why, why)

    ok, why = SPR._judge_sample({"code": 206, "size": SPR.SPEED_MIN_BYTES, "bps": 0.0}, 0, 12)
    check("速率解析为 0 → 拒", (not ok) and "速率" in why, why)


def case_render():
    print("\n[3] 速率格式化与分档")
    check("500 KB/s", F.fmt_speed(500 * 1024) == "500 KB/s", F.fmt_speed(500 * 1024))
    check("4.20 MB/s", F.fmt_speed(4.2 * 1024 * 1024) == "4.20 MB/s", F.fmt_speed(4.2 * 1024 * 1024))
    check("None → —", F.fmt_speed(None) == "—")
    check("0 → —", F.fmt_speed(0) == "—")
    check("9 MB/s 🟢", F.speed_grade(9 * 1024 * 1024) == "🟢")
    check("3 MB/s 🟡", F.speed_grade(3 * 1024 * 1024) == "🟡")
    check("1 MB/s 🟠", F.speed_grade(1 * 1024 * 1024) == "🟠")
    check("无速率 🔴", F.speed_grade(None) == "🔴")

    slow = F.ProbeResult("慢节点", "vmess", "a.example", 443, True, 30.0, "",
                         down_bps=1.2 * 1024 * 1024, bytes_down=900000)
    fast = F.ProbeResult("快节点", "trojan", "b.example", 443, True, 180.0, "",
                         down_bps=9.5 * 1024 * 1024, bytes_down=8388608)
    dead = F.ProbeResult("死节点", "ss", "c.example", 8388, False, None, "连接超时")
    report = F.format_probe_report([slow, dead, fast], mode="speed")
    check("标题写明国内源真实网速", "真实网速测试（国内源）" in report)
    check("成功/失败计数正确", "成功 2 / 失败 1" in report)
    check("按速率降序：快的排前面", report.index("快节点") < report.index("慢节点"))
    check("报告里出现 MB/s 速率", "9.50 MB/s" in report and "1.20 MB/s" in report)
    check("失败节点带原因", "死节点" in report and "连接超时" in report)
    check("含最快/中位统计", "最快" in report and "中位" in report)

    line = F.speed_summary_line([slow, fast])
    check("小结取最快节点", "快节点" in line and "9.50 MB/s" in line, line)
    check("没测到速率时小结为空", F.speed_summary_line([dead]) == "")


def case_batch_passthrough():
    print("\n[4] _probe_batch 把速率透传进 ProbeResult")
    nodes = [{"name": "n1", "type": "vmess", "server": "1.2.3.4", "port": 443}]
    saved = (SPR._clash_proxies, SPR._write_config, SPR._pick_port_base,
             SPR._wait_port, SPR._probe_node, SPR.asyncio.create_subprocess_exec)

    class FakeProc:
        returncode = None

        def kill(self):
            self.returncode = -9

        async def wait(self):
            self.returncode = 0

    async def fake_exec(*a, **kw):
        return FakeProc()

    async def fake_wait(port, deadline):
        return True

    async def fake_probe(port, timeout):
        return True, 42.0, 4451234.5, 8388608, "", SPR.DEFAULT_SPEED_URLS[0]

    SPR._clash_proxies = lambda ns: [{"name": "n1", "type": "vmess", "server": "1.2.3.4", "port": 443}]
    SPR._pick_port_base = lambda count: 39000
    SPR._write_config = lambda d, p, base=SPR.PORT_BASE: (os.path.join(d, "probe.yaml"), [("n1", 39000)])
    SPR._wait_port = fake_wait
    SPR._probe_node = fake_probe
    SPR.asyncio.create_subprocess_exec = fake_exec
    tmpdir_before = set(os.listdir(tempfile.gettempdir()))
    try:
        out = asyncio.get_event_loop().run_until_complete(SPR._probe_batch(nodes, 5.0))
    finally:
        (SPR._clash_proxies, SPR._write_config, SPR._pick_port_base,
         SPR._wait_port, SPR._probe_node, SPR.asyncio.create_subprocess_exec) = saved
    check("返回一个结果", len(out) == 1)
    r = out[0]
    check("down_bps 透传", abs(float(r.down_bps) - 4451234.5) < 1e-6, str(r.down_bps))
    check("bytes_down 透传", r.bytes_down == 8388608, str(r.bytes_down))
    check("命中的测速源记录在结果里", r.speed_url.endswith("ls-lR.gz"), r.speed_url)
    check("mb_per_s 由 bps 算出", r.mb_per_s is not None and abs(r.mb_per_s - 4.25) < 0.02, str(r.mb_per_s))
    leaked = [d for d in set(os.listdir(tempfile.gettempdir())) - tmpdir_before if d.startswith("spd-")]
    check("临时目录已清理", not leaked, str(leaked))


def case_speed_probe_batching():
    print("\n[5] speed_probe 分批与节点不丢")
    calls = []

    async def fake_batch(chunk, timeout):
        calls.append(len(chunk))
        # 故意漏掉「坏节点」，验证补位逻辑
        return [F.ProbeResult(n["name"], n.get("type") or "", n.get("server") or "",
                              int(n.get("port") or 0), True, 10.0, "", down_bps=1e6)
                for n in chunk if n["name"] != "坏节点"]

    saved = SPR._probe_batch
    SPR._probe_batch = fake_batch
    try:
        nodes = [{"name": f"n{i}", "type": "ss", "server": "h", "port": 1} for i in range(5)]
        nodes.append({"name": "坏节点", "type": "ss", "server": "h", "port": 2})
        out = asyncio.get_event_loop().run_until_complete(SPR.speed_probe(nodes, batch=2))
    finally:
        SPR._probe_batch = saved
    check("按 batch 切批：6 个节点 / 批 2 → 3 次调用", calls == [2, 2, 2], str(calls))
    check("结果数量与传入一致（不漏节点）", len(out) == 6, str(len(out)))
    bad = [r for r in out if r.node_name == "坏节点"]
    check("被过滤的节点补成「格式不支持」", bad and not bad[0].ok and "格式不支持" in bad[0].error,
          str(bad))
    check("空输入返回空", asyncio.get_event_loop().run_until_complete(SPR.speed_probe([])) == [])


def main():
    case_sample_parse()
    case_judge()
    case_render()
    case_batch_passthrough()
    case_speed_probe_batching()
    print(f"\nspeed_real 测试：{len(PASS)} 通过 / {len(FAIL)} 失败")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
