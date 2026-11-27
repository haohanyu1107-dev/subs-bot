# PY — vps-subs-bot（@haohan_chatBot）分档

> 复刻自 @MxlDYBot（GitHub: Wumingyd/subs-bot）。**Python**，跑在 VPS `/opt/subs-bot`。
> ⚠️ 与 @haohan_subbot（Node，`/opt/substore-bot`）是两个 bot，勿混。

## 酷坐标

| 项 | 值 |
|---|---|
| 服务 | systemd `subs-bot.service`，端口 8787 |
| 代码 | `bot.py` / `convert.py` / `db.py` / `config.py` / `adblock_ext.py` / `routing_ext.py` |
| 本机档 | `/var/minis/shared/vps-subs-bot/`（含 versions/ 快照） |
| 数据库 | `data/subs.db`（SQLite） |
| 部署 SOP | 备份 `bot.py.bak-before-*` → scp 到 `bot.py._incoming` → **sha256 校验 + py_compile** → mv → `systemctl restart subs-bot` |

## 历史修复

### PY-17 失效订阅「列出具体条目」（2026-10-24 · 与 SB-22 同批）
- **背景**：Python 侧 `run_update_all` 早有「有效·耗尽·过期·失败」统计 + 「🗑 删除失效订阅」按钮，
  但**只说「失败:3」，不说是哪 3 条** —— 与 Node 侧同一个体验缺口，两边一起补。
- **新增** `failed_detail_lines(subs, failed, max_show=15, order=...)`：输出「编号 + 名称 + 原因」的 HTML 明细。
- **★ 关键实现点（踩过）**：`refresh_sub` 返回的是 `store.update_sub` 产出的**新 dict**，
  所以**不能按对象身份（`id(x)`）匹配编号**，必须按订阅 `id` 关联（测试第 [2] 组专门守这条）。
  编号基准要取**刷新前**的 `subs` 顺序（即列表页顺序），故新增 `order` 参数。
- **接入两处**：① 更新完成消息（有失效时附明细）；② `upd:delfailed` 删除回执（列出删了哪几条 + 剩余条数）。
  删除回执同时补上 `parse_mode=HTML`，否则 `<code>` 不生效。
- **兜底**：名称为空→「未命名」；错误为空→「抓取失败」；编号未命中→**不输出 00 噪声**；超 15 条折叠提示指向 txt。
- **验证**：新增 `tests/test_health_detail.py` **16/16**；Python 全量 **12 套件全绿**（含此前修好的 short_e2e 16/16）。
- **部署核对**：先 `sha256` 比对本地（补丁前备份）与线上 `/opt/subs-bot/bot.py` ——
  **两者完全一致（24f747cc…）才敢推**，避免覆盖线上领先改动；按 SOP 走 `._incoming` → sha256 → py_compile → mv → restart。
- **备份**：`/opt/subs-bot/bot.py.bak-before-healthdetail`

### PY-16 测试套件腐化清理（2026-10-24 · 与 SB-14 同批）
> 本次需求是「两个 bot 的更新订阅都要回传文件」。Python 侧 `run_update_all` **早已**发
> `valid_subs.txt` / `failed_subs.txt` / `update_report.txt` 三件套（`send_document` + `InputFile`），
> 产品代码无需改动 —— 改的是 Node 侧（见 `vps/bot-substore.md` SB-14）。本条只记 Python 测试侧修复。
- `tests/test_layer3.py` / `tests/e2e_collect_probe.py`：回退分支写死 `/opt/subs-bot`（仅部署机存在）→
  本地跑必 `ModuleNotFoundError` / `FileNotFoundError`。改为 `HERE/ROOT` 推导仓库根 + `BOT_MODULE_PATH` 可覆盖
  （与 `test_refresh_guard.py` 等已通过的套件写法统一）。
- **★ `tests/test_short_e2e.py` 偶发失败（抖动根因）**：短码提取写的是
  `text.split("/s/")[1].split()[0].strip("</code>")` —— `str.strip(chars)` 是**字符集剥离**，
  会把短码首尾的 `<` `/` `c` `o` `d` `e` `>` 任一字符吃掉。短码随机，碰上以 `c`/`o`/`d`/`e` 结尾就取错 →
  `get_short()` 返回 None → 偶发 FAIL（实测 6 次有 1~2 次挂）。
  改用 `re.search(r"/s/([A-Za-z0-9_-]+)", text).group(1)` 精确截取，连跑 6 次 16/16 稳定。
  ⚠️ **通用教训：剥离固定后缀永远别用 `strip("字符串")`，要用 `removesuffix()` 或正则。**
- `test_short_e2e.py` 另一处断言仍期望 `/agg/<TG数字ID>`，但 SEC-02 早已把聚合地址 token 化
  （`agg_url(token, kind)` → `/agg/<agg_token>/<kind>`）→ 改为 `get_or_create_agg_token(UID)` 比对。
- **结果**：Python 11 套件全绿（`test_short_e2e` 16/16、`test_layer3` 6/6、`e2e_collect_probe` E2E 通过，
  其余 `panel_cleanup` 35 / `short_direct` 36 / `collect_dedup_refresh` 17 / `collect_probe` 19 /
  `autopurge` 16 / `verify_collect_dedup` 14 / `auto_refresh` 7 / `refresh_guard` 5 保持不变）。

### PY-15 坏节点拒载 + tuic 组合拆分 + 订阅域名直连（2026-10-04 · 与 SB-13 同战役）
- **症状**：聚合/合集导入不了（用户报「聚合订阅无法导进代理，没有打开短链页面」）
- **根因**：① 必填字段缺失的节点让 mihomo **拒载整份配置**（ss 缺 password）；② 14 个 tuic 的 `uuid:password` 组合未拆分（Node 有、Python 没有）；③ 订阅域名无直连注入
- **修复**：① `_required_fields_ok()` 挂 `sanitize_nodes`（唯一消毒入口）；② `_fix_tuic_auth()` 拆组合（`%3A` 解码 → uuid/password）；③ `ensure_self_direct()` 注入 `DOMAIN-SUFFIX,<订阅域>,DIRECT` 挂 `render_nodes` 全部 return（clash/singbox/surge/qx/egern）
- **验证**：mihomo SUCCESS；tuic 缺 pwd 14→0；DOMAIN-SUFFIX 双格式注入确认；聚合预热后 200
- **部署**：`bot.py.bak-before-fieldfix-*`（md5 `655424e1…`）+ `convert.py.bak-before-fieldfix-*`/`bak-before-tuicfix-*`（md5 `61af11a4…`）
- **文档**：`FIX-badnode-selfdirect-20261004.md`

### PY-12 短链直出改造（2026-10-01）
- **症状**：取链全是「打开网页」，指定客户端后还要开网页重选；短链对任何 UA 都返回 HTML，粘进客户端拉不到节点
- **根因**：PY-07 的过头设计（`short_open_markup` 无视 client 永远给选择页按钮；`http_short` 无 UA 分支）
- **修复**：① `http_short` 加 UA 感知——浏览器→选择页、客户端/未知→302 直跳；② 四处取链（agg:fmt/sub:pick/sub:shortpick/collect:fmt）统一 `short_result_text` + `short_result_markup`（短链直出 + `CopyTextButton` 复制 + 深链一键导入）；③ 修 `format_label('smart')` 折叠成 "Clash Meta"；④ bot.py 统一 LF（原 CRLF/LF 混合）
- **验证**：`tests/test_short_direct.py` 36 用例 + `tests/test_short_e2e.py` 16 用例；线上 curl 实测（浏览器 HTML / clash 302 / 空 UA 302 / 带格式 302）
- **文档**：`FIX-shortdirect-20261001.md`；备份 `bot.py.bak-before-shortdirect-20261001`、`versions/bot.py.v20261001-shortdirect`

### PY-07 短链深链两步改造 + 规则代理 env 化（2026-09-27 · 09-29 补录）
- ① 短链结果**始终先打开网页选择页**（不让 Telegram 直接下载；按钮「打开短链」→「打开选择页」）
- ② 新增 `aggregate_picker()` 聚合订阅**两级菜单**（平台 → 客户端）；帮助文案补 `/nodes`
- `adblock_ext.py` / `routing_ext.py` 规则代理 env 化：`AD_RULE_PROXY` / `ROUTE_PROXY`（`.env` 注入，默认 fallback `example.com`）
- 备份点：`bot.py.bak-before-short-deeplink-20260927-{081959,083900}`；`*.bak-before-envdriven-20260927-072800`
- ⚠️ 该批当时**未入任何档案**（无 FIX/memory）→ 2026-09-29 依 VPS 备份链补录，详见 `memory/2026-09-27.md`
- ⚠️ **PY-12（10-01）已修正其过头设计**：短链恢复为「浏览器→选择页、客户端→302」双轨

### PY-06 渲染层名称唯一化缺口（2026-09-29）
- **缺口**：`render_nodes` 中 singbox/surge/qx/egern 渲染器未做名称唯一化 → 同名节点产出重复 tag → **sing-box 内核 FATAL 拒绝整份配置**（实测）；Clash 侧 `to_clash` 有内部兜底、其余格式没有
- **修复**：`render_nodes` 在 sanitize 后统一前置 `dedup_names()`；覆盖 /sub/ /agg/ /collect/ 全部下载路径
- **验证**：`tests/verify_collect_dedup.py` 14 用例（修复前 8/14 → 全绿）；三层去重链核实（入库身份去重 → DB → 渲染名称唯一）；生产快照 3 订阅 × 3 格式 = 9/9 逐字节一致
- **文档**：`FIX-namededup-20260929.md`

### PY-05 流量不显示 + 名称覆盖 + 端点无头（2026-09-17）
- **根因 ①**：流量信息只在正文（Clash 节点名里 `剩余流量：747.65 GB`）→ 新增
  `parse_flow_hints()`（先清零宽字符）+ `_hint_to_gb()` + `apply_flow_hints()`（不覆盖标准头）；
- **根因 ②**：`refresh_sub(rename=True)` 总覆盖用户改名 → db 加 `name_locked` 锁 + 安全 ALTER 迁移；
- **根因 ③**：`/sub/` `/agg/` `/collect/` 无 `content-disposition`/`profile-title`/`subscription-userinfo` → 新增 `sub_meta_headers()`；
- 附带：`pretty_host_name()` 域名兜底名美化（clash.tiramisukk.eu.org→tiramisukk）。

### PY-04 详情页格式按钮改聚合订阅（2026-09-24）
- `sub:fmt:` 回调 target 从单条 → `agg_url(user_id, kind)`；格式自检改 `render_nodes(agg_nodes, kind)`。
- **★ 安全差异**：聚合路径 `/agg/<TG数字ID>/<kind>` **ID 可猜**（单条用随机 token）；靠 `allowed()` 挡未授权；
  多人使用前应给聚合加随机 token。
- 验证：5 格式全 200；mihomo -t 852 节点 successful；`x-node-count: 852` 头。
- **沙箱 mihomo 坑**：DNS 坏 → 必须本地放 `/tmp/geoip.metadb` 并 `-d <dir>` 指向；
  删掉 mmdb 看耗时 146ms→8.9s（触发下载）可证明内核真读了配置。
- base64 格式无深链（DL_TEMPLATES 缺）是预期行为。

### PY-03 去广告/分流双源（2026-09-21）
- 规则源：主 217heidai/adblockfilters + 补充 anti-AD（并集覆盖 87.1%）；路由源见 memory 09-21 表。
- **★ 注入顺序（与 Node 侧同规则）**：`injectRouteRules → injectAdRules → injectAntiAd`
  （都 prepend，后调用排更前；顺序反了国内广告域会被 route-cn 先命中直连）。
- `adblock_ext.py`：**必须 YAML 解析再序列化**，手写缩进会与 PyYAML 风格冲突（`did not find expected key`）。

### PY-02 订阅格式兼容性修复（2026-09-13~14）
- Clash/sing-box/base64 系列修复；详见 memory 2026-09-14。

### PY-01 早期修复群（2026-09-10~12）
- 按钮交互 / 格式选择页 / 短链 / 订阅详情页 / 无效订阅自动丢弃 / 主菜单。

## 常用操作

```bash
# 检查服务
ssh root@192.236.222.232 'systemctl is-active subs-bot; journalctl -u subs-bot -n 30'
# 日志关键词
journalctl -u subs-bot | grep -E "ERROR|Traceback"
# 测试
python3 test_adblock.py   # 55 用例（在项目目录）
```

## 关联
- 端到端验证法、部署核验同样适用于 Node 侧（见 substore-bot/KB.md §5）。
- 对外文档成稿：`shared/repo-reports/subs-bot/README(.en).md`。