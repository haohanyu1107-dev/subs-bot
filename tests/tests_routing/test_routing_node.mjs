// 分流注入功能测试
import * as B from '../node/bot.mjs';

const LOCAL_MODE = !!(process.env.SHORT_BASE || process.env.PUBLIC_BASE);
const results = [];
const t = (name, cond, extra = '') => {
  results.push({ name, ok: !!cond, extra });
  console.log(`${cond ? '✅' : '❌'} ${name}${extra && !cond ? '  → ' + extra : ''}`);
};

// ── 1. routeKindOf ──
t('kind: ClashMeta', B.routeKindOf('ClashMeta') === 'clash');
t('kind: clash 小写', B.routeKindOf('clash') === 'clash');
t('kind: mihomo', B.routeKindOf('mihomo') === 'clash');
t('kind: Stash', B.routeKindOf('Stash') === 'clash');
t('kind: sing-box', B.routeKindOf('sing-box') === 'singbox');
t('kind: singbox', B.routeKindOf('singbox') === 'singbox');
t('kind: Surge', B.routeKindOf('Surge') === 'surge');
t('kind: Surfboard', B.routeKindOf('Surfboard') === 'surge');
t('kind: Loon', B.routeKindOf('Loon') === 'loon');
t('kind: QX', B.routeKindOf('QX') === 'qx');
t('kind: Egern', B.routeKindOf('Egern') === 'egern');
t('kind: Shadowrocket 不支持', B.routeKindOf('Shadowrocket') === '');
t('kind: V2Ray 不支持', B.routeKindOf('V2Ray') === '');

// ── 2. routeSupported ──
t('supported: ClashMeta', B.routeSupported('ClashMeta'));
t('supported: sing-box', B.routeSupported('sing-box'));
t('supported: QX', B.routeSupported('QX'));
t('supported: Shadowrocket ✗', !B.routeSupported('Shadowrocket'));
t('supported: Egern', B.routeSupported('Egern'));
t('supported: URI ✗', !B.routeSupported('URI'));
t('supported: JSON ✗', !B.routeSupported('JSON'));

// ── 3. 规则顺序（设计约束：cn 必须在 media 之前，否则国内站点被误走代理）──
t('order 私有最前', B.ROUTE_ORDER[0] === 'private');
t('order 国产AI在AI之前', B.ROUTE_ORDER.indexOf('cn-ai') < B.ROUTE_ORDER.indexOf('ai'));
t('order AI在媒体之前', B.ROUTE_ORDER.indexOf('ai') < B.ROUTE_ORDER.indexOf('media'));
t('order cn 在 ai 之后（AI 域名优先归 AI 组）', B.ROUTE_ORDER.indexOf('cn') > B.ROUTE_ORDER.indexOf('ai'));
t('order cn 在 media 之前', B.ROUTE_ORDER.indexOf('cn') < B.ROUTE_ORDER.indexOf('media'));
t('order ai 在 media 之前', B.ROUTE_ORDER.indexOf('ai') < B.ROUTE_ORDER.indexOf('media'));
t('order 共 6 组', B.ROUTE_ORDER.length === 6);

// ── 4. 策略组名一致性 ──
t('策略组 3 个', B.ROUTE_GROUP_NAMES.length === 3);
t('AI 服务组名', B.ROUTE_GROUP_NAMES.includes('🤖 AI 服务'));
t('国外媒体组名', B.ROUTE_GROUP_NAMES.includes('🌍 国外媒体'));
t('Telegram 组名', B.ROUTE_GROUP_NAMES.includes('📲 Telegram'));
for (const [k, g] of Object.entries(B.ROUTE_GROUPS)) {
  if (g.policy !== 'DIRECT') {
    t(`policy 引用有效: ${k}`, B.ROUTE_GROUP_NAMES.includes(g.policy), g.policy);
  }
}

// ── 4b. 规则源全覆盖 ──
{
  const kinds = ['clash','singbox','surge','loon','qx','egern'];
  const miss = [];
  for (const g of B.ROUTE_ORDER) for (const k of kinds) if (!B.routeUpstreamUrl(g, k)) miss.push(`${g}×${k}`);
  t('规则源全覆盖(36 组合)', miss.length === 0, miss.join(','));
  t('private 有 loon 源', !!B.routeUpstreamUrl('private','loon'));
  t('private 有 qx 源', !!B.routeUpstreamUrl('private','qx'));
  t('private 有 egern 源', !!B.routeUpstreamUrl('private','egern'));
  t('AI egern 用 VPSDance', B.routeUpstreamUrl('ai','egern').includes('VPSDance'));
  t('媒体 egern 用 Repcz', B.routeUpstreamUrl('media','egern').includes('Repcz'));
}

// ── 5. Clash 注入 ──
const clashBody = `proxies:
  - name: "n1"
    type: ss
    server: 1.1.1.1
    port: 443
proxy-groups:
  - name: 🚀 节点选择
    type: select
rules:
  - GEOIP,CN,DIRECT
  - MATCH,🐟 漏网之鱼
`;
const c1 = B.routeInjectClash(clashBody);
t('clash: 有 rule-providers', /^rule-providers:/m.test(c1));
t('clash: 6 个 provider', (c1.match(/^  route-/gm) || []).length === 6);
t('clash: private 是 ipcidr', /route-private:\n    type: http\n    behavior: ipcidr/.test(c1));
t('clash: cn 是 domain', /route-cn:\n    type: http\n    behavior: domain/.test(c1));
t('clash: RULE-SET 6 条', (c1.match(/- RULE-SET,route-/g) || []).length === 6);
t('clash: rule-providers 在 rules 前', c1.indexOf('rule-providers:') < c1.indexOf('\nrules:'));
t('clash: 保留原规则', c1.includes('MATCH,🐟 漏网之鱼'));
t('clash: cn 走 DIRECT', c1.includes('- RULE-SET,route-cn,DIRECT'));
t('clash: ai 走 AI 组', c1.includes('- RULE-SET,route-ai,🤖 AI 服务'));
if (LOCAL_MODE) t('clash: 规则走本机域名', c1.includes('/rules/clash/route-cn.yaml'));
else t('clash: 回退上游地址', c1.includes('meta-rules-dat'));
t('clash: 幂等', B.routeInjectClash(c1) === c1);

// ── 6. sing-box 注入 ──
const sbBody = JSON.stringify({
  log: { level: 'info' },
  outbounds: [{ type: 'direct', tag: 'direct' }],
  route: { rules: [{ ip_is_private: true, outbound: 'direct' }], final: 'proxy' },
}, null, 2);
const s1 = B.routeInjectSingbox(sbBody);
const sj = JSON.parse(s1);
t('singbox: 有 rule_set', Array.isArray(sj.route.rule_set) && sj.route.rule_set.length === 6);

t('singbox: 全部 remote', sj.route.rule_set.every(x => x.type === 'remote'));
t('singbox: tag 前缀 route-', sj.route.rule_set.every(x => x.tag.startsWith('route-')));
t('singbox: 用 .json 文件', sj.route.rule_set.every(x => /\.json$/.test(x.url)));
t('singbox: format=source', sj.route.rule_set.every(x => x.format === 'source'));
t('singbox: 保留原规则', sj.route.rules.some(r => r.ip_is_private));
t('singbox: 补 CN 直连', sj.route.rules.some(r => r.geoip === 'cn'));
t('singbox: 分流规则在原规则之前', sj.route.rules.findIndex(r => r.rule_set) < sj.route.rules.findIndex(r => r.ip_is_private));
t('singbox: 私有网段在 CN 直连之前', sj.route.rules.findIndex(r => r.rule_set && r.rule_set[0] === 'route-private')
  < sj.route.rules.findIndex(r => r.geoip === 'cn'));
t('singbox: final 保留', sj.route.final === 'proxy');
t('singbox: 幂等', B.routeInjectSingbox(s1) === s1);
t('singbox: 坏 JSON 原样返回', B.routeInjectSingbox('not json') === 'not json');

// ── 7. Surge / Loon 注入 ──
const surgeBody = `[General]
loglevel = notify

[Proxy]
n1 = ss, 1.1.1.1, 443

[Proxy Group]
🚀 节点选择 = select, n1

[Rule]
GEOIP,CN,DIRECT
FINAL,🚀 节点选择
`;
const g1 = B.routeInjectLegacy(surgeBody, 'Surge');
t('surge: 有 RULE-SET', /RULE-SET,https/.test(g1));
t('surge: 6 条规则', (g1.match(/RULE-SET,https/g) || []).length === 6);
t('surge: 插在 [Rule] 首行', /\[Rule\]\n(RULE-SET|DOMAIN,)/.test(g1));
t('surge: 保留原规则', g1.includes('GEOIP,CN,DIRECT') && g1.includes('FINAL,🚀 节点选择'));
t('surge: cn 走 DIRECT', /direct\.txt,DIRECT|route-cn\.list,DIRECT/.test(g1));
t('surge: ai 走 AI 组', /all\.list,🤖 AI 服务|route-ai\.list,🤖 AI 服务/.test(g1));
if (LOCAL_MODE) t('surge: 走本机域名分发', g1.includes('/rules/surge/route-cn.list'));
else t('surge: 回退上游地址', g1.includes('blackmatrix7'));
t('surge: 幂等', B.routeInjectLegacy(g1, 'Surge') === g1);
// Loon 用 Loon 目录
const loon = B.routeInjectLegacy(surgeBody, 'Loon');
if (LOCAL_MODE) t('loon: 用 Loon 目录', loon.includes('/rules/loon/'));
else t('loon: 回退 Loon 目录', loon.includes('/Loon/'));
t('loon: 规则数与 Surge 一致', (loon.match(/RULE-SET,https/g) || []).length === 6);

// ── 8. QX 注入 ──
const qxBody = `[server_local]
shadowsocks=1.1.1.1:443, method=aes-256-gcm, password=x, tag=n1

[policy]
static=🚀 节点选择, n1

[filter_local]
geoip=cn, direct
final, 🚀 节点选择
`;
const q1 = B.routeInjectLegacy(qxBody, 'QX');
t('qx: 有 filter_remote', /\[filter_remote\]/.test(q1));
t('qx: 6 条 remote', (q1.match(/tag=route-/g) || []).length === 6);
t('qx: filter_remote 在 filter_local 前', q1.indexOf('[filter_remote]') < q1.indexOf('[filter_local]'));
t('qx: cn 用 direct 小写', q1.includes('tag=route-cn, force-policy=direct'));
t('qx: ai 策略名原样', q1.includes('tag=route-ai, force-policy=🤖 AI 服务'));
if (LOCAL_MODE) t('qx: 走本机域名分发', q1.includes('/rules/qx/'));
else t('qx: 回退 QX 目录', q1.includes('/QuantumultX/'));
t('qx: 保留原内容', q1.includes('geoip=cn, direct'));
t('qx: 幂等', B.routeInjectLegacy(q1, 'QX') === q1);

// ── 8b. Egern 注入 ──
const egernBody = `proxies:
  - {"shadowsocks":{"name":"n1","method":"aes-256-gcm","server":"1.1.1.1","port":443,"password":"x"}}
proxy_groups:
  - name: Proxy
    type: select
    policies: [n1, DIRECT]
rules:
  - domain: { match: "example.com" }
    policy: Proxy
`;
const e1 = B.injectRouteRules(egernBody, 'Egern', 'on');
t('egern: 有 rule_set', e1.includes('rule_set:'));
t('egern: 6 个规则集', (e1.match(/rule_set:/g) || []).length === 6, String((e1.match(/rule_set:/g)||[]).length));
t('egern: 补了策略组', e1.includes('🤖 AI 服务'));
t('egern: 有 update_interval', e1.includes('update_interval'));
t('egern: 保留原规则', e1.includes('example.com'));
t('egern: 幂等', B.injectRouteRules(e1, 'Egern', 'on') === e1);

// ── 9. 总入口 ──
t('入口: off 不注入', B.injectRouteRules(clashBody, 'ClashMeta', 'off') === clashBody);
t('入口: 不支持格式原样', B.injectRouteRules(clashBody, 'Shadowrocket', 'on') === clashBody);
t('入口: 空内容原样', B.injectRouteRules('', 'ClashMeta', 'on') === '');
t('入口: on 生效', B.injectRouteRules(clashBody, 'ClashMeta', 'on').includes('route-cn'));

// ── 10. routeModeOf ──
t('默认分流关闭', B.routeModeOf('__test__') === 'off');
B.setRouteMode('__test__', 'on');
t('开启后为 on', B.routeModeOf('__test__') === 'on');
B.setRouteMode('__test__', 'off');
t('关闭后为 off', B.routeModeOf('__test__') === 'off');

// ── 11. 面板文本 ──
const panel = B.routePanelText('__test__');
t('面板: 含标题', panel.text.includes('分流规则'));
t('面板: 含策略组名', panel.text.includes('🤖 AI 服务'));
t('面板: 含开启按钮', JSON.stringify(panel.reply_markup).includes('rt:on'));
t('面板: HTML 模式', panel.parse_mode === 'HTML');
t('面板: 列出全部 6 组', B.ROUTE_ORDER.every(k => panel.text.includes(B.ROUTE_GROUPS[k].label)));

// ── 11b. anti-AD 补充源 ──
t('antiad: ClashMeta 支持', B.antiAdSupported('ClashMeta'));
t('antiad: sing-box 支持', B.antiAdSupported('sing-box'));
t('antiad: Surge 支持', B.antiAdSupported('Surge'));
t('antiad: Loon 支持', B.antiAdSupported('Loon'));
t('antiad: QX 支持', B.antiAdSupported('QX'));
t('antiad: 小火箭不支持', !B.antiAdSupported('Shadowrocket'));
t('antiad: V2Ray 不支持', !B.antiAdSupported('V2Ray'));
{
  const url = B.antiAdRuleUrl('ClashMeta');
  t('antiad: 走本机域名', LOCAL_MODE ? url.includes('/adrules/antiad/') : url.includes('anti-ad'));
  t('antiad: 文件名含 antiad', LOCAL_MODE ? url.includes('antiad') : url.includes('anti-ad'));
}
const aa1 = B.injectAntiAd(clashBody, 'ClashMeta', 'lite');
t('antiad: clash 加 provider', aa1.includes('  antiad:'));
t('antiad: clash 加 REJECT 规则', aa1.includes('- RULE-SET,antiad,REJECT'));
t('antiad: clash 保留原内容', aa1.includes('proxy-groups:'));
t('antiad: clash 幂等', B.injectAntiAd(aa1, 'ClashMeta', 'lite') === aa1);
t('antiad: off 不注入', B.injectAntiAd(clashBody, 'ClashMeta', 'off') === clashBody);
t('antiad: 不支持格式原样', B.injectAntiAd(clashBody, 'Shadowrocket', 'lite') === clashBody);
{
  const sb = JSON.stringify({route:{rules:[{rule_set:['adblock-lite'],action:'reject'}],rule_set:[{tag:'adblock-lite'}]}});
  const s2 = JSON.parse(B.injectAntiAd(sb, 'sing-box', 'lite'));
  t('antiad: singbox 加 rule_set', s2.route.rule_set.some(x => x.tag === 'antiad'));
  t('antiad: singbox 用 binary', s2.route.rule_set.find(x => x.tag === 'antiad').format === 'binary');
  t('antiad: singbox 排在主源之后', s2.route.rules.findIndex(r => String(r.rule_set).includes('antiad'))
      === s2.route.rules.findIndex(r => String(r.rule_set).includes('adblock')) + 1);
  t('antiad: singbox 幂等', B.injectAntiAd(JSON.stringify(s2), 'sing-box', 'lite') === JSON.stringify(s2));
}
{
  const qx = B.injectAntiAd('[server_local]\nss=1.1.1.1:443\n\n[filter_local]\ngeoip=cn, direct\n', 'QX', 'lite');
  t('antiad: qx 加 filter_remote', qx.includes('[filter_remote]'));
  t('antiad: qx 在 filter_local 前', qx.indexOf('[filter_remote]') < qx.indexOf('[filter_local]'));
  t('antiad: qx tag=antiad', qx.includes('tag=antiad'));
}
{
  const sg = B.injectAntiAd('[General]\nx=1\n\n[Rule]\nFINAL,Proxy\n', 'Surge', 'lite');
  t('antiad: surge 加 RULE-SET', /RULE-SET,https[^,]+,REJECT/.test(sg));
  t('antiad: surge 幂等', B.injectAntiAd(sg, 'Surge', 'lite') === sg);
}

// ── 12. 与去广告共存 ──
const both = B.injectRouteRules(B.injectAdRules(clashBody, 'ClashMeta', 'lite'), 'ClashMeta', 'on');
t('共存: 广告 provider 在', both.includes('adblock-lite'));
t('共存: 分流 provider 在', both.includes('route-cn'));
t('共存: rule-providers 只出现一次', (both.match(/^rule-providers:/gm) || []).length === 1);
t('共存: rule-providers 在 rules 前', both.indexOf('rule-providers:') < both.indexOf('\nrules:'));
const rsIdx = both.indexOf('\nrules:');
const afterRules = both.slice(rsIdx);
t('共存: 分流规则在 rules 段内', /RULE-SET,route-cn/.test(afterRules));
t('共存: 广告规则在 rules 段内', /RULE-SET,adblock-lite/.test(afterRules));
// 三者共存：主源 + anti-AD + 分流
const three = B.injectAntiAd(both, 'ClashMeta', 'lite');
t('三者共存: anti-AD provider', three.includes('  antiad:'));
t('三者共存: anti-AD 规则', three.includes('- RULE-SET,antiad,REJECT'));
t('三者共存: route-providers 仍在', three.includes('route-cn:'));
t('三者共存: rule-providers 只一段', (three.match(/^rule-providers:/gm) || []).length === 1);
t('三者共存: rules 只一段', (three.match(/^rules:/gm) || []).length === 1);
t('三者共存: provider 总数 8', (three.match(/^  [a-z-]+:/gm) || []).length === 8,
   String((three.match(/^  [a-z-]+:/gm) || []).length));

console.log('');
const ok = results.filter(r => r.ok).length;
const bad = results.filter(r => !r.ok);
console.log(`总计 ${results.length} 项，通过 ${ok}，失败 ${bad.length}`);
if (bad.length) { bad.forEach(b => console.log('  ❌', b.name, b.extra)); process.exit(1); }
