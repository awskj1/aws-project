#!/usr/bin/env bash
set -euo pipefail

GITHUB_USER="{{GITHUB_USER}}"
REPO_NAME="{{REPO_NAME}}"
BRANCH="{{BRANCH_NAME}}"
PANEL_PORT="{{PANEL_PORT}}"
PANEL_TOKEN="{{PANEL_TOKEN}}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) GITHUB_USER="$2"; shift 2 ;;
    --repo) REPO_NAME="$2"; shift 2 ;;
    --branch) BRANCH="$2"; shift 2 ;;
    --port) PANEL_PORT="$2"; shift 2 ;;
    --token) PANEL_TOKEN="$2"; shift 2 ;;
    *) shift ;;
  esac
done

RAW_BASE="https://raw.githubusercontent.com/${GITHUB_USER}/${REPO_NAME}/${BRANCH}"

apt-get update -qq && apt-get install -y -qq python3 curl jq sshpass

mkdir -p /etc/aws_node_panel /var/log/aws_node_panel /var/lib/aws_node_panel
curl -fsSL "${RAW_BASE}/panel.py?t=$(date +%s)" -o /root/aws_node_panel.py
chmod +x /root/aws_node_panel.py

if [[ -n "$PANEL_TOKEN" && "$PANEL_TOKEN" != "{{PANEL_TOKEN}}" ]]; then
  python3 - <<PY
import json
from pathlib import Path

p = Path("/etc/aws_node_panel/config.json")
data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
data["panel_token"] = "${PANEL_TOKEN}"
p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
PY
fi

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
echo "部署完成，请访问 http://{{CONTROLLER_IP}}:${PANEL_PORT}"
