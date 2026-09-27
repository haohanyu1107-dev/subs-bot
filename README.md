# Subs Bot · Telegram 订阅机器人（Python）

> 基于 **python-telegram-bot** 的多模块订阅管理机器人：订阅收录 / 流量查询 / 24 种客户端格式转换 / 短链分发 / 回收站 / 内联私密分享，并扩展了 **去广告、分流规则、授权审批、anytls 兼容** 等模块；自带 HTTP 分发服务与 SQLite 存储。

<p>
  <img alt="python" src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" />
  <img alt="ptb" src="https://img.shields.io/badge/python--telegram--bot-21.x-2CA5E0" />
  <img alt="db" src="https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white" />
  <img alt="status" src="https://img.shields.io/badge/status-production-success" />
</p>

> 📌 本文中的域名与机器人用户名均为占位符（`example.com` / `@your_bot`），部署时请替换为你自己的。
> 本项目基于 [Wumingyd/subs-bot](https://github.com/Wumingyd/subs-bot) 二次开发。仅供个人学习与合法用途。

---

## ✨ 功能总览

| 模块 | 能力 |
|---|---|
| 📥 订阅管理 | 多链接批量收录；`.txt/.log/.yaml/.yml` 文档解析；自动命名（配置名优先）；URL 去重；**回收站（30 天可恢复）** |
| 📊 流量 / 到期 | 响应头 + 正文线索双路解析（含零宽字符清洗）；手动设定流量 / 到期；「不限量」哨兵值识别 |
| 🔗 格式转换 | **24 个客户端目标**（安卓 / iOS / 电脑 / 通用两级菜单）+ ✨智能适配；客户端深链一键导入 |
| 🌐 分发 | 订阅链接（每订阅独立 token）/ 聚合 / 单节点合集 / 短链 `/s/{code}`；**令牌一键重置** |
| 🔎 查询 | `/s` 搜索 / `/g` GitHub 代码搜索 / `/o` 导出搜索结果 / `/d` 删除匹配 / 内联 `@bot 关键词` |
| 🎁 私密分享 | `@bot Share [x份数] [id用户] [s分钟]` 生成私密提取卡片；领取计数实时同步；可限定接收人 |
| 🛠 工具 | `/ping` 节点延迟测试 · `/ai` 批量测 OpenAI 兼容接口 · `/rule` 订阅处理规则 · `/i` 内联排序 · `/renumber` 重置编号 · `/path` 路径→名称映射 |
| 🛡 去广告 | `/ad lite\|full\|off`；217heidai/adblockfilters 20+ 上游；引用远程规则集 + 客户端深链 |
| 🚦 分流规则 | `/route on\|off`；AI 服务 / Telegram / 国产直连 / 国外媒体 / 私有网段 独立策略组（8 种格式） |
| 🧬 anytls 兼容 | `/anytls keep\|hide`：旧内核（sing-box ≤1.11）可隐藏 anytls 节点避免整份配置被拒 |
| 👥 授权审批 | `/auth`：申请 → 管理员一键批准 / 拒绝 → 落库（`auth_users`），无需改 env 重启 |
| 🔄 自动刷新 | 定时静默刷新流量 / 到期（默认开、60 分钟、失败保留旧值） |

## 🏗 系统架构

```
 Telegram ⇄ bot.py（python-telegram-bot v21, :8787）──► subs.db（SQLite）
                │                                        └ subscriptions / short_links / deleted_subs
                │                                          shares / subscription_rules / auth_users …
                ├─ convert.py        订阅解析 + 24 客户端格式转换
                ├─ subs_features.py  特性助手（哨兵值 / 网络探针）
                ├─ adblock_ext.py    去广告 + 客户端深链 + 格式清单（唯一数据源）
                ├─ routing_ext.py    分流规则（AI / TG / CN / 媒体 / 私有网段）
                └─ auth_ext.py       授权（申请 → 审批 → 白名单）

 HTTP（aiohttp）: /health /sub/{token}/{kind} /agg/{uid}/{kind} /collect/{uid}/{kind} /s/{code}
```

| 组件 | 说明 |
|---|---|
| `bot.py` | 主程序：TG 交互 + HTTP 服务（约 5.2k 行） |
| `subs-bot.service` | systemd 常驻，venv 运行，`systemctl restart subs-bot` |
| `data/subs.db` | SQLite 数据库（12 张业务表） |
| nginx | 反代 `/` → `:8787`；`/adrules/`、`/rules/` 走规则集代理 |

## 🗂 仓库结构

```
subs-bot/
├── bot.py                  # 主程序：TG bot + HTTP 服务（~5.2k 行）
├── config.py               # 环境变量加载（.env → 常量）
├── convert.py              # 订阅解析 + 节点格式转换（~1.6k 行）
├── db.py                   # SQLite 数据层（~810 行）
├── subs_features.py        # 特性助手：订阅处理规则 / 探针
├── routing_ext.py          # 扩展：分流规则（后处理注入）
├── adblock_ext.py          # 扩展：去广告 + 深链 + 格式清单
├── auth_ext.py             # 扩展：授权审批
├── deploy.sh               # 一键部署（venv + systemd）
├── requirements.txt        # 依赖清单
├── subs-bot.service        # systemd 模板
├── .env.example            # 配置模板（不含密钥）
└── tests/                  # 开发期测试（routing / adblock / auth / 校验脚本）
```

## 🚀 快速开始

**依赖**：Python 3.12、可访问 Telegram 的网络环境。

```bash
# 1) 拉代码
git clone <your-repo> /opt/subs-bot && cd /opt/subs-bot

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
| `MAX_IMPORTED_NODES` | 〰️ | 单次导入节点上限（默认 500） |
| `AUTO_FLOW_REFRESH` `_MINUTES` | 〰️ | 自动刷新开关与间隔（默认开 / 60 分钟） |

## 🤖 命令一览

| 命令 | 功能 |
|---|---|
| `/start` `/help` | 欢迎 / 帮助菜单 |
| `/list` | 订阅列表（分页 + 编号按钮） |
| `/expire` | 临期订阅（14 天内） |
| `/export [格式]` | 导出 / 聚合节点 |
| `/short <链接>` | 生成短链 |
| `/s <关键词>` | 搜索订阅 |
| `/g <关键词/链接>` | GitHub 公开代码搜索 |
| `/o <关键词>` | 导出搜索结果 |
| `/d <关键词/链接>` | 按名称 / 链接删除订阅 |
| `/i <排序方式>` | 切换内联排序 |
| `/ai` | 批量测试 OpenAI 兼容 API |
| `/rule` | 订阅处理规则（include/exclude/rename/sort/dedup） |
| `/ping` | 节点延迟测试 |
| `/auto` | 自动刷新与变化提醒配置 |
| `/token` | 重新生成订阅访问令牌 |
| `/temp` | 临时节点列表（`/temp clear` 清空） |
| `/path` | 路径关键词 → 配置名映射 |
| `/renumber` | 重置列表编号 |
| `/ad` `/route` | 去广告 / 分流开关 |
| `/anytls` | anytls 兼容开关（keep / hide） |
| `/formats` | 全部格式（按系统分类） |
| `/auth` | 授权管理（管理员） |

**常驻键盘**：
```
[📦 订阅列表] [🟠 临期列表]      [📦 聚合订阅] [🔄 更新所有]
[🔢 重置编号] [♻️ 撤销删除]      [🧩 单节点合集] [🧭 路径对应]
[⚙️ 规则管理] [📶 延迟测试]      [🔄 自动刷新] [🔑 重置令牌]
[🛡 去广告]  [🚦 分流规则]       [🧩 格式列表] [👥 授权管理]
[❓ 帮助菜单]
```

**内联 & 分享**：
- `@your_bot 关键词` — 内联查询自己的订阅 / 临时节点
- `@your_bot Share [x份数] [id用户] [s分钟] 内容` — 生成私密提取卡片（计数实时同步、可限定接收人）

## 🌐 HTTP 端点

| 路径 | 内容 |
|---|---|
| `/health` | 健康检查 |
| `/sub/{token}/{kind}` | 单订阅链接（智能适配 = 按 UA 自动选格式） |
| `/agg/{user_id}/{kind}` | 聚合订阅 |
| `/collect/{user_id}/{kind}` | 单节点合集 |
| `/s/{code}[/{kind}]` | 短链跳转 |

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

1. **扩展模块「零侵入」**：`routing_ext / adblock_ext / auth_ext` 全部采用「后处理」设计——不改动原有渲染与业务逻辑，只在最终生成的配置里注入规则或追加功能入口
2. **规则集引用而非展开**：去广告 Lite 版也有 5000+ 行，展开会让配置暴涨且无法跟随上游更新 → 一律引用远程规则集（经 `/adrules/` 本机代理，规避 GitHub 直连超时）
3. **格式清单唯一数据源**：`FORMAT_PLATFORMS`（adblock_ext）同时驱动 TG 选择器与文字列表，避免两处漂移
4. **哨兵值兼容**：机场用天文数字表示「不限量」→ 统一在 `subs_features` 处理，展示层永不出现 9999999999 GB
5. **anytls 兼容开关**：旧内核见到 anytls 会拒绝加载整份配置 → `/anytls hide` 一键剔除
6. **授权回调必须排在白名单拦截之前**：未授权用户点「申请使用」这个动作本身要放行
7. **分享领取状态同步**：分享卡片的 `claimed/max` 计数在每次领取后同步回群聊内联消息
8. **失败保留**：自动刷新与手动刷新在 403 / 429 / 超时场景一律保留旧流量与到期数据

## 🧪 测试

开发期测试位于 `tests/`（routing / adblock / auth / 导入去重 / 修复验证等脚本）：

```bash
python tests/test_routing_py.py      # 分流规则注入
python tests/test_adblock.py         # 去广告注入
python tests/verify_auth_e2e.py      # 授权流程端到端
python tests/test_repair.py          # 数据修复工具
```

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

License: 未指定（建议随上游或 MIT）。仅供个人学习与合法用途。