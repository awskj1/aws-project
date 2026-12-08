#!/usr/bin/env bash
set -euo pipefail

PANEL_URL="${PANEL_URL:-https://raw.githubusercontent.com/awskj1/aws-project/main/panel.py}"
PANEL_PORT="${PANEL_PORT:-8788}"

apt-get update -qq && apt-get install -y -qq python3 curl jq sshpass

mkdir -p /etc/aws_node_panel /var/log/aws_node_panel /var/lib/aws_node_panel
curl -fsSL "${PANEL_URL}?t=$(date +%s)" -o /root/aws_node_panel.py
chmod +x /root/aws_node_panel.py

cat > /etc/systemd/system/aws-node-panel.service <<EOF
[Unit]
Description=AWS Node Auto Failover Web Panel
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment="PANEL_PORT=${PANEL_PORT}"
ExecStart=/usr/bin/python3 /root/aws_node_panel.py
Restart=always
RestartSec=5
StandardOutput=append:/var/log/aws_node_panel/panel.log
StandardError=append:/var/log/aws_node_panel/panel.log

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now aws-node-panel.service
echo "部署完成，请访问 http://<SERVER_IP>:${PANEL_PORT}"
