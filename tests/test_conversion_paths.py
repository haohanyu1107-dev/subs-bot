"""Multi-format conversion regressions: Reality, QX native VLESS, WS and encryption."""
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import convert as C
import yaml

PBK = 'SBOz1K1bsLHUApE1s-cdjnj7T9Fe7T8tMngbva-kYj0'
SID = '0e41479758'
uid = '11111111-1111-1111-1111-111111111111'
uri = f'vless://{uid}@example.invalid:443?security=reality&pbk={PBK}&sid={SID}&sni=apple.com&flow=xtls-rprx-vision&type=tcp#test'
n = C.parse_share_link(uri)
assert n['reality-opts']['public-key'] == PBK
assert n['reality-opts']['short-id'] == SID
for renderer in (C.to_clash, C.to_singbox, C.to_egern, C.to_surge):
    body = renderer([n])
    assert PBK in body, renderer.__name__
    assert SID in body, renderer.__name__
qx = C.to_qx([n])
line = next(l for l in qx.splitlines() if l.startswith('vless='))
assert f'reality-base64-pubkey={PBK}' in line
assert f'reality-hex-shortid={SID}' in line
assert 'vless-flow=xtls-rprx-vision' in line
assert line.endswith('tag=test')
assert 'vless://' not in qx
assert 'vmess=' not in qx
assert 'static=🚀 节点选择, test' in qx
ws_uri = f'vless://{uid}@example.invalid:443?security=tls&type=ws&path=%2Fsocket&host=cdn.example.com&sni=tls.example.com&alpn=h2%2Chttp%2F1.1#ws'
w = C.parse_share_link(ws_uri)
assert w['ws-opts']['path'] == '/socket'
assert w['ws-opts']['headers']['Host'] == 'cdn.example.com'
assert w['alpn'] == ['h2', 'http/1.1']
qw = C.to_qx([w])
assert 'obfs=wss' in qw and 'obfs-uri=/socket' in qw
assert 'obfs-host=cdn.example.com' in qw
assert 'obfs=over-tls' not in qw
assert 'ws-path=/socket' in C.to_surge([w])
e = yaml.safe_load(C.to_egern([w]))
assert e['proxies'][0]['vless']['transport']['wss']['path'] == '/socket'
rebuilt = parse_qs(urlsplit(C.node_to_share(w)).query)
assert rebuilt['path'] == ['/socket']
assert rebuilt['host'] == ['cdn.example.com']
g = C.parse_share_link(f'vless://{uid}@example.invalid:443?security=tls&type=grpc&serviceName=rpc#grpc')
assert g['grpc-opts']['grpc-service-name'] == 'rpc'
assert 'vless=' not in C.to_qx([g]), 'do not forge a gRPC transport QX cannot consume'
empty = C.to_qx([{**n, 'type':'hysteria2'}])
assert 'final, direct' in empty
x = {**n, 'encryption':'mlkem768x25519plus.test'}
assert parse_qs(urlsplit(C.node_to_share(x)).query)['encryption'] == ['mlkem768x25519plus.test']
assert C.parse_share_link(C.node_to_share(x))['encryption'] == 'mlkem768x25519plus.test'
sb = json.loads(C.to_singbox([n]))
assert any(o.get('tls', {}).get('reality', {}).get('public_key') == PBK for o in sb['outbounds'])
for bad in ('vless://id@example.invalid:bad#broken', 'vless://id@example.invalid:99999#bad', 'vless://id@[bad:443'):
    assert C.parse_share_link(bad) is None
assert len(C.parse_nodes_from_text(uri + '\n' + 'vless://id@example.invalid:bad#broken')) == 1
broken = {**n, 'type':'tuic', 'uuid': uid + '%3Atest%3D%3D', 'password':''}
fixed = C.sanitize_nodes([broken])[0]
assert fixed['uuid'] == uid
assert fixed['password'] == 'test=='
assert broken['uuid'] != uid, 'do not mutate cached original node'
embedded = {**broken, 'server':'', 'port':0, 'uuid':broken['uuid']+'@example.invalid'}
rescued = C.sanitize_nodes([embedded])[0]
assert rescued['uuid'] == uid and rescued['server'] == 'example.invalid'
print('conversion paths: 40 assertions passed')
