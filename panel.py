#!/usr/bin/env python3
import http.server
import json
import os
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

CONFIG_PATH = Path("/etc/aws_node_panel/config.json")
LOG_DIR = Path("/var/log/aws_node_panel")
STATE_DIR = Path("/var/lib/aws_node_panel")
HOST = "0.0.0.0"
PORT = int(os.environ.get("PANEL_PORT", "8788"))
AUTO_GUARD_INTERVAL = 60

DEFAULT_CONFIG = {
    "panel_token": "{{PANEL_TOKEN}}",
    "global": {
        "tg_bot_token": "{{TG_BOT_TOKEN}}",
        "tg_chat_id": "{{TG_CHAT_ID}}",
        "v2node_api_host": "{{V2NODE_API_HOST}}",
        "v2node_api_key": "{{V2NODE_API_KEY}}",
        "v2node_init_node_id": "{{V2NODE_INIT_NODE_ID}}",
        "v2node_timeout": 15,
        "v2node_log_level": "warning",
        "probe_server": "{{PROBE_SERVER}}",
        "probe_token": "{{PROBE_TOKEN}}",
        "bbr_dns_script_url": "{{BBR_DNS_SCRIPT_URL}}",
        "hw_access_key_id": "{{HW_AK}}",
        "hw_secret_access_key": "{{HW_SK}}",
        "hw_dns_region": "{{HW_REGION}}",
        "ddns_poll_interval": 10,
        "traffic_limit_gb": 900.0,
        "traffic_count_mode": "tx",
        "check_port": 443,
        "wall_fail_threshold": 3,
        "stop_v2node_on_limit": False,
    },
    "nodes": [
        {
            "server_id": "{{SERVER_ID}}",
            "name": "{{SERVER_NAME}}",
            "role": "primary",
            "ip": "{{CURRENT_IP}}",
            "initial_ip": "{{INITIAL_IP}}",
            "ssh_port": 22,
            "ssh_user": "root",
            "ssh_password": "{{SSH_PASSWORD}}",
            "ddns_domain": "{{DDNS_DOMAIN}}",
            "active_node_ids": "{{ACTIVE_NODE_IDS}}",
            "failover_node_ids": "{{FAILOVER_NODE_IDS}}",
            "traffic_limit_gb": 900.0,
            "check_port": 443,
            "traffic_exceeded": False,
            "wall_notified": False,
        }
    ],
}

CFG_LOCK = threading.Lock()
JOB_LOCK = threading.Lock()
JOB_RUNNING = False
LAST_JOB_SUMMARY = "尚未执行任务"


def ensure_dirs():
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)


def normalize_node(raw: dict) -> dict:
    ip = str(raw.get("ip", "")).strip()
    init_ip = str(raw.get("initial_ip") or ip).strip()
    sid = str(raw.get("server_id") or raw.get("id") or f"srv-{int(time.time())}").strip()
    return {
        "server_id": sid,
        "name": str(raw.get("name") or sid).strip(),
        "role": raw.get("role", "primary"),
        "ip": ip,
        "initial_ip": init_ip,
        "ssh_port": int(raw.get("ssh_port", 22)),
        "ssh_user": str(raw.get("ssh_user", "root")).strip() or "root",
        "ssh_password": str(raw.get("ssh_password", "")),
        "ddns_domain": str(raw.get("ddns_domain", "")).strip(),
        "active_node_ids": str(raw.get("active_node_ids", "{{ACTIVE_NODE_IDS}}")).strip(),
        "failover_node_ids": str(raw.get("failover_node_ids", "{{FAILOVER_NODE_IDS}}")).strip(),
        "traffic_limit_gb": float(raw.get("traffic_limit_gb", 900.0)),
        "check_port": int(raw.get("check_port", 443)),
        "traffic_exceeded": bool(raw.get("traffic_exceeded", False)),
        "wall_notified": bool(raw.get("wall_notified", False)),
    }


def load_config() -> dict:
    with CFG_LOCK:
        ensure_dirs()
        if not CONFIG_PATH.exists():
            save_config_unlocked(DEFAULT_CONFIG)
            return json.loads(json.dumps(DEFAULT_CONFIG))
        with CONFIG_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        merged = json.loads(json.dumps(DEFAULT_CONFIG))
        merged["panel_token"] = data.get("panel_token", merged["panel_token"])
        merged["global"].update(data.get("global", {}))
        if isinstance(data.get("nodes"), list):
            merged["nodes"] = [normalize_node(n) for n in data["nodes"]]
        return merged


def save_config_unlocked(cfg: dict):
    ensure_dirs()
    if isinstance(cfg.get("nodes"), list):
        cfg["nodes"] = [normalize_node(n) for n in cfg["nodes"]]
    tmp = CONFIG_PATH.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_PATH)


def save_config(cfg: dict):
    with CFG_LOCK:
        save_config_unlocked(cfg)


def append_log(server_id: str, line: str):
    log_file = LOG_DIR / f"{server_id}.log"
    ts = time.strftime("%F %T")
    with log_file.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] {line}\n")


def read_log(server_id: str, lines: int = 150) -> str:
    log_file = LOG_DIR / f"{server_id}.log"
    if not log_file.exists():
        return "暂无日志"
    content = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:])


def send_tg_alert(g: dict, title: str, node: dict, detail: str):
    token = str(g.get("tg_bot_token", "")).strip()
    chat_id = str(g.get("tg_chat_id", "")).strip()
    if not token or not chat_id or token == "{{TG_BOT_TOKEN}}" or chat_id == "{{TG_CHAT_ID}}":
        append_log(node["server_id"], f"[TG跳过] 未配置 TG 参数: {title}")
        return

    text = (
        f"{title}\n"
        f"• 名称: {node.get('name')}\n"
        f"• server_id: {node.get('server_id')}\n"
        f"• 角色: {node.get('role')}\n"
        f"• initial_ip: {node.get('initial_ip') or '-'}\n"
        f"• 当前 IP: {node.get('ip') or '-'}\n"
        f"• 域名: {node.get('ddns_domain') or '-'}\n"
        f"• 详情: {detail}"
    )
    try:
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            append_log(node["server_id"], f"[TG已发送] HTTP {resp.status}")
    except Exception as e:
        append_log(node["server_id"], f"[TG失败] {e}")


def is_local_machine(ip: str) -> bool:
    if ip in ("127.0.0.1", "localhost", "0.0.0.0", ""):
        return True
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=3)
        return ip in out.split()
    except Exception:
        return False


def run_remote_or_local(node: dict, script_body: str, timeout_sec: int = 300) -> tuple[int, str]:
    ip = node.get("ip", "").strip()
    port = int(node.get("ssh_port", 22))
    user = node.get("ssh_user", "root")
    pwd = node.get("ssh_password", "")

    if is_local_machine(ip):
        proc = subprocess.run(["bash", "-s"], input=script_body, text=True, capture_output=True, timeout=timeout_sec)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")

    ssh_base = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=8",
        "-p", str(port),
    ]
    if pwd and pwd != "{{SSH_PASSWORD}}":
        cmd = ["sshpass", "-p", pwd, *ssh_base, f"{user}@{ip}", "bash -s"]
    else:
        cmd = [*ssh_base, "-o", "BatchMode=yes", f"{user}@{ip}", "bash -s"]

    proc = subprocess.run(cmd, input=script_body, text=True, capture_output=True, timeout=timeout_sec)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def build_step_script(step: str, g: dict, node: dict, override_node_ids: str = "", override_ip: str = "") -> str:
    ddns_domain = node.get("ddns_domain", "").strip()
    target_ip = override_ip.strip() or node.get("ip", "").strip()
    node_ids = override_node_ids.strip() or node.get("active_node_ids", "").strip()
    limit_gb = float(node.get("traffic_limit_gb", g.get("traffic_limit_gb", 900.0)))
    count_mode = g.get("traffic_count_mode", "tx")
    check_port = int(node.get("check_port", g.get("check_port", 443)))
    wall_fail_th = int(g.get("wall_fail_threshold", 3))
    stop_v2node = "true" if g.get("stop_v2node_on_limit") else "false"
    poll_sec = int(g.get("ddns_poll_interval", 10))

    if step == "dns_wall":
        return f"""
set -e
export DDNS_DOMAIN="{ddns_domain}"
export TARGET_IP="{target_ip}"
export HW_ACCESS_KEY_ID="{g.get('hw_access_key_id', '')}"
export HW_SECRET_ACCESS_KEY="{g.get('hw_secret_access_key', '')}"
export HW_DNS_REGION="{g.get('hw_dns_region', '')}"
export CHECK_PORT="{check_port}"
export WALL_FAIL_THRESHOLD="{wall_fail_th}"
export POLL_SEC="{poll_sec}"

apt-get update -qq && apt-get install -y -qq python3 python3-pip curl >/dev/null 2>&1 || true
rm -f /etc/cron.d/huawei-ddns
systemctl restart cron 2>/dev/null || systemctl restart crond 2>/dev/null || true

cat > /root/huawei_ddns_loop.sh <<'DDNS_EOF'
#!/bin/bash
export ZONE_NAME="$(echo "$DDNS_DOMAIN" | awk -F. '{{print $(NF-2)"."$(NF-1)"."$NF}}')."
FAIL_CNT=0
while true; do
  if ! python3 -c "import huaweicloudsdkdns" >/dev/null 2>&1; then
    pip3 install huaweicloudsdkcore huaweicloudsdkdns --break-system-packages >/dev/null 2>&1 || true
  fi
  CUR_IP="$TARGET_IP"
  if [ -z "$CUR_IP" ]; then
    CUR_IP="$(curl -s -4 --max-time 5 https://api.ipify.org || curl -s -4 --max-time 5 ifconfig.me || true)"
  fi
  if [ -n "$CUR_IP" ] && [ -n "$DDNS_DOMAIN" ]; then
    export CUR_IP
    python3 <<'PY_EOF'
import os, time
from huaweicloudsdkcore.auth.credentials import BasicCredentials
from huaweicloudsdkdns.v2.region.dns_region import DnsRegion
from huaweicloudsdkdns.v2 import (
    DnsClient, ListPublicZonesRequest, ListRecordSetsByZoneRequest,
    CreateRecordSetRequest, CreateRecordSetRequestBody,
    UpdateRecordSetRequest, UpdateRecordSetReq
)
from huaweicloudsdkcore.exceptions import exceptions

ak = os.environ["HW_ACCESS_KEY_ID"]
sk = os.environ["HW_SECRET_ACCESS_KEY"]
region = os.environ["HW_DNS_REGION"]
domain = os.environ["DDNS_DOMAIN"].rstrip(".") + "."
zone_name = os.environ["ZONE_NAME"]
ip = os.environ["CUR_IP"]

if ak and sk and region and domain != ".":
    creds = BasicCredentials(ak, sk)
    client = DnsClient.new_builder().with_credentials(creds).with_region(DnsRegion.value_of(region)).build()
    try:
        zones = client.list_public_zones(ListPublicZonesRequest(name=zone_name)).zones
        if zones:
            zid = zones[0].id
            rs = client.list_record_sets_by_zone(ListRecordSetsByZoneRequest(zone_id=zid, name=domain)).recordsets
            if rs:
                if (rs[0].records or [None])[0] != ip:
                    client.update_record_set(UpdateRecordSetRequest(
                        zone_id=zid, recordset_id=rs[0].id,
                        body=UpdateRecordSetReq(name=domain, type="A", ttl=60, records=[ip])
                    ))
            else:
                client.create_record_set(CreateRecordSetRequest(
                    zone_id=zid,
                    body=CreateRecordSetRequestBody(name=domain, type="A", ttl=60, records=[ip])
                ))
    except exceptions.ClientRequestException as e:
        print(time.strftime("%F %T"), "DNS错误:", e.status_code, e.error_code)
PY_EOF
    if [ -n "$CHECK_PORT" ]; then
      if timeout 3 bash -c "</dev/tcp/$CUR_IP/$CHECK_PORT" >/dev/null 2>&1; then
        FAIL_CNT=0
      else
        FAIL_CNT=$((FAIL_CNT + 1))
        if [ "$FAIL_CNT" -ge "$WALL_FAIL_THRESHOLD" ]; then
          FAIL_CNT=0
          systemctl restart v2node 2>/dev/null || true
        fi
      fi
    fi
  fi
  sleep "$POLL_SEC"
done
DDNS_EOF

chmod 600 /root/huawei_ddns_loop.sh
cat > /etc/systemd/system/huawei-ddns.service <<'SVC_EOF'
[Unit]
Description=Huawei DDNS & Wall Guard Loop
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment="DDNS_DOMAIN=$DDNS_DOMAIN"
Environment="TARGET_IP=$TARGET_IP"
Environment="HW_ACCESS_KEY_ID=$HW_ACCESS_KEY_ID"
Environment="HW_SECRET_ACCESS_KEY=$HW_SECRET_ACCESS_KEY"
Environment="HW_DNS_REGION=$HW_DNS_REGION"
Environment="CHECK_PORT=$CHECK_PORT"
Environment="WALL_FAIL_THRESHOLD=$WALL_FAIL_THRESHOLD"
Environment="POLL_SEC=$POLL_SEC"
ExecStart=/bin/bash /root/huawei_ddns_loop.sh
Restart=always
RestartSec=5
StandardOutput=append:/var/log/huawei-ddns.log
StandardError=append:/var/log/huawei-ddns.log

[Install]
WantedBy=multi-user.target
SVC_EOF
systemctl daemon-reload
systemctl enable --now huawei-ddns.service
echo "[1/5 OK] DNS 与防墙监测已启动"
"""

    if step == "v2node":
        return f"""
set -e
apt-get update -qq && apt-get install -y -qq wget curl jq >/dev/null 2>&1 || true
if [ ! -f /etc/v2node/config.json ]; then
  wget -N https://raw.githubusercontent.com/wyx2685/v2node/master/script/install.sh
  bash install.sh --api-host '{g.get("v2node_api_host")}' --node-id '{g.get("v2node_init_node_id")}' --api-key '{g.get("v2node_api_key")}'
fi

mkdir -p /etc/v2node
NODES_JSON="[]"
for nid in {node_ids}; do
  NODES_JSON=$(jq -n --argjson arr "$NODES_JSON" \\
    --arg host "{g.get('v2node_api_host')}" \\
    --argjson id "$nid" \\
    --arg key "{g.get('v2node_api_key')}" \\
    --argjson timeout {int(g.get('v2node_timeout', 15))} \\
    '$arr + [{{"ApiHost":$host,"NodeID":$id,"ApiKey":$key,"Timeout":$timeout}}]')
done

jq -n --arg lvl "{g.get('v2node_log_level', 'warning')}" --argjson nodes "$NODES_JSON" \\
  '{{"Log":{{"Level":$lvl,"Output":"","Access":"none"}},"Nodes":$nodes}}' > /etc/v2node/config.json

systemctl restart v2node 2>/dev/null || true
echo "[2/5 OK] v2node 节点配置已更新: {node_ids}"
"""

    if step == "tune":
        return f"""
set -e
yes '' | bash <(curl -sL "{g.get('bbr_dns_script_url')}") || true
echo "[3/5 OK] 网络调优完成"
"""

    if step == "probe":
        return f"""
set -e
curl -fsSL "{g.get('probe_server')}/install.sh" | sh -s -- --server "{g.get('probe_server')}" --token "{g.get('probe_token')}"
echo "[4/5 OK] 探针对接完成"
"""

    if step == "traffic_check":
        return f"""
set -e
apt-get update -qq && apt-get install -y -qq vnstat jq >/dev/null 2>&1 || true
systemctl enable --now vnstat >/dev/null 2>&1 || true
IFACE=$(ip route get 1.1.1.1 2>/dev/null | awk '{{for(i=1;i<=NF;i++) if($i=="dev") {{print $(i+1); exit}}}}')
JSON=$(vnstat -i "$IFACE" --json m 1 2>/dev/null || echo "")
RX=$(echo "$JSON" | jq -r '.interfaces[0].traffic.month[-1].rx // 0' 2>/dev/null || echo 0)
TX=$(echo "$JSON" | jq -r '.interfaces[0].traffic.month[-1].tx // 0' 2>/dev/null || echo 0)
if [ "{count_mode}" = "total" ]; then
  USED=$((RX + TX))
else
  USED=$TX
fi
USED_GB=$(awk "BEGIN {{printf \\"%.2f\\", $USED / 1073741824}}")
LIMIT_GB="{limit_gb}"
OVER=$(awk "BEGIN {{print ($USED_GB >= $LIMIT_GB) ? 1 : 0}}")
echo "USED_GB=${{USED_GB}} LIMIT_GB=${{LIMIT_GB}} OVER=${{OVER}}"
if [ "$OVER" -eq 1 ] && [ "{stop_v2node}" = "true" ]; then
  systemctl stop v2node 2>/dev/null || true
fi
"""
    raise ValueError(f"Unknown step: {step}")


STEPS_ORDER = ["dns_wall", "v2node", "tune", "probe", "traffic_check"]


def execute_steps_for_node(server_id: str, steps: list[str], override_node_ids: str = "", override_ip: str = ""):
    global JOB_RUNNING, LAST_JOB_SUMMARY
    with JOB_LOCK:
        JOB_RUNNING = True
    try:
        cfg = load_config()
        g = cfg["global"]
        node = next((n for n in cfg["nodes"] if n["server_id"] == server_id), None)
        if not node:
            append_log(server_id, f"未找到服务器: {server_id}")
            return
        for st in steps:
            append_log(server_id, f"--- 开始: {st} (server_id={server_id}, initial_ip={node.get('initial_ip')}) ---")
            script = build_step_script(st, g, node, override_node_ids=override_node_ids, override_ip=override_ip)
            code, out = run_remote_or_local(node, script)
            for line in out.splitlines():
                append_log(server_id, line)
            append_log(server_id, f"--- 结束: {st} (exit={code}) ---")
            if code != 0 and st in ("dns_wall", "v2node"):
                break
        with JOB_LOCK:
            LAST_JOB_SUMMARY = f"{node.get('name')} [{server_id}] ({', '.join(steps)}) 完成"
    except Exception as e:
        append_log(server_id, f"异常: {e}")
    finally:
        with JOB_LOCK:
            JOB_RUNNING = False


def trigger_failover_now(primary_server_id: str, reason: str = "流量达到上限"):
    cfg = load_config()
    g = cfg["global"]
    nodes = cfg["nodes"]
    primary = next((n for n in nodes if n["server_id"] == primary_server_id), None)
    if not primary:
        return False, "主服务器不存在"

    backups = [n for n in nodes if n.get("role") == "backup"]
    target_backup = backups[0] if backups else None
    failover_ids = primary.get("failover_node_ids", primary.get("active_node_ids", ""))
    backup_ip = target_backup["ip"] if target_backup else primary.get("ip", "")

    primary["traffic_exceeded"] = True
    save_config(cfg)

    send_tg_alert(
        g,
        "⚠️ 流量到期 / 自动切机通知",
        primary,
        f"原因: {reason}；切往 IP: {backup_ip}；NodeIDs: {failover_ids}",
    )

    def _run():
        if target_backup:
            execute_steps_for_node(
                target_backup["server_id"],
                ["dns_wall", "v2node"],
                override_node_ids=failover_ids,
                override_ip=backup_ip,
            )
        script = build_step_script("dns_wall", g, primary, override_ip=backup_ip)
        code, out = run_remote_or_local(primary, script)
        for line in out.splitlines():
            append_log(primary_server_id, line)
        if g.get("stop_v2node_on_limit"):
            run_remote_or_local(primary, "systemctl stop v2node 2>/dev/null || true")

    threading.Thread(target=_run, daemon=True).start()
    return True, f"已触发切机 -> {backup_ip}"


def background_guard_loop():
    while True:
        time.sleep(AUTO_GUARD_INTERVAL)
        try:
            cfg = load_config()
            g = cfg["global"]
            for node in cfg.get("nodes", []):
                sid = node["server_id"]
                ip = node.get("ip", "").strip()
                if not ip or ip == "{{CURRENT_IP}}":
                    continue
                if not node.get("initial_ip"):
                    node["initial_ip"] = ip
                    save_config(cfg)

                _, out = run_remote_or_local(node, build_step_script("traffic_check", g, node), timeout_sec=60)
                used_gb = ""
                limit_gb = str(node.get("traffic_limit_gb", g.get("traffic_limit_gb", 900.0)))
                over = False
                for line in out.splitlines():
                    if line.startswith("USED_GB="):
                        used_gb = line.split("=", 1)[1].strip()
                    if "OVER=1" in line:
                        over = True

                if over and not node.get("traffic_exceeded"):
                    if node.get("role") == "primary":
                        trigger_failover_now(sid, reason=f"已用 {used_gb}GB >= 阈值 {limit_gb}GB")
                    else:
                        node["traffic_exceeded"] = True
                        save_config(cfg)
                        send_tg_alert(g, "⚠️ 备用服务器流量到期通知", node, f"已用 {used_gb}GB >= 阈值 {limit_gb}GB")

                chk_port = int(node.get("check_port", g.get("check_port", 443)))
                rc, _ = run_remote_or_local(node, f"timeout 3 bash -c '</dev/tcp/{ip}/{chk_port}' >/dev/null 2>&1", timeout_sec=15)
                fail_file = STATE_DIR / f"{sid}_wall_fail"
                cnt = int(fail_file.read_text().strip()) if fail_file.exists() else 0
                if rc != 0:
                    cnt += 1
                    fail_file.write_text(str(cnt))
                    if cnt >= int(g.get("wall_fail_threshold", 3)) and not node.get("wall_notified"):
                        node["wall_notified"] = True
                        save_config(cfg)
                        send_tg_alert(g, "🚧 需要换 IP / 疑似被墙通知", node, f"连续 {cnt} 次探测 {ip}:{chk_port} 失败")
                else:
                    fail_file.unlink(missing_ok=True)
                    if node.get("wall_notified"):
                        node["wall_notified"] = False
                        save_config(cfg)
        except Exception as e:
            print(f"[GUARD_LOOP_ERR] {e}")


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>中控调度 Web 面板</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }
  header { background: #1e293b; padding: 14px 24px; border-bottom: 1px solid #334155; display: flex; justify-content: space-between; align-items: center; }
  h1 { font-size: 18px; margin: 0; }
  .wrap { max-width: 1240px; margin: 20px auto; padding: 0 16px; }
  .card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 16px; margin-bottom: 16px; }
  .grid2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 12px; }
  label { display: block; font-size: 12px; color: #94a3b8; margin-bottom: 4px; }
  input, select { width: 100%; box-sizing: border-box; background: #0f172a; color: #f8fafc; border: 1px solid #475569; border-radius: 6px; padding: 8px 10px; font-size: 13px; }
  button { background: #2563eb; color: #fff; border: none; border-radius: 6px; padding: 7px 11px; font-size: 12px; cursor: pointer; margin-right: 5px; margin-top: 5px; }
  button.warn { background: #d97706; }
  button.danger { background: #dc2626; }
  button.secondary { background: #475569; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { border-bottom: 1px solid #334155; padding: 8px; text-align: left; }
  pre { background: #020617; color: #86efac; padding: 12px; border-radius: 8px; max-height: 320px; overflow: auto; font-size: 12px; }
</style>
</head>
<body>
<header>
  <h1>第三方中控 Web 面板</h1>
  <div>
    <input id="tokenInput" type="password" placeholder="面板 Token" style="width:180px;display:inline-block;" />
    <button class="secondary" onclick="saveToken()">保存 Token</button>
  </div>
</header>
<div class="wrap">
  <div class="card">
    <h3>全局参数</h3>
    <div class="grid2" id="globalForm"></div>
    <button onclick="saveConfig()">保存配置</button>
    <span id="statusBanner" style="margin-left:12px;color:#38bdf8;font-size:13px;"></span>
  </div>
  <div class="card">
    <h3>服务器列表（1.DNS防墙 → 2.对接节点 → 3.调优 → 4.探针 → 5.流量监测）</h3>
    <div style="overflow:auto;">
      <table>
        <thead>
          <tr><th>名称 / server_id / 角色</th><th>initial_ip / 当前 IP</th><th>域名</th><th>主用 / 切机 NodeID</th><th>流量上限</th><th>操作</th></tr>
        </thead>
        <tbody id="nodesTable"></tbody>
      </table>
    </div>
    <h4 style="margin-top:16px;">新增 / 更新服务器</h4>
    <div class="grid2">
      <div><label>server_id</label><input id="n_sid" /></div>
      <div><label>名称</label><input id="n_name" /></div>
      <div><label>角色</label><select id="n_role"><option value="primary">primary</option><option value="backup">backup</option></select></div>
      <div><label>当前 IP</label><input id="n_ip" /></div>
      <div><label>initial_ip</label><input id="n_init_ip" /></div>
      <div><label>SSH 端口</label><input id="n_port" type="number" value="22" /></div>
      <div><label>SSH 密码</label><input id="n_pwd" type="password" /></div>
      <div><label>DDNS 域名</label><input id="n_domain" /></div>
      <div><label>主用 NodeID</label><input id="n_active_ids" /></div>
      <div><label>切机 NodeID</label><input id="n_failover_ids" /></div>
      <div><label>流量上限 (GB)</label><input id="n_limit" type="number" step="10" value="900" /></div>
      <div><label>探测端口</label><input id="n_chk_port" type="number" value="443" /></div>
    </div>
    <button onclick="upsertNode()">保存服务器</button>
  </div>
  <div class="card">
    <h3>日志（server_id：<span id="selectedLogNode">-</span>）</h3>
    <button class="secondary" onclick="refreshLog()">刷新</button>
    <pre id="logBox">加载中...</pre>
  </div>
</div>
<script>
let CFG = null, CUR_LOG_NODE = null;
function getToken() { return localStorage.getItem("panel_token") || ""; }
function saveToken() { localStorage.setItem("panel_token", document.getElementById("tokenInput").value.trim()); loadAll(); }
async function api(path, method="GET", body=null) {
  const opts = { method, headers: { "Content-Type": "application/json", "X-Panel-Token": getToken() } };
  if (body) opts.body = JSON.stringify(body);
  return await (await fetch(path, opts)).json();
}
function renderGlobal() {
  const g = CFG.global;
  document.getElementById("globalForm").innerHTML = Object.keys(g).map(k =>
    `<div><label>${k}</label><input id="g_${k}" value="${(g[k] ?? "").toString().replace(/"/g, "&quot;")}" /></div>`
  ).join("");
}
function renderNodes() {
  document.getElementById("nodesTable").innerHTML = CFG.nodes.map(n => `
    <tr>
      <td><b>${n.name}</b><br/><code>${n.server_id}</code> (${n.role})</td>
      <td>初始: <code>${n.initial_ip || "-"}</code><br/>当前: <code>${n.ip}:${n.ssh_port || 22}</code></td>
      <td>${n.ddns_domain || "-"}</td>
      <td>主: ${n.active_node_ids}<br/>切: ${n.failover_node_ids}</td>
      <td>${n.traffic_limit_gb} GB</td>
      <td>
        <button onclick="runSteps('${n.server_id}', ['dns_wall','v2node','tune','probe','traffic_check'])">全量顺序执行</button>
        <button class="secondary" onclick="runSteps('${n.server_id}', ['dns_wall'])">1.DNS防墙</button>
        <button class="secondary" onclick="runSteps('${n.server_id}', ['v2node'])">2.对接节点</button>
        <button class="secondary" onclick="runSteps('${n.server_id}', ['tune'])">3.调优</button>
        <button class="secondary" onclick="runSteps('${n.server_id}', ['probe'])">4.探针</button>
        <button class="secondary" onclick="runSteps('${n.server_id}', ['traffic_check'])">5.查流量</button>
        <button class="warn" onclick="failover('${n.server_id}')">切机</button>
        <button class="secondary" onclick="selectLog('${n.server_id}')">日志</button>
        <button class="danger" onclick="delNode('${n.server_id}')">删</button>
      </td>
    </tr>
  `).join("");
}
async function loadAll() {
  const data = await api("/api/config");
  if (data.error) { document.getElementById("statusBanner").innerText = "Token 校验失败"; return; }
  CFG = data; renderGlobal(); renderNodes();
  if (!CUR_LOG_NODE && CFG.nodes.length > 0) selectLog(CFG.nodes[0].server_id);
  document.getElementById("statusBanner").innerText = data.job_summary || "就绪";
}
async function saveConfig() {
  for (const k of Object.keys(CFG.global)) {
    const el = document.getElementById("g_" + k);
    if (!el) continue;
    if (typeof CFG.global[k] === "number") CFG.global[k] = Number(el.value);
    else if (typeof CFG.global[k] === "boolean") CFG.global[k] = (el.value === "true");
    else CFG.global[k] = el.value;
  }
  const res = await api("/api/config", "POST", CFG);
  alert(res.message || "已保存"); loadAll();
}
function upsertNode() {
  const ipVal = document.getElementById("n_ip").value.trim();
  const initVal = document.getElementById("n_init_ip").value.trim() || ipVal;
  const item = {
    server_id: document.getElementById("n_sid").value.trim() || ("srv-" + Date.now()),
    name: document.getElementById("n_name").value.trim() || "节点",
    role: document.getElementById("n_role").value,
    ip: ipVal,
    initial_ip: initVal,
    ssh_port: parseInt(document.getElementById("n_port").value || "22", 10),
    ssh_user: "root",
    ssh_password: document.getElementById("n_pwd").value,
    ddns_domain: document.getElementById("n_domain").value.trim(),
    active_node_ids: document.getElementById("n_active_ids").value.trim(),
    failover_node_ids: document.getElementById("n_failover_ids").value.trim(),
    traffic_limit_gb: parseFloat(document.getElementById("n_limit").value || "900"),
    check_port: parseInt(document.getElementById("n_chk_port").value || "443", 10),
    traffic_exceeded: false,
    wall_notified: false,
  };
  const idx = CFG.nodes.findIndex(x => x.server_id === item.server_id);
  if (idx >= 0) {
    if (!document.getElementById("n_init_ip").value.trim() && CFG.nodes[idx].initial_ip) item.initial_ip = CFG.nodes[idx].initial_ip;
    CFG.nodes[idx] = item;
  } else CFG.nodes.push(item);
  saveConfig();
}
async function delNode(sid) { CFG.nodes = CFG.nodes.filter(x => x.server_id !== sid); await saveConfig(); }
async function runSteps(sid, steps) { selectLog(sid); const res = await api("/api/run-steps", "POST", { server_id: sid, steps }); alert(res.message); }
async function failover(sid) { selectLog(sid); const res = await api("/api/failover", "POST", { primary_server_id: sid, reason: "手动切机" }); alert(res.message); }
function selectLog(sid) { CUR_LOG_NODE = sid; document.getElementById("selectedLogNode").innerText = sid; refreshLog(); }
async function refreshLog() { if (!CUR_LOG_NODE) return; const res = await api("/api/log?server_id=" + encodeURIComponent(CUR_LOG_NODE)); document.getElementById("logBox").innerText = res.log || ""; }
document.getElementById("tokenInput").value = getToken();
loadAll();
setInterval(refreshLog, 4000);
</script>
</body>
</html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def _authed(self) -> bool:
        cfg = load_config()
        expected = cfg.get("panel_token", "")
        if not expected or expected == "{{PANEL_TOKEN}}":
            return True
        return self.headers.get("X-Panel-Token", "") == expected

    def _json(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            raw = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if not self._authed():
            self._json(401, {"error": "Unauthorized"})
            return
        if parsed.path == "/api/config":
            cfg = load_config()
            with JOB_LOCK:
                cfg["job_running"] = JOB_RUNNING
                cfg["job_summary"] = LAST_JOB_SUMMARY
            self._json(200, cfg)
            return
        if parsed.path == "/api/log":
            qs = urllib.parse.parse_qs(parsed.query)
            sid = qs.get("server_id", [""])[0]
            self._json(200, {"server_id": sid, "log": read_log(sid)})
            return
        self._json(404, {"error": "Not Found"})

    def do_POST(self):
        if not self._authed():
            self._json(401, {"error": "Unauthorized"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            self._json(400, {"error": "Invalid JSON"})
            return
        if self.path == "/api/config":
            save_config(data)
            self._json(200, {"ok": True, "message": "配置已保存"})
            return
        if self.path == "/api/run-steps":
            sid = data.get("server_id", "")
            steps = data.get("steps") or STEPS_ORDER
            threading.Thread(target=execute_steps_for_node, args=(sid, steps), daemon=True).start()
            self._json(200, {"ok": True, "message": f"已启动: {', '.join(steps)}"})
            return
        if self.path == "/api/failover":
            ok, msg = trigger_failover_now(data.get("primary_server_id", ""), reason=data.get("reason", "手动切机"))
            self._json(200 if ok else 400, {"ok": ok, "message": msg})
            return
        self._json(404, {"error": "Not Found"})

    def log_message(self, fmt, *args):
        return


def main():
    ensure_dirs()
    load_config()
    threading.Thread(target=background_guard_loop, daemon=True).start()
    server = http.server.ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"面板已启动: http://{HOST}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
