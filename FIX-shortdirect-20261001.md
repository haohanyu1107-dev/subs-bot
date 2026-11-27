# FIX：短链直出改造 —— 取链不再强制开网页（PY-12）

> 日期：2026-10-01 · 项目：@haohan_chatBot（Python bot `/opt/subs-bot`）
> 关联：PY-07（本次是它的回退修正）· 测试 `tests/test_short_direct.py`（36）+ `tests/test_short_e2e.py`（16）

## 症状（用户报告）

「@haohan_chatBot 机器人取短链怎么全是打开网页取链接，指定客户端、平台后直接输出订阅链接」

具体表现：
1. TG 里选完「平台 → 客户端」后，消息只给一个 **「🌐 打开选择页」按钮**，用户还得再开网页重选一次客户端；
2. 短链 `/s/{code}` **对任何 UA 都返回 HTML 选择页**（线上实测：clash-verge UA 拿到 `text/html`）；
3. 短链粘进客户端 → 拉到的是 HTML → 导入失败或 0 节点。

## 根因

**PY-07（09-27）「短链深链两步改造」的有意设计**：当时为避免「Telegram 直接下载」，把取链改成两步——
先开网页选择页，网页里再选客户端。但它做了三件过头的事：

| # | 改动 | 后果 |
|---|---|---|
| 1 | `short_open_markup()` 无视 `client` 参数，永远返回「🌐 打开选择页」按钮 | 选完客户端等于白选，还得去网页重选 |
| 2 | `http_short` 对**所有 UA** 返回 HTML 选择页（无 UA 分支） | 短链无法作为客户端订阅地址 |
| 3 | 结果消息只放短链文本，不放深链 | 浏览器用户也没法一键导入 |

设计初衷（不让 TG 直接下载）与用户诉求（直接给可用链接）冲突——修正为**双轨**：
浏览器给选择页（保留 PY-07 意图），客户端直接 302（满足直出诉求）。

## 修复内容

### ① `http_short` 加 UA 感知（核心）

```python
# 客户端 UA 直接跳转：短链粘进客户端就能订阅，不再强制开网页。
if not wants_html_picker(request.headers.get("User-Agent", "")):
    raise web.HTTPFound(target)
```

`wants_html_picker()` 判定（保守策略）：
- 命中**客户端特征**（clash/mihomo/shadowrocket/sing-box/v2rayng/…）→ 直接 302
- 命中**浏览器特征**（mozilla/applewebkit/chrome//safari//firefox//…）→ HTML 选择页
- **未知/空 UA → 302**（新客户端不带特征时也能直接用；curl 实测跟随重定向拿 YAML）

### ② 四处取链输出统一为「直出短链 + 复制按钮 + 深链」

| 入口 | 旧行为 | 新行为 |
|---|---|---|
| `agg:fmt:`（聚合） | 打开选择页按钮 | 短链直出 + `📋 复制订阅链接` + `📲 一键导入` |
| `sub:pick:`（详情页取链） | 打开选择页按钮 | 同上 |
| `sub:shortpick:`（详情页短链） | 打开选择页按钮 | 同上 |
| `collect:fmt:`（合集） | 明文长链 + 打开按钮 | 统一走短链 + 复制按钮 |

新工具函数：
- `short_result_text(label, scope, subtitle, short, client, deeplink_name)`：正文 = 标题 + 说明 + `<code>短链</code>` + `📲 一键导入 XX`（深链）
- `short_result_markup(short, back_label, back_callback)`：按钮 = `📋 复制订阅链接`（`CopyTextButton`）+ 返回

### ③ 顺手修复 `format_label('smart')`

此前 `smart` 不在 `FORMAT_GROUPS` 里 → `normalize_format` 折叠成 clash → 显示 **"Clash Meta"**。
修复：先查 `FORMAT_LABELS`（smart → 智能适配）。

### ④ `cmd_short`（手动短链）同步加复制按钮

## 验证

### 单元/集成（本地 + VPS 双跑全绿）

| 测试 | 结果 |
|---|---|
| `tests/test_short_direct.py`（新，36 用例） | 36/36：UA 判定矩阵 / http_short 302 / 按钮结构 / 源码检查 |
| `tests/test_short_e2e.py`（新，16 用例） | 16/16：mock 回调走完整 on_callback，验证消息文本+按钮+短链 target |
| `tests/test_collect_probe.py` | 19/19 |
| `tests/test_panel_cleanup.py` | 35/35 |
| `tests/test_refresh_guard.py` | 5/5 |
| `tests/test_auto_refresh.py` | 7/7 |
| `tests/test_layer3.py` | 6/6 |

### 线上实测（部署后）

| 场景 | 结果 |
|---|---|
| 浏览器 UA → `/s/QL3JI7Gv` | `200 text/html`（选择页保留） |
| clash-verge UA → 短链 | `302 → /sub/<token>/clash` ✅ |
| Shadowrocket UA → 短链 | `302` ✅ |
| 空 UA / curl → 短链 | `302` ✅ |
| 客户端 UA 跟随重定向 | 拿到 Clash YAML 正文 ✅ |
| `/s/{code}/singbox` | `302 → /sub/<token>/singbox` ✅ |
| smart 短链（无后缀） | clash UA → 302；浏览器 → HTML ✅ |

## 部署记录

- 备份：`bot.py.bak-before-shortdirect-20261001`（VPS）· `versions/bot.py.v20261001-shortdirect`（本地）
- 改前快照：`versions/bot.py.v20261001-shortdirect-pre`
- 新 sha256：`e1d165ac17876fe0…`（本地 = VPS，部署后复测 md5 一致）
- 流程：`_incoming` → sha256 → py_compile → mv → `systemctl restart subs-bot` → active → 线上 curl 实测
- 行尾：顺带把 bot.py 统一为 LF（原为 4754 行 CRLF + 其余 LF 混合，`file_edit` 匹配失败之源）

## 教训

1. **PY-07 的教训**：为防「TG 直接下载」把短链一刀切成网页入口 → 客户端侧完全不可用。
   正确解法是**按访问者分流**（浏览器/客户端双轨），而不是全局切死。
2. **短链语义**：用户把短链粘进客户端是刚需场景，任何「短链只能开网页」的设计都会被打回。
3. **混合行尾是编辑事故源**：`file_edit` 精确匹配在 CRLF/LF 混合文件上会间歇失败 → 统一 LF。
