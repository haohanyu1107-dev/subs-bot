import sys, os
sys.path.insert(0, '/tmp/convtest4')
os.chdir('/tmp/convtest4')
import convert as C

pass_ = fail = 0
def ok(c, n, e=''):
    global pass_, fail
    if c:
        pass_ += 1
        print('  ✅', n)
    else:
        fail += 1
        print('  ❌', n, e)

print('=== 1. 修复 uuid 里藏 server/port 的畸形 TUIC ===')
bad = {
    'name': 'HK-Alibaba-2',
    'server': '',
    'port': 0,
    'type': 'tuic',
    'uuid': '26f9ce7c-c8fb-4b01-9d6d-82316bb60016%3AoLKHHKFWY6c0mHlzfsd8hQ%3D%3D@47.76.254.117',
    'sni': 'www.bing.com',
}
out = C.sanitize_nodes([bad])
print('  修复后:', out[0] if out else 'None')
ok(len(out) == 1, '节点被保留')
if out:
    ok(out[0]['server'] == '47.76.254.117', 'server 从 uuid 救回')
    ok(out[0]['port'] == 443, 'port 默认 443')
    ok('@' not in out[0]['uuid'], 'uuid 清理掉 @host 部分')

print()
print('=== 2. uuid 带 @host:port ===')
bad2 = {
    'name': 'X', 'server': '', 'port': 0, 'type': 'tuic',
    'uuid': 'abc-123@1.2.3.4:8443',
}
out2 = C.sanitize_nodes([bad2])
ok(out2 and out2[0]['server'] == '1.2.3.4' and out2[0]['port'] == 8443, 'server+port 都救回')

print()
print('=== 3. 无法修复的节点被丢弃 ===')
bad3 = {'name': 'Y', 'server': '', 'port': 0, 'type': 'tuic', 'uuid': 'no-at-sign'}
out3 = C.sanitize_nodes([bad3])
ok(len(out3) == 0, '丢弃（避免客户端拒绝加载）')

print()
print('=== 4. 正常节点不受影响 ===')
good = {'name': 'Z', 'server': '1.1.1.1', 'port': 443, 'type': 'vless', 'uuid': 'u'}
out4 = C.sanitize_nodes([good])
ok(len(out4) == 1 and out4[0]['server'] == '1.1.1.1', '正常节点保留')

print()
print('=== 5. to_clash 输出可被 mihomo 加载 ===')
nodes = [
    {'name': 'A', 'server': '1.1.1.1', 'port': 443, 'type': 'vless', 'uuid': 'u1'},
    {'name': 'A', 'server': '2.2.2.2', 'port': 443, 'type': 'vless', 'uuid': 'u2'},   # 重名
    {'name': 'B', 'server': '', 'port': 0, 'type': 'tuic', 'uuid': 'x@3.3.3.3'},       # 畸形可修
    {'name': 'C', 'server': '', 'port': 0, 'type': 'tuic', 'uuid': 'broken'},          # 畸形不可修
]
import yaml
clash = C.to_clash(nodes)
data = yaml.safe_load(clash)
proxies = data['proxies']
print('  输出 proxies:', [(p['name'], p['server'], p['port']) for p in proxies])
ok(len(proxies) == 3, '3 个节点（1 个坏的被丢弃）')
ok(len({p['name'] for p in proxies}) == 3, '名称唯一')
ok(all(p.get('server') and p.get('port') for p in proxies), '所有节点都有 server/port')

print()
print('=== %d 通过 / %d 失败 ===' % (pass_, fail))
sys.exit(1 if fail else 0)
