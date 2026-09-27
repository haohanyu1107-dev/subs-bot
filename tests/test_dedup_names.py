import sys, os
sys.path.insert(0, '/tmp/convtest3')
os.chdir('/tmp/convtest3')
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

print('=== 1. dedup_names 基本功能 ===')
nodes = [
    {'name': '日本 Oracle 01', 'type': 'vless', 'server': '1.1.1.1', 'port': 443},
    {'name': '日本 Oracle 01', 'type': 'vless', 'server': '2.2.2.2', 'port': 443},
    {'name': '日本 Oracle 01', 'type': 'vless', 'server': '3.3.3.3', 'port': 443},
    {'name': '香港 01', 'type': 'ss', 'server': '4.4.4.4', 'port': 443},
]
out = C.dedup_names(nodes)
names = [n['name'] for n in out]
print('  输出名称:', names)
ok(len(out) == 4, '保留全部 4 个节点')
ok(len(set(names)) == 4, '名称全部唯一')
ok(names[0] == '日本 Oracle 01', '第一个保持原名')
ok(names[1] == '日本 Oracle 01 (2)', '第二个加 (2)')
ok(names[2] == '日本 Oracle 01 (3)', '第三个加 (3)')
ok(names[3] == '香港 01', '其它名称不受影响')

print()
print('=== 2. 已有序号名不冲突 ===')
nodes2 = [
    {'name': 'X', 'type': 'ss', 'server': '1.1.1.1', 'port': 1},
    {'name': 'X (2)', 'type': 'ss', 'server': '2.2.2.2', 'port': 2},
    {'name': 'X', 'type': 'ss', 'server': '3.3.3.3', 'port': 3},
]
out2 = C.dedup_names(nodes2)
names2 = [n['name'] for n in out2]
print('  输出名称:', names2)
ok(len(set(names2)) == 3, '全部唯一（不自撞已有序号名）')

print()
print('=== 3. to_clash 输出无重名 ===')
import yaml
clash = C.to_clash(nodes)
data = yaml.safe_load(clash)
pnames = [p['name'] for p in data['proxies']]
print('  proxies:', pnames)
ok(len(pnames) == len(set(pnames)), 'to_clash 输出名称唯一')

print()
print('=== 4. 空名/None 名处理 ===')
nodes4 = [
    {'name': '', 'type': 'ss', 'server': '1.1.1.1', 'port': 1},
    {'name': None, 'type': 'ss', 'server': '2.2.2.2', 'port': 2},
]
out4 = C.dedup_names(nodes4)
names4 = [n['name'] for n in out4]
print('  输出名称:', names4)
ok(len(set(names4)) == 2, '空名也会唯一化')

print()
print('=== 5. 策略组引用检查 ===')
data = yaml.safe_load(C.to_clash(nodes))
pnames = {p['name'] for p in data['proxies']}
for g in data['proxy-groups']:
    refs = [r for r in g.get('proxies', []) if r not in ('DIRECT', 'REJECT') and not any(gg['name'] == r for gg in data['proxy-groups'])]
    missing = [r for r in refs if r not in pnames]
    ok(not missing, f"{g['name']} 引用全部存在 ({len(refs)} 个)")

print()
print('=== %d 通过 / %d 失败 ===' % (pass_, fail))
sys.exit(1 if fail else 0)
