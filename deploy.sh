#!/usr/bin/env bash
# ============================================================================
#  subs-bot 一键部署脚本（VPS 版）
#  用途：在 VPS 上部署 TG 订阅管理机器人
#  用法：
#     方式1: 本机跑完 ./deploy.sh，再在 VPS 上手动执行生成的命令
#     方式2: 直接在 VPS 上跑：bash <(curl -fsSL https://raw.githubusercontent.com/haohanyu1107-dev/subs-bot/main/deploy.sh)
#  前提：Python 3.11+、systemd、能访问 Telegram
# ============================================================================
set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-/opt/subs-bot}"
REPO_URL="${REPO_URL:-https://github.com/haohanyu1107-dev/subs-bot.git}"

echo "=== subs-bot deploy ==="
echo "  install dir: ${INSTALL_DIR}"
echo "  repo       : ${REPO_URL}"

# 0) 系统依赖（Debian/Ubuntu；CentOS/RHEL 请换 dnf/yum）
if command -v apt-get >/dev/null 2>&1; then
    echo ">>> 安装系统依赖 python3-venv..."
    apt-get update -q
    apt-get install -y -q python3 python3-venv git curl
fi

# 1) 拉取/更新代码
if [ -d "${INSTALL_DIR}/.git" ]; then
    echo ">>> git pull..."
    cd "${INSTALL_DIR}" && git pull --ff-only
else
    echo ">>> git clone ${REPO_URL}"
    git clone "${REPO_URL}" "${INSTALL_DIR}"
fi
cd "${INSTALL_DIR}"

# 2) 创建 venv 并装依赖
echo ">>> 创建 venv..."
python3 -m venv .venv
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -r requirements.txt -q

# 3) 准备 .env（不存在才生成模板）
if [ ! -f "${INSTALL_DIR}/.env" ]; then
    cp .env.example .env
    echo "!! 已生成 .env 模板，请编辑："
    echo "   nano ${INSTALL_DIR}/.env"
    echo "   必须填：BOT_TOKEN, BOT_USERNAME, ALLOWED_USER_IDS, PUBLIC_BASE_URL"
    echo "   填完后重新运行本脚本即可继续"
    exit 0
fi

# 4) 安装 systemd 服务
echo ">>> 安装 systemd 服务..."
cat > /etc/systemd/system/subs-bot.service <<UNIT
[Unit]
Description=Telegram Subs Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${INSTALL_DIR}
EnvironmentFile=${INSTALL_DIR}/.env
ExecStart=${INSTALL_DIR}/.venv/bin/python ${INSTALL_DIR}/bot.py
Restart=always
RestartSec=3
User=root

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable subs-bot
systemctl restart subs-bot

sleep 2
echo ">>> 状态："
systemctl is-active subs-bot

echo "=== 完成 ==="
echo "  服务状态:  systemctl status subs-bot"
echo "  实时日志:  journalctl -u subs-bot -f"
echo "  健康检查:  curl http://127.0.0.1:8787/health"
echo ""
echo "  ⚠️ 若需手机客户端使用订阅链接，请确保："
echo "     1) .env 里 PUBLIC_BASE_URL 填 http://<你的公网IP>:8787 或 http://<你的域名>:8787"
echo "     2) 防火墙放行 8787 端口："
echo "        ufw allow 8787/tcp   (或 iptables -A INPUT -p tcp --dport 8787 -j ACCEPT)"
