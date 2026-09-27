#!/usr/bin/env python3
"""深链 + Surfboard 专项测试"""
import json
import os
import re
import subprocess
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402

NODE_DIR = _paths.node_dir() or os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'src'))
results = []


def t(name, cond, extra=''):
    results.append((name, bool(cond)))
    print(f"{'✅' if cond else '❌'} {name}" + (f"  → {extra}" if extra and not cond else ''))


def node_eval(js):
    """在 Node 里执行代码并返回 JSON"""
    script = f"""
import('./bot.mjs').then(m => {{
  console.log('__OUT__' + JSON.stringify((() => {{ {js} }})()));
}}).catch(e => console.log('__ERR__' + e.message));
"""
    r = subprocess.run(['node', '--input-type=module', '-e', script],
                       capture_output=True, text=True, cwd=NODE_DIR,
                       env={**os.environ, 'SHORT_BASE': 'https://example.com'})
    for line in r.stdout.split('\n'):
        if line.startswith('__OUT__'):
            return json.loads(line[7:])
        if line.startswith('__ERR__'):
            raise RuntimeError(line[7:])
    raise RuntimeError(f'no output: {r.stdout[:200]} {r.stderr[:200]}')


print("=" * 90)
print("A. 深链覆盖（每种格式都要有）")
print("=" * 90)
FORMATS = ['ClashMeta', 'Clash', 'Stash', 'Surge', 'SurgeMac', 'Surfboard',
           'Loon', 'QX', 'sing-box', 'Egern', 'V2Ray', 'URI', 'JSON', 'Shadowrocket']
out = node_eval("""
const entry = { title: '测试订阅', code: 'test1' };
const res = {};
for (const t of """ + json.dumps(FORMATS) + """) {
  const url = 'https://example.com/d/test1/' + t;
  res[t] = m.deepLink(entry, t, url) || '';
}
return res;
""")
for f in FORMATS:
    dl = out.get(f, '')
    t(f"深链存在: {f}", bool(dl), '空')

print()
print("=" * 90)
print("B. 深链格式正确性（对照官方规范）")
print("=" * 90)
SPECS = {
    # 格式: (前缀, 必须包含)
    'V2Ray':        ('v2rayng://install-config?', ['url=', '#']),      # v2rayNG 官方 scheme
    'ClashMeta':    ('clash://install-config?', ['url=', 'name=']),
    'Clash':        ('clash://install-config?', ['url=', 'name=']),
    'Stash':        ('stash://install-config?', ['url=']),
    'Surge':        ('surge://install-config?', ['url=']),
    'SurgeMac':     ('surge://install-config?', ['url=']),
    'Surfboard':    ('surfboard:///install-config?', ['url=']),        # 官方：三个斜杠
    'Loon':         ('loon://import?', ['sub=']),
    'QX':           ('quantumult-x:///add-resource?', ['remote-resource=']),  # 官方：三个斜杠
    'sing-box':     ('sing-box://import-remote-profile?', ['url=', '#']),
    'Egern':        ('egern:/profiles/new?', ['url=', 'name=']),
    'Shadowrocket': ('shadowrocket://add/sub://', []),
}
for f, (prefix, musts) in SPECS.items():
    dl = out.get(f, '')
    t(f"{f}: 前缀 {prefix[:32]}", dl.startswith(prefix), dl[:60])
    for m in musts:
        t(f"{f}: 含 {m}", m in dl, dl[:80])

print()
print("=" * 90)
print("C. V2Ray 深链 URL 编码（v2rayNG 要求 url 必须编码）")
print("=" * 90)
v2 = out.get('V2Ray', '')
m = re.search(r'url=([^#]*)', v2)
if m:
    enc = m.group(1)
    t('V2Ray: url 已编码（%3A%2F%2F）', '%3A%2F%2F' in enc, enc[:60])
    t('V2Ray: 解码后是 https 地址', urllib.parse.unquote(enc).startswith('https://'))
    t('V2Ray: 名称在 # 后', '#' in v2 and 'test' in v2.lower() or '%' in v2.split('#')[-1])

print()
print("=" * 90)
print("D. Surfboard 配置语法（Surge 系硬性要求）")
print("=" * 90)
out2 = node_eval("""
// Surfboard 的输入是「节点行」形式（Sub-Store 输出），不是 Clash YAML
const frag = [
  '🕖到期时间: 2052-09-03=http,x.com,80,,udp-relay=true',
  '⏳剩余流量: 66.6GB=http,x.com,80,,udp-relay=true',
  '🇭🇰 香港01=ss,1.1.1.1,443,encrypt-method=aes-256-gcm,password="x"',
  '🇭🇰 香港02=ss,1.1.1.2,443,encrypt-method=aes-256-gcm,password="x"',
  '🇺🇸 美国01=ss,1.1.1.3,443,encrypt-method=aes-256-gcm,password="x"',
].join('\\n');
const r = m.completeProxyConfig(frag, 'Surfboard', { selfUrl: 'https://x/d/c/Surfboard' });
return { body: r.body, added: r.added, count: r.count };
""")
sb = out2['body']

t('Surfboard: 含托管配置头', sb.startswith('#!MANAGED-CONFIG'))
t('Surfboard: 有 [General]', '[General]' in sb)
t('Surfboard: 有 [Proxy]', '[Proxy]' in sb)
t('Surfboard: 有 [Proxy Group]', '[Proxy Group]' in sb)
t('Surfboard: 有 [Rule]', '[Rule]' in sb)
t('Surfboard: 占位节点已剔除', '到期时间' not in sb and '剩余流量' not in sb)

# 顺序校验：被引用的组必须先定义
pg = sb.split('[Proxy Group]')[1].split('[Rule]')[0]
defined = set()
order_ok = True
bad_refs = []
for line in pg.split('\n'):
    line = line.strip()
    if not line or '=' not in line:
        continue
    m2 = re.match(r'^(.+?)\s*=\s*[a-z-]+\s*,\s*(.*)$', line)
    if not m2:
        continue
    gname, members = m2.group(1).strip(), m2.group(2)
    for part in members.split(','):
        p = part.strip()
        if not p or '=' in p:
            continue
        # 引用了策略组但尚未定义 → 顺序错误
        if p.endswith('节点') or p in ('♻️ 自动选择', '⚡ 延迟最低', '🚀 节点选择'):
            if p not in defined:
                order_ok = False
                bad_refs.append((gname, p))
    defined.add(gname)

t('Surfboard: 策略组定义顺序正确（被引用者先定义）', order_ok, str(bad_refs[:5]))
t('Surfboard: AI 组不含香港', '🇭🇰 香港节点' not in
  sb.split('🤖 AI 服务 = select,')[1].split('\n')[0])

# [Proxy] 里定义的名字 vs [Proxy Group] 引用
proxy_sec = sb.split('[Proxy]')[1].split('[Proxy Group]')[0]
pnames = set()
for line in proxy_sec.split('\n'):
    m3 = re.match(r'^(.+?)\s*=\s*[a-z0-9-]+\s*,', line.strip())
    if m3:
        pnames.add(m3.group(1).strip())
t('Surfboard: [Proxy] 节点数正确（3 个真节点）', len(pnames) == 3, str(pnames))

print()
ok = sum(1 for _, v in results if v)
bad = [n for n, v in results if not v]
print(f"总计 {len(results)} 项，通过 {ok}，失败 {len(bad)}")
if bad:
    for n in bad:
        print('  ❌', n)
    sys.exit(1)
