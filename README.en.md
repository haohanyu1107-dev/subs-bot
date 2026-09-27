# Subs Bot · Telegram Subscription Bot (Python)

> A multi-module Telegram subscription manager built on **python-telegram-bot**: subscription intake, traffic queries, 24-client format conversion, short-link distribution, a recycle bin, and inline private sharing — plus extensions for **ad-blocking, routing rules, an approval workflow, and anytls compatibility**. Ships with its own HTTP distribution service and SQLite storage.

<p>
  <img alt="python" src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" />
  <img alt="ptb" src="https://img.shields.io/badge/python--telegram--bot-21.x-2CA5E0" />
  <img alt="db" src="https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white" />
  <img alt="status" src="https://img.shields.io/badge/status-production-success" />
</p>

> 📌 Domains and bot usernames are placeholders (`example.com` / `@your_bot`).
> Based on [Wumingyd/subs-bot](https://github.com/Wumingyd/subs-bot). Personal use / learning only.

---

## ✨ Features

| Module | Highlights |
|---|---|
| 📥 Subscription intake | Batch link import; `.txt/.log/.yaml/.yml` upload parsing; auto-naming; URL dedupe; **recycle bin (30 days)** |
| 📊 Traffic & expiry | Header + body-hint dual parsing (zero-width char cleaning); manual overrides; "unlimited" sentinel handling |
| 🔗 Format conversion | **24 client targets** (Android / iOS / Desktop / Generic two-level menus) + ✨ Smart-Adapt; client deeplinks |
| 🌐 Distribution | Per-subscription token links / aggregate / node-collection / short links `/s/{code}`; one-tap **token reset** |
| 🔎 Search | `/s` subscriptions · `/g` GitHub code search · `/o` export results · `/d` delete matches · inline `@bot keyword` |
| 🎁 Private sharing | `@bot Share [count] [user_id] [minutes] content` → claim cards with live counter sync & recipient locking |
| 🛠 Utilities | `/ping` latency test · `/ai` batch OpenAI-compatible endpoint test · `/rule` subscription rules · `/i` inline sort · `/renumber` · `/path` mappings |
| 🛡 Ad-blocking | `/ad lite\|full\|off`; 217heidai/adblockfilters 20+ upstreams; remote rule-set refs + deeplinks |
| 🚦 Routing rules | `/route on\|off`; separate policy groups for AI / Telegram / CN-direct / streaming / private nets (8 formats) |
| 🧬 anytls compatibility | `/anytls keep\|hide`: hide anytls nodes for old kernels (sing-box ≤ 1.11) that would reject the whole config |
| 👥 Approval workflow | `/auth`: apply → admin approve/deny → persisted in `auth_users`; no env edits or restart |
| 🔄 Auto refresh | Scheduled silent flow/expiry refresh (on by default, 60 min, old values kept on failure) |

## 🏗 Architecture

```
 Telegram ⇄ bot.py (python-telegram-bot v21, :8787) ──► subs.db (SQLite)
                │                                        └ subscriptions / short_links / deleted_subs
                │                                          shares / subscription_rules / auth_users …
                ├─ convert.py        parsing + 24-client format conversion
                ├─ subs_features.py  feature helpers (sentinels / probes)
                ├─ adblock_ext.py    ad-blocking + deeplinks + format catalog
                ├─ routing_ext.py    routing rules (AI / TG / CN / media / private)
                └─ auth_ext.py       authorization (apply → approve → whitelist)

 HTTP (aiohttp): /health /sub/{token}/{kind} /agg/{uid}/{kind} /collect/{uid}/{kind} /s/{code}
```

| Component | Notes |
|---|---|
| `bot.py` | Main program: TG handlers + HTTP server (~5.2k lines) |
| `subs-bot.service` | systemd service (venv), `systemctl restart subs-bot` |
| `data/subs.db` | SQLite database (12 business tables) |
| nginx | `/` → `:8787`; `/adrules/`, `/rules/` for rule-set proxying |

## 🗂 Repository Layout

```
subs-bot/
├── bot.py                  # main program: TG bot + HTTP server (~5.2k lines)
├── config.py               # env loading (.env → constants)
├── convert.py              # subscription parsing + format conversion (~1.6k lines)
├── db.py                   # SQLite data layer (~810 lines)
├── subs_features.py        # helpers: subscription rules / probes
├── routing_ext.py          # extension: routing rules (post-processing)
├── adblock_ext.py          # extension: ad-blocking + deeplinks + format catalog
├── auth_ext.py             # extension: approval workflow
├── deploy.sh               # one-shot deploy (venv + systemd)
├── requirements.txt
├── subs-bot.service
├── .env.example
└── tests/                  # dev-time tests (routing / adblock / auth / checks)
```

## 🚀 Quick Start

**Requirements**: Python 3.12, network access to Telegram.

```bash
# 1) Clone
git clone <your-repo> /opt/subs-bot && cd /opt/subs-bot

# 2) Configure
cp .env.example .env
nano .env        # BOT_TOKEN / BOT_USERNAME / ALLOWED_USER_IDS / PUBLIC_BASE_URL

# 3) Deploy (venv + deps + systemd)
./deploy.sh

# 4) Verify
curl http://127.0.0.1:8787/health
journalctl -u subs-bot -f
```

## ⚙️ Configuration (`.env`)

| Variable | Required | Description |
|---|---|---|
| `BOT_TOKEN` | ✅ | Telegram bot token |
| `BOT_USERNAME` | ✅ | Bot username (needed for inline mode) |
| `ALLOWED_USER_IDS` | ✅ | Admins/whitelist, comma separated (empty = public) |
| `PUBLIC_BASE_URL` | ✅ | Public base for subscription/short links |
| `GITHUB_TOKEN` | 〰️ | Raises `/g` search API limits (optional) |
| `HTTP_HOST` / `HTTP_PORT` | 〰️ | HTTP listener (default `0.0.0.0:8787`) |
| `DATA_DIR` / `DB_PATH` | 〰️ | Data dir / DB path (default `./data/subs.db`) |
| `MAX_DOCUMENT_BYTES` | 〰️ | Upload size limit (default 10 MB) |
| `MAX_IMPORTED_NODES` | 〰️ | Nodes per import (default 500) |
| `AUTO_FLOW_REFRESH` `_MINUTES` | 〰️ | Auto-refresh toggle & interval (on / 60 min) |

## 🤖 Commands

| Command | Description |
|---|---|
| `/start` `/help` | Welcome / help menu |
| `/list` | Subscription list (paged, numbered buttons) |
| `/expire` | Expiring within 14 days |
| `/export [format]` | Export / aggregate nodes |
| `/short <url>` | Create a short link |
| `/s <keyword>` | Search subscriptions |
| `/g <keyword/url>` | GitHub public code search |
| `/o <keyword>` | Export search results |
| `/d <keyword/url>` | Delete subscriptions by name/link |
| `/i <sort>` | Toggle inline sorting |
| `/ai` | Batch-test OpenAI-compatible APIs |
| `/rule` | Subscription processing rules (include/exclude/rename/sort/dedup) |
| `/ping` | Node latency test |
| `/auto` | Auto-refresh & change alerts |
| `/token` | Regenerate subscription access token |
| `/temp` | Temp node list (`/temp clear` to wipe) |
| `/path` | Path keyword → profile-name mappings |
| `/renumber` | Renumber the list |
| `/ad` `/route` | Ad-block / routing toggles |
| `/anytls` | anytls compatibility (keep / hide) |
| `/formats` | All formats by platform |
| `/auth` | Authorization panel (admins) |

**Persistent keyboard**: 📦 List · 🟠 Expiring · 📦 Aggregate · 🔄 Update-all · 🔢 Renumber · ♻️ Undo-delete · 🧩 Node collection · 🧭 Path maps · ⚙️ Rules · 📶 Latency · 🔄 Auto-refresh · 🔑 Reset token · 🛡 Adblock · 🚦 Routing · 🧩 Formats · 👥 Auth · ❓ Help

**Inline & sharing**:
- `@your_bot keyword` — inline query your own subscriptions / temp nodes
- `@your_bot Share [count] [user_id] [minutes] content` — private claim cards (live counter sync, recipient locking)

## 🌐 HTTP Endpoints

| Path | Content |
|---|---|
| `/health` | Health check |
| `/sub/{token}/{kind}` | Per-subscription link (smart mode auto-detects format by UA) |
| `/agg/{user_id}/{kind}` | Aggregate subscription |
| `/collect/{user_id}/{kind}` | Node collection |
| `/s/{code}[/{kind}]` | Short-link redirect |

## 🗄 Database (SQLite · 12 business tables)

| Table | Purpose |
|---|---|
| `subscriptions` | Main table (token / traffic / expiry / manual overrides) |
| `deleted_subs` | Recycle bin (30 days) |
| `short_links` | Short-link mapping |
| `shares` / `share_claims` | Private share cards & claims |
| `subscription_rules` | Subscription processing rules |
| `path_maps` | Path → profile-name maps |
| `temp_nodes` | Temporary nodes |
| `feature_settings` | Feature toggles (adblock / routing / anytls) |
| `auth_users` | Approval results |
| `subscription_refresh` | Auto-refresh state |
| `meta` | Metadata |

## 🧠 Design Notes

1. **Zero-intrusion extensions**: `routing_ext / adblock_ext / auth_ext` only *post-process* generated configs — original rendering and business logic stay untouched
2. **Rule-set references, not expansion**: even the Lite ad list is 5,000+ lines; configs reference remote rule sets (served through the local `/adrules/` proxy to dodge GitHub timeouts)
3. **Single source of truth for formats**: `FORMAT_PLATFORMS` drives both the TG picker and text listings
4. **Sentinel compatibility**: providers use huge numbers for "unlimited" — normalized in `subs_features` so the UI never shows 9999999999 GB
5. **anytls toggle**: old kernels reject configs containing anytls → `/anytls hide` strips them in one step
6. **Auth callback ordering**: the "apply" action must pass *before* whitelist gating, by design
7. **Share counter sync**: each claim updates the original inline card's `claimed/max`
8. **Failure keeps data**: auto/manual refresh never wipes old traffic/expiry on 403 / 429 / timeouts

## 🧪 Testing

Dev-time tests under `tests/`:

```bash
python tests/test_routing_py.py      # routing injection
python tests/test_adblock.py         # ad-block injection
python tests/verify_auth_e2e.py      # approval flow end-to-end
python tests/test_repair.py          # data repair utilities
```

## 🛠 Operations

```bash
systemctl restart subs-bot        # restart
journalctl -u subs-bot -f         # logs
# Backup: copy data/ (or just subs.db)
# Rollback: git checkout + systemctl restart (or restore subs.db backup)
```

## 🙏 Credits / License

- [Wumingyd/subs-bot](https://github.com/Wumingyd/subs-bot) (a remake of @MxlDYBot) — upstream framework
- [python-telegram-bot](https://github.com/python-telegram-bot/python-telegram-bot) — TG framework
- [217heidai/adblockfilters](https://github.com/217heidai/adblockfilters) · [MetaCubeX/meta-rules-dat](https://github.com/MetaCubeX/meta-rules-dat) · [VPSDance/ai-proxy-rules](https://github.com/VPSDance/ai-proxy-rules) — rule sources

License: unspecified (follow upstream or MIT recommended). Personal/legal use only.