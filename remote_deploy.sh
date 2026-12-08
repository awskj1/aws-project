#!/usr/bin/env bash
set -euo pipefail

SERVER_ID="${SERVER_ID:-{{SERVER_ID}}}"
INITIAL_IP="${INITIAL_IP:-{{INITIAL_IP}}}"
TARGET_IP="${TARGET_IP:-{{CURRENT_IP}}}"
SSH_PORT="${SSH_PORT:-{{SSH_PORT}}}"
SSH_USER="${SSH_USER:-{{SSH_USER}}}"
SSH_PASS="${SSH_PASS:-{{SSH_PASSWORD}}}"

DDNS_DOMAIN="${DDNS_DOMAIN:-{{DDNS_DOMAIN}}}"
HW_ACCESS_KEY_ID="${HW_ACCESS_KEY_ID:-{{HW_AK}}}"
HW_SECRET_ACCESS_KEY="${HW_SECRET_ACCESS_KEY:-{{HW_SK}}}"
HW_DNS_REGION="${HW_DNS_REGION:-{{HW_REGION}}}"
CHECK_PORT="${CHECK_PORT:-{{CHECK_PORT}}}"
WALL_FAIL_THRESHOLD="${WALL_FAIL_THRESHOLD:-{{WALL_FAIL_THRESHOLD}}}"

V2NODE_API_HOST="${V2NODE_API_HOST:-{{V2NODE_API_HOST}}}"
V2NODE_API_KEY="${V2NODE_API_KEY:-{{V2NODE_API_KEY}}}"
V2NODE_INIT_NODE_ID="${V2NODE_INIT_NODE_ID:-{{V2NODE_INIT_NODE_ID}}}"
ACTIVE_NODE_IDS="${ACTIVE_NODE_IDS:-{{ACTIVE_NODE_IDS}}}"

BBR_DNS_SCRIPT_URL="${BBR_DNS_SCRIPT_URL:-{{BBR_DNS_SCRIPT_URL}}}"
PROBE_SERVER="${PROBE_SERVER:-{{PROBE_SERVER}}}"
PROBE_TOKEN="${PROBE_TOKEN:-{{PROBE_TOKEN}}}"

TRAFFIC_LIMIT_GB="${TRAFFIC_LIMIT_GB:-{{TRAFFIC_LIMIT_GB}}}"
TRAFFIC_COUNT_MODE="${TRAFFIC_COUNT_MODE:-{{TRAFFIC_COUNT_MODE}}}"

remote_exec() {
  local cmd_body="$1"
  local ssh_opts=(
    -o StrictHostKeyChecking=no
    -o UserKnownHostsFile=/dev/null
    -o ConnectTimeout=8
    -p "$SSH_PORT"
  )
  if [[ -n "$SSH_PASS" && "$SSH_PASS" != "{{SSH_PASSWORD}}" ]]; then
    sshpass -p "$SSH_PASS" ssh "${ssh_opts[@]}" "${SSH_USER}@${TARGET_IP}" "bash -s" <<EOF
${cmd_body}
EOF
  else
    ssh "${ssh_opts[@]}" -o BatchMode=yes "${SSH_USER}@${TARGET_IP}" "bash -s" <<EOF
${cmd_body}
EOF
  fi
}

echo "[${SERVER_ID}] INITIAL_IP=${INITIAL_IP} TARGET_IP=${TARGET_IP} 开始远程执行..."

# 1. DNS 与防墙监测
remote_exec "
set -e
export DDNS_DOMAIN='${DDNS_DOMAIN}' TARGET_IP='${TARGET_IP}'
export HW_ACCESS_KEY_ID='${HW_ACCESS_KEY_ID}' HW_SECRET_ACCESS_KEY='${HW_SECRET_ACCESS_KEY}'
export HW_DNS_REGION='${HW_DNS_REGION}' CHECK_PORT='${CHECK_PORT}' WALL_FAIL_THRESHOLD='${WALL_FAIL_THRESHOLD}'
echo '[1/5] DNS 与防墙监测: \$DDNS_DOMAIN -> \$TARGET_IP'
"

# 2. 对接节点（v2node + 多 NodeID 聚合）
remote_exec "
set -e
mkdir -p /etc/v2node
NODES_JSON='[]'
for nid in ${ACTIVE_NODE_IDS}; do
  NODES_JSON=\$(jq -n --argjson arr \"\$NODES_JSON\" \
    --arg host '${V2NODE_API_HOST}' --argjson id \"\$nid\" --arg key '${V2NODE_API_KEY}' \
    '\$arr + [{\"ApiHost\":\$host,\"NodeID\":\$id,\"ApiKey\":\$key,\"Timeout\":15}]')
done
jq -n --argjson nodes \"\$NODES_JSON\" \
  '{\"Log\":{\"Level\":\"warning\",\"Output\":\"\",\"Access\":\"none\"},\"Nodes\":\$nodes}' > /etc/v2node/config.json
systemctl restart v2node 2>/dev/null || true
echo '[2/5] v2node 多节点配置已写入: ${ACTIVE_NODE_IDS}'
"

# 3. 网络与 BBR/DNS 调优
remote_exec "
set -e
yes '' | bash <(curl -sL '${BBR_DNS_SCRIPT_URL}') || true
echo '[3/5] BBR + DNS 调优完成'
"

# 4. 对接探针
remote_exec "
set -e
curl -fsSL '${PROBE_SERVER}/install.sh' | sh -s -- --server '${PROBE_SERVER}' --token '${PROBE_TOKEN}'
echo '[4/5] 探针已对接'
"

# 5. 流量监测
remote_exec "
set -e
IFACE=\$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if(\$i==\"dev\") {print \$(i+1); exit}}')
JSON=\$(vnstat -i \"\$IFACE\" --json m 1 2>/dev/null || echo '')
TX=\$(echo \"\$JSON\" | jq -r '.interfaces[0].traffic.month[-1].tx // 0' 2>/dev/null || echo 0)
USED_GB=\$(awk \"BEGIN {printf \\\"%.2f\\\", \$TX / 1073741824}\")
echo \"[5/5] 已用流量: \${USED_GB}GB / 阈值: ${TRAFFIC_LIMIT_GB}GB\"
"
