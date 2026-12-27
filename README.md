# subs-bot · Telegram 订阅管理机器人（Python）

> 基于 **python-telegram-bot** 的多模块订阅管理机器人：订阅收录 / 流量到期 / 多客户端格式转换 / 短链分发 / 回收站 / 内联私密分享，并扩展了 **去广告、分流规则、授权审批、anytls 兼容、AI API 识别（Rich 表格）** 等模块；自带 HTTP 分发服务（aiohttp）与 SQLite 存储。

<p>
  <img alt="python" src="https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white" />
  <img alt="ptb" src="https://img.shields.io/badge/python--telegram--bot-22.x-2CA5E0" />
  <img alt="db" src="https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white" />
  <img alt="license" src="https://img.shields.io/badge/license-MIT-blue" />
</p>

> 📌 本文中的域名与机器人用户名均为占位符（`example.com` / `@your_bot`），部署时请替换为你自己的。
> 本项目基于 [Wumingyd/subs-bot](https://github.com/Wumingyd/subs-bot) 二次开发。

---

## ✨ 功能总览

| 模块 | 能力 |
|---|---|
| 📥 订阅管理 | 多链接批量收录；`.txt/.log/.yaml/.yml` 文档解析；自动命名（配置名优先）；URL 去重；**回收站（30 天可恢复）** |
| 📊 流量 / 到期 | 响应头 + 正文线索双路解析（含零宽字符清洗）；手动设定流量 / 到期；哨兵值识别；**源站未提供时显示 `不限量` / `长期有效`** |
| 🔗 格式转换 | 多客户端目标（安卓 / iOS / 电脑 / 通用 两级菜单）+ ✨ 智能适配；客户端深链一键导入；`/formats` 查看全部 |
| 🌐 分发 | 订阅链接 `/sub/{token}`（每订阅独立 token）/ 聚合 `/agg/{token}` / 单节点合集 `/collect/{token}` / 短链 `/s/{code}` / 二维码 `/q/{code}` / 探针页 `/p/{code}`；**令牌一键重置** |
| 📇 订阅详情卡 | 流量进度条、剩余、到期、协议分布、**国家/地区分布**（`🌏 🇭🇰3 🇯🇵2 …`）、**短链行**、可展开节点列表、最低延迟 |
| 🧩 单节点合集 | 零散节点自动汇集：国家分布 / 节点清单 / 选格式页 / 延迟测试·清理 / 刷新去重 / 整小订阅 / 入口出口测试 / 导出 |
| 🔎 查询 | `/s` 搜索 / `/g` GitHub 代码搜索 / `/o` 导出搜索结果 / `/d` 删除匹配 / 内联 `@bot 关键词` |
| 🎁 私密分享 | `@bot Share [x份数] [id用户] [s分钟]` 生成私密提取卡片；领取计数实时同步；可限定接收人 |
| 🧪 AI API 识别 | `/ai` 或直接发送 API 地址 + Key（`.env` / JSON / curl / 多行）→ 自动探测 `/models` → **Rich Message 原生表格**（接口可用性 + 模型清单）；Key 永不回显 |
| 🛠 工具 | `/ping` 节点延迟测试 · `/rule` 订阅处理规则 · `/i` 内联排序 · `/renumber` 重置编号 · `/path` 路径→名称映射 · `/share` 取单订阅 · `/sort` 排序 · `/temp` 临时节点 |
| 🛡 去广告 | `/ad lite\|full\|off`；217heidai/adblockfilters 等上游；引用远程规则集 + 客户端深链 |
| 🚦 分流规则 | `/route on\|off`；AI 服务 / Telegram / 国产直连 / 国外媒体 / 私有网段 独立策略组（多格式） |
| 🧬 anytls 兼容 | `/anytls keep\|hide`：旧内核（sing-box ≤1.11）可隐藏 anytls 节点避免整份配置被拒 |
| 🔐 订阅安全 | `/lock` 订阅防盗用（UA / IP 绑定） |
| 👥 授权审批 | `/auth`：申请 → 管理员一键批准 / 拒绝 → 落库（`auth_users`），无需改 env 重启 |
| 🔄 自动刷新 | 定时静默刷新流量 / 到期（默认开、60 分钟、失败保留旧值） |

## 🏗 系统架构

```
 Telegram ⇄ bot.py（python-telegram-bot, :8787）──► subs.db（SQLite）
                │                                     └ subscriptions / short_links / deleted_subs
                │                                       shares / subscription_rules / auth_users …
                ├─ convert.py        订阅解析 + 客户端格式转换
                ├─ subs_list.py      订阅列表 / 详情卡渲染
                ├─ subs_format.py    格式清单 / 导出格式
                ├─ subs_short.py     短链与结果文案
                ├─ subs_unify.py     节点名统一 / 国家地区识别（REGION_FLAG / unify_region_key）
                ├─ subs_features.py  特性助手（哨兵值 / 网络探针）
                ├─ subs_admin.py / subs_auto.py / subs_guard.py / subs_route.py / subs_share.py
                ├─ ai_probe.py       AI API 地址/Key 识别 + 探测 + Rich 表格
                ├─ probe_ext.py / probe_image.py / probe_page.py / probe_rich.py / probe_limiter.py
                │                    延迟探测 / 表格图片 / 探针页 / Rich 消息 / 限速
                ├─ adblock_ext.py    去广告 + 客户端深链 + 格式清单（唯一数据源）
                ├─ routing_ext.py    分流规则（AI / TG / CN / 媒体 / 私有网段）
                └─ auth_ext.py       授权（申请 → 审批 → 白名单）

 HTTP（aiohttp）: /health /sub/{token}[/{kind}] /agg/{token}[/{kind}] /collect/{token}[/{kind}] /s/{code} /q/{code} /p/{code}
```

| 组件 | 说明 |
|---|---|
| `bot.py` | 主程序：TG 交互 + HTTP 服务 |
| `subs-bot.service` | systemd 常驻，venv 运行，`systemctl restart subs-bot` |
| `data/subs.db` | SQLite 数据库（12 张业务表） |
| nginx | 反代 `/` → `:8787`；`/adrules/`、`/rules/` 走规则集代理 |

## 🗂 仓库结构

```
subs-bot/
├── bot.py                  # 主程序：TG bot + HTTP 服务
├── config.py               # 环境变量加载（.env → 常量）
├── convert.py              # 订阅解析 + 节点格式转换
├── db.py                   # SQLite 数据层
├── kbd.py                  # 键盘排版工具（等宽校验 / 栅格）
├── subs_list.py            # 订阅列表 / 详情卡
├── subs_format.py          # 格式清单与导出
├── subs_short.py           # 短链与结果文案
├── subs_unify.py           # 节点名统一 / 国家地区识别
├── subs_features.py        # 特性助手（哨兵值 / 探针）
├── subs_admin.py / subs_auto.py / subs_guard.py / subs_route.py / subs_share.py
├── ai_probe.py             # AI API 地址/Key 识别、探测、Rich 表格
├── probe_ext.py / probe_image.py / probe_page.py / probe_rich.py / probe_limiter.py
├── adblock_ext.py          # 扩展：去广告 + 深链 + 格式清单
├── routing_ext.py          # 扩展：分流规则（后处理注入）
├── route_groups_ext.py     # 扩展：策略组
├── auth_ext.py             # 扩展：授权审批
├── cnretest_ext.py / compat_ext.py / guard_ext.py / speed_real.py
├── table_image.py          # 延迟测试表格图片（Pillow）
├── audit_names.py          # 静态未定义名检查（tests/test_static_names.py 使用）
├── _botmod.py              # 取「真正在跑的」bot 模块（__main__ 兼容）
├── deploy.sh               # 一键部署（venv + systemd）
├── requirements.txt        # 依赖清单
├── subs-bot.service        # systemd 模板
├── .env.example            # 配置模板（不含密钥）
├── docs/                   # 开发与核验记录（KB.md、FEAT-*/FIX-*、核验报告）
└── tests/                  # 回归测试（run_all.sh 自动发现 test_*.py / verify_*.py）
```

## 🚀 快速开始

**依赖**：Python 3.11+（生产 3.13）、可访问 Telegram 的网络环境。

```bash
# 1) 拉代码
git clone https://github.com/haohanyu1107-dev/subs-bot.git /opt/subs-bot && cd /opt/subs-bot

# 2) 配置
cp .env.example .env
nano .env        # 填 BOT_TOKEN / BOT_USERNAME / ALLOWED_USER_IDS / PUBLIC_BASE_URL

# 3) 一键部署（自动建 venv、装依赖、装 systemd 服务）
./deploy.sh

# 4) 验证
curl http://127.0.0.1:8787/health
journalctl -u subs-bot -f
```

## ⚙️ 配置项（`.env`）

| 变量 | 必填 | 说明 |
|---|---|---|
| `BOT_TOKEN` | ✅ | Telegram bot token |
| `BOT_USERNAME` | ✅ | 机器人用户名（内联功能需要） |
| `ALLOWED_USER_IDS` | ✅ | 管理员 / 白名单，逗号分隔（空 = 公开） |
| `PUBLIC_BASE_URL` | ✅ | 订阅 / 短链公共地址（如 `http://<公网IP>:8787` 或域名） |
| `GITHUB_TOKEN` | 〰️ | 提高 `/g` 搜索 API 限额（可选） |
| `HTTP_HOST` / `HTTP_PORT` | 〰️ | HTTP 服务监听（默认 `0.0.0.0:8787`） |
| `DATA_DIR` / `DB_PATH` | 〰️ | 数据目录 / 数据库路径（默认 `./data/subs.db`） |
| `MAX_DOCUMENT_BYTES` | 〰️ | 上传文件上限（默认 10 MB） |
| `MAX_IMPORTED_NODES` / `MAX_IMPORTED_SUBSCRIPTIONS` | 〰️ | 单次导入上限 |
| `AUTO_FLOW_REFRESH` / `AUTO_FLOW_REFRESH_MINUTES` | 〰️ | 自动刷新开关与间隔（默认开 / 60 分钟） |
| `AD_RULE_PROXY` / `ROUTE_PROXY` | 〰️ | 去广告 / 分流规则集的本机代理前缀（必须填真实域名；留空则直连上游） |

## 🤖 命令一览（☰ 菜单）

| 命令 | 功能 |
|---|---|
| `/start` `/help` | 欢迎 / 帮助菜单 |
| `/list` | 订阅列表（分页 + 编号按钮） |
| `/soon` `/expire` | 临期订阅（14 天内）/ 到期列表 |
| `/agg` `/export` | 聚合订阅链接 / 导出 |
| `/refresh` | 刷新订阅：`/refresh 编号` 或 `/refresh all` |
| `/nodes` | 节点查询：按关键词搜索全部节点 |
| `/ad` | 去广告：`lite` 精简 / `full` 全量 / `off` 关闭 |
| `/lock` | 订阅防盗用（UA / IP 绑定） |
| `/auth` | 授权管理：批准 / 拒绝使用申请（管理员） |
| `/undo` | 撤销最近一次删除 |
| `/route` | 分流规则：`on` 开启 / `off` 关闭 |
| `/formats` | 查看全部可用格式（按系统分类） |
| `/speed` `/ping` | 订阅节点国内真实延迟测试 |
| `/token` | 重置订阅访问令牌：让旧链接立即失效 |
| `/rule` | 管理订阅过滤、重命名和排序规则 |
| `/ai` | 识别并测试 AI API 地址 + Key（支持 `.env` / JSON / curl / 多行） |
| `/short` | 把长链接转成短链 |
| `/s` `/find` | 按关键词搜索订阅 |
| `/g` | 搜索 GitHub 公开代码 |
| `/o` | 导出搜索结果 |
| `/d` `/del` | 按关键词或链接 / 编号删除订阅（30 天内可撤销） |
| `/i` | 切换内联结果排序方式 |
| `/auto` | 配置自动刷新和变化提醒 |
| `/collect` | 单节点合集：一键取聚合链接 |
| `/anytls` | anytls 兼容：`keep` 保留 / `hide` 隐藏（旧内核） |
| `/temp` | 查看 / 清空临时节点 |
| `/path` | 路径关键词 → 配置名称对应 |
| `/renumber` | 重排订阅编号 |
| `/share` | 按编号 / 关键词取单个订阅链接 |
| `/sort` | 切换订阅列表排序：默认 / 流量 / 到期 / 名称 |
| `/rename` | 重命名订阅：`/rename 编号 新名称` |
| `/merge` | 把小订阅节点并入单节点合集 |
| `/menu` `/panel` | 回到主菜单 / 查看 Web 面板地址 |
| `/probe` | 查入口 / 出口（直连 / 中转 / CDN） |
| `/pshare` | 私密分享：限次领取的订阅链接 |
| `/delnode` `/deadnodes` | 移除合集内节点 / 失效节点清单 |

**常驻键盘**（两列等宽，每格「emoji + 空格 + 4 个汉字」）：

```
[📦 订阅列表] [🟠 临期列表]
[📦 聚合订阅] [🔄 更新所有]
[📥 撤销删除] [🧩 节点合集]
[🔑 重置令牌] [🚫 广告过滤]
[🚦 分流规则] [📑 格式列表]
[📶 延迟测试] [🔐 订阅安全]
[👥 授权管理] [📖 帮助菜单]
```

**内联 & 分享**：
- `@your_bot 关键词` — 内联查询自己的订阅 / 临时节点
- `@your_bot Share [x份数] [id用户] [s分钟] 内容` — 生成私密提取卡片（计数实时同步、可限定接收人）

## 🌐 HTTP 端点

| 路径 | 内容 |
|---|---|
| `/health` | 健康检查 |
| `/sub/{token}[/{kind}]` | 单订阅链接（智能适配 = 按 UA 自动选格式） |
| `/agg/{token}[/{kind}]` | 聚合订阅 |
| `/collect/{token}[/{kind}]` | 单节点合集 |
| `/s/{code}[/{kind}]` | 短链跳转（浏览器 → 选择页，客户端 → 直接下发） |
| `/q/{code}[/{kind}]` | 二维码 |
| `/p/{code}` | 入口 / 出口探针页 |

## 🗄 数据库（SQLite · 12 张业务表）

| 表 | 用途 |
|---|---|
| `subscriptions` | 订阅主表（token / 流量 / 到期 / 手动值） |
| `deleted_subs` | 回收站（30 天） |
| `short_links` | 短链映射 |
| `shares` / `share_claims` | 私密分享卡片与领取记录 |
| `subscription_rules` | 订阅处理规则 |
| `path_maps` | 路径 → 配置名映射 |
| `temp_nodes` | 临时节点 |
| `feature_settings` | 功能开关（去广告 / 分流 / anytls） |
| `auth_users` | 授权审批结果 |
| `subscription_refresh` | 自动刷新状态 |
| `meta` | 元信息 |

## 🧠 设计要点

1. **扩展模块「零侵入」**：`routing_ext / adblock_ext / auth_ext` 全部采用「后处理」设计——不改动原有渲染与业务逻辑，只在最终生成的配置里注入规则或追加功能入口。
2. **规则集引用而非展开**：去广告 Lite 版也有 5000+ 行，展开会让配置暴涨且无法跟随上游更新 → 一律引用远程规则集（经 `/adrules/` 本机代理，规避 GitHub 直连超时）。
3. **格式清单唯一数据源**：`FORMAT_PLATFORMS`（adblock_ext）同时驱动 TG 选择器与文字列表，避免两处漂移。
4. **哨兵值兼容**：机场用天文数字表示「不限量」→ 统一在 `subs_features` 处理，展示层永不出现 9999999999 GB；源站未给流量 / 到期时按 `不限量` / `长期有效` 展示。
5. **anytls 兼容开关**：旧内核见到 anytls 会拒绝加载整份配置 → `/anytls hide` 一键剔除。
6. **授权回调必须排在白名单拦截之前**：未授权用户点「申请使用」这个动作本身要放行。
7. **分享领取状态同步**：分享卡片的 `claimed/max` 计数在每次领取后同步回群聊内联消息。
8. **失败保留**：自动刷新与手动刷新在 403 / 429 / 超时场景一律保留旧流量与到期数据。
9. **AI Key 脱敏**：`ai_probe` 的任何输出与日志都不回显完整 Key；探测走 `guard_url` 防 SSRF。
10. **Rich 消息降级**：`probe_rich.send_rich` 失败自动回退普通 HTML 文本。

## 🧪 测试

测试位于 `tests/`（`test_*.py` / `verify_*.py`，`run_all.sh` 自动发现，逐个独立进程 + 临时 `DB_PATH` / `DATA_DIR`）：

```bash
sh tests/run_all.sh                      # 全量（当前 59 个）
/opt/subs-bot/.venv/bin/python tests/test_ai_probe.py     # 单个
```

- 跑测试前确保 `DB_PATH` / `DATA_DIR` 指向临时目录（`run_all.sh` 已内置隔离，并强制 `BOT_TOKEN=TEST:NO-SEND`）。
- 少数测试依赖外部环境（如 `test_probe_image.py` 需要 Pillow 渲染、`verify_collect_dedup.py` 需要 sing-box），缺失时属环境性失败。

## 🛠 运维

```bash
systemctl restart subs-bot        # 重启
journalctl -u subs-bot -f         # 日志
# 备份：拷 data/ 整目录（或 subs.db 单文件）即可
# 回滚：git checkout + systemctl restart（或恢复 subs.db 备份）
```

## 🙏 致谢 / License

- [Wumingyd/subs-bot](https://github.com/Wumingyd/subs-bot)（复刻自 @MxlDYBot）— 上游框架
- [python-telegram-bot](https://github.com/python-telegram-bot/python-telegram-bot) — TG 框架
- [217heidai/adblockfilters](https://github.com/217heidai/adblockfilters) · [MetaCubeX/meta-rules-dat](https://github.com/MetaCubeX/meta-rules-dat) · [VPSDance/ai-proxy-rules](https://github.com/VPSDance/ai-proxy-rules) — 规则源

[MIT](LICENSE) © 2026 haohan
