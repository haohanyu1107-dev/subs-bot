import sys, os
sys.path.insert(0, '/opt/subs-bot')
os.chdir('/opt/subs-bot')
import convert as C

GB = 1024 ** 3
pass_ = fail = 0
def ok(c, n, e=''):
    global pass_, fail
    if c:
        pass_ += 1
        print('  ✅', n)
    else:
        fail += 1
        print('  ❌', n, e)

print('=== 1. sing-box JSON 带元信息 ===')
j1 = '{"outbounds":[{"type":"vless","tag":"HK-01","server":"1.2.3.4","server_port":443,"uuid":"abc"}],"name":"我的机场","subscription":{"upload":%d,"download":%d,"total":%d,"expire":1800000000}}' % (100*GB, 200*GB, 1000*GB)
m1 = C.parse_json_meta(j1)
print('  meta:', {k: (v if k == 'title' else v) for k, v in m1.items()})
ok(m1['title'] == '我的机场', '提取名称')
ok(m1['traffic_total'] == 1000.0, '提取总量(GB)')
ok(m1['traffic_used'] == 300.0, '提取已用(GB)')
ok(m1['expire'] == 1800000000, '提取到期')

print()
print('=== 2. Clash JSON 带元信息 ===')
j2 = '{"proxies":[{"name":"HK-A","type":"ss","server":"1.1.1.1","port":443}],"title":"测试机场","traffic":{"used":%d,"total":%d}}' % (50*GB, 500*GB)
m2 = C.parse_json_meta(j2)
ok(m2['title'] == '测试机场', '提取名称')
ok(m2['traffic_total'] == 500.0, '提取总量(GB)')

print()
print('=== 3. GB 小数值自动换算 ===')
j3 = '{"proxies":[{"name":"X","type":"ss","server":"1.1.1.1","port":1}],"subscription":{"total":1000,"upload":100,"download":200}}'
m3 = C.parse_json_meta(j3)
ok(m3['traffic_total'] == 1000.0, '小于 1e9 按 GB 换算 (%s)' % m3['traffic_total'])

print()
print('=== 4. 毫秒时间戳 ===')
j4 = '{"proxies":[{"name":"X","type":"ss","server":"1.1.1.1","port":1}],"expire":1800000000000}'
m4 = C.parse_json_meta(j4)
ok(m4['expire'] == 1800000000, '毫秒 → 秒')

print()
print('=== 5. 无元信息 ===')
j5 = '{"outbounds":[{"type":"vless","tag":"A","server":"1.1.1.1","server_port":443}]}'
m5 = C.parse_json_meta(j5)
ok(m5['title'] == '' and not m5['traffic_total'] and not m5['expire'], '干净返回空值')

print()
print('=== 6. 嵌套 profile.name ===')
j6 = '{"outbounds":[{"type":"vless","tag":"A","server":"1.1.1.1","server_port":443}],"profile":{"name":"嵌套名称"}}'
ok(C.parse_json_meta(j6)['title'] == '嵌套名称', '提取嵌套名称')

print()
print('=== 7. 节点解析仍正常 ===')
ok(len(C.parse_nodes_from_text(j1)) == 1, 'sing-box 节点数')
ok(len(C.parse_nodes_from_text(j2)) == 1, 'Clash 节点数')

print()
print('=== %d 通过 / %d 失败 ===' % (pass_, fail))
sys.exit(1 if fail else 0)
