#!/usr/bin/env python3
import http.server
import json
import os
import re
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
    "panel_token": "",
    "global": {
        "tg_bot_token": "",
        "tg_chat_id": "",
        "v2node_api_host": "",
        "v2node_api_key": "",
        "v2node_init_node_id": "",
        "v2node_timeout": 15,
        "v2node_log_level": "warning",
        "probe_server": "",
        "probe_token": "",
        "bbr_dns_script_url": "",
        "cf_api_token": "",
        "cf_zone_id": "",
        "cf_proxied": False,
        "hw_access_key_id": "",
        "hw_secret_access_key": "",
        "hw_dns_region": "",
        "ddns_poll_interval": 10,
        "traffic_limit_gb": 900.0,
        "traffic_count_mode": "tx",
        "check_port": 443,
        "wall_fail_threshold": 3,
        "stop_v2node_on_limit": False,
    },
    "nodes": [],
}

CFG_LOCK = threading.Lock()
JOB_LOCK = threading.Lock()
JOB_RUNNING = False
LAST_JOB_SUMMARY = "就绪"


def ensure_dirs():
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)


def sanitize_node_ids(raw_ids: str) -> str:
    nums = re.findall(r"\d+", str(raw_ids or ""))
    return " ".join(nums)


def normalize_node(raw: dict) -> dict:
    ip = str(raw.get("ip") or "").strip()
    init_ip = str(raw.get("initial_ip") or ip).strip()
    sid = str(raw.get("server_id") or raw.get("id") or f"srv-{int(time.time() * 1000)}").strip()
    return {
        "server_id": sid,
        "name": str(raw.get("name") or sid).strip(),
        "role": "backup" if raw.get("role") == "backup" else "primary",
        "ip": ip,
        "initial_ip": init_ip,
        "ssh_port": int(raw.get("ssh_port") or 22),
        "ssh_user": str(raw.get("ssh_user") or "root").strip(),
        "ssh_password": str(raw.get("ssh_password") or ""),
        "ddns_domain": str(raw.get("ddns_domain") or "").strip(),
        "active_node_ids": sanitize_node_ids(raw.get("active_node_ids") or ""),
        "failover_node_ids": sanitize_node_ids(raw.get("failover_node_ids") or ""),
        "traffic_limit_gb": float(raw.get("traffic_limit_gb") if raw.get("traffic_limit_gb") not in (None, "") else 900.0),
        "check_port": int(raw.get("check_port") or 443),
        "traffic_exceeded": bool(raw.get("traffic_exceeded", False)),
        "wall_notified": bool(raw.get("wall_notified", False)),
    }


def load_config() -> dict:
    with CFG_LOCK:
        ensure_dirs()
        if not CONFIG_PATH.exists():
            save_config_unlocked(DEFAULT_CONFIG)
            return json.loads(json.dumps(DEFAULT_CONFIG))
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        merged = json.loads(json.dumps(DEFAULT_CONFIG))
        if isinstance(data, dict):
            merged["panel_token"] = str(data.get("panel_token") or "")
            if isinstance(data.get("global"), dict):
                merged["global"].update(data["global"])
            if isinstance(data.get("nodes"), list):
                merged["nodes"] = [normalize_node(n) for n in data["nodes"] if isinstance(n, dict)]
        return merged


def save_config_unlocked(cfg: dict):
    ensure_dirs()
    out = json.loads(json.dumps(DEFAULT_CONFIG))
    if isinstance(cfg, dict):
        out["panel_token"] = str(cfg.get("panel_token") or "")
        if isinstance(cfg.get("global"), dict):
            out["global"].update(cfg["global"])
        if isinstance(cfg.get("nodes"), list):
            out["nodes"] = [normalize_node(n) for n in cfg["nodes"] if isinstance(n, dict)]
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_PATH)


def save_config(cfg: dict):
    with CFG_LOCK:
        save_config_unlocked(cfg)


def append_log(server_id: str, line: str):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    safe_id = "".join(c for c in (server_id or "panel") if c.isalnum() or c in ("-", "_")) or "panel"
    log_file = LOG_DIR / f"{safe_id}.log"
    ts = time.strftime("%F %T")
    with log_file.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] {line}\n")


def read_log(server_id: str, lines: int = 200) -> str:
    safe_id = "".join(c for c in (server_id or "panel") if c.isalnum() or c in ("-", "_")) or "panel"
    log_file = LOG_DIR / f"{safe_id}.log"
    if not log_file.exists():
        return "暂无日志"
    content = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:])


def send_tg_alert(g: dict, title: str, node: dict, detail: str) -> tuple[bool, str]:
    token = str(g.get("tg_bot_token") or "").strip()
    chat_id = str(g.get("tg_chat_id") or "").strip()
    sid = node.get("server_id") or "panel"
    if not token or not chat_id:
        append_log(sid, f"[TG跳过] 未配置 TG 参数: {title}")
        return False, "未配置 tg_bot_token 或 tg_chat_id"
    text = (
        f"{title}\n"
        f"• 名称: {node.get('name') or sid}\n"
        f"• server_id: {sid}\n"
        f"• 角色: {node.get('role') or '-'}\n"
        f"• initial_ip: {node.get('initial_ip') or '-'}\n"
        f"• 当前 IP: {node.get('ip') or '-'}\n"
        f"• 域名: {node.get('ddns_domain') or '-'}\n"
        f"• 详情: {detail}"
    )
    try:
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            append_log(sid, f"[TG已发送] HTTP {resp.status}")
            return True, f"TG 发送成功 (HTTP {resp.status})"
    except Exception as e:
        append_log(sid, f"[TG失败] {e}")
        return False, f"TG 发送失败: {e}"


def update_cf_dns_a_record(g: dict, domain: str, ip: str, sid: str) -> tuple[bool, str]:
    token = str(g.get("cf_api_token") or "").strip()
    zone_id = str(g.get("cf_zone_id") or "").strip()
    proxied = bool(g.get("cf_proxied", False))
    domain = domain.strip().rstrip(".")
    ip = ip.strip()
    if not token or not zone_id or not domain or not ip:
        return False, "Cloudflare Token/ZoneID/域名/IP 不完整"

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    try:
        list_url = f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records?type=A&name={urllib.parse.quote(domain)}"
        req = urllib.request.Request(list_url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=12) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        records = info.get("result") or []
        payload = json.dumps({"type": "A", "name": domain, "content": ip, "ttl": 60, "proxied": proxied}).encode("utf-8")
        if records:
            rec_id = records[0]["id"]
            put_url = f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records/{rec_id}"
            req2 = urllib.request.Request(put_url, data=payload, headers=headers, method="PUT")
        else:
            post_url = f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records"
            req2 = urllib.request.Request(post_url, data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req2, timeout=12) as resp2:
            res_json = json.loads(resp2.read().decode("utf-8"))
        if res_json.get("success"):
            append_log(sid, f"[DNS-CF] {domain} A记录 -> {ip} 成功")
            return True, f"Cloudflare 解析已更新: {domain} -> {ip}"
        append_log(sid, f"[DNS-CF失败] {res_json}")
        return False, f"Cloudflare 返回失败: {res_json}"
    except Exception as e:
        append_log(sid, f"[DNS-CF异常] {e}")
        return False, f"Cloudflare 异常: {e}"


def is_local_machine(ip: str) -> bool:
    if ip in ("127.0.0.1", "localhost", "0.0.0.0", ""):
        return True
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=3)
        return ip in out.split()
    except Exception:
        return False


def run_remote_or_local(node: dict, script_body: str, timeout_sec: int = 180) -> tuple[int, str]:
    ip = str(node.get("ip") or "").strip()
    port = int(node.get("ssh_port") or 22)
    user = str(node.get("ssh_user") or "root").strip()
    pwd = str(node.get("ssh_password") or "")

    if is_local_machine(ip):
        try:
            proc = subprocess.run(["bash", "-s"], input=script_body, text=True, capture_output=True, timeout=timeout_sec)
            return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
        except Exception as e:
            return 1, str(e)

    ssh_base = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=8",
        "-p", str(port),
    ]
    if pwd:
        cmd = ["sshpass", "-p", pwd, *ssh_base, f"{user}@{ip}", "bash -s"]
    else:
        cmd = [*ssh_base, "-o", "BatchMode=yes", f"{user}@{ip}", "bash -s"]

    try:
        proc = subprocess.run(cmd, input=script_body, text=True, capture_output=True, timeout=timeout_sec)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except Exception as e:
        return 1, f"SSH执行异常: {e}"


def apply_dns_update(g: dict, domain: str, target_ip: str, node: dict):
    sid = node.get("server_id") or "panel"
    if not domain or not target_ip:
        append_log(sid, "[DNS跳过] 域名或目标 IP 为空")
        return
    if str(g.get("cf_api_token") or "").strip() and str(g.get("cf_zone_id") or "").strip():
        update_cf_dns_a_record(g, domain, target_ip, sid)
        return
    if str(g.get("hw_access_key_id") or "").strip() and str(g.get("hw_secret_access_key") or "").strip() and str(g.get("hw_dns_region") or "").strip():
        hw_script = f"""
set -e
export HW_ACCESS_KEY_ID="{g.get('hw_access_key_id')}"
export HW_SECRET_ACCESS_KEY="{g.get('hw_secret_access_key')}"
export HW_DNS_REGION="{g.get('hw_dns_region')}"
export DDNS_DOMAIN="{domain}"
export TARGET_IP="{target_ip}"
python3 - <<'PY'
import os
from huaweicloudsdkcore.auth.credentials import BasicCredentials
from huaweicloudsdkdns.v2.region.dns_region import DnsRegion
from huaweicloudsdkdns.v2 import (
    DnsClient, ListPublicZonesRequest, ListRecordSetsByZoneRequest,
    CreateRecordSetRequest, CreateRecordSetRequestBody,
    UpdateRecordSetRequest, UpdateRecordSetReq
)

domain = os.environ["DDNS_DOMAIN"].rstrip(".") + "."
parts = domain.rstrip(".").split(".")
zone_name = ".".join(parts[-2:]) + "." if len(parts) >= 2 else domain
ip = os.environ["TARGET_IP"]
creds = BasicCredentials(os.environ["HW_ACCESS_KEY_ID"], os.environ["HW_SECRET_ACCESS_KEY"])
client = DnsClient.new_builder().with_credentials(creds).with_region(DnsRegion.value_of(os.environ["HW_DNS_REGION"])).build()
zones = client.list_public_zones(ListPublicZonesRequest(name=zone_name)).zones
if zones:
    zid = zones[0].id
    rs = client.list_record_sets_by_zone(ListRecordSetsByZoneRequest(zone_id=zid, name=domain)).recordsets
    if rs:
        client.update_record_set(UpdateRecordSetRequest(
            zone_id=zid, recordset_id=rs[0].id,
            body=UpdateRecordSetReq(name=domain, type="A", ttl=60, records=[ip])
        ))
    else:
        client.create_record_set(CreateRecordSetRequest(
            zone_id=zid,
            body=CreateRecordSetRequestBody(name=domain, type="A", ttl=60, records=[ip])
        ))
    print(f"华为云DNS已更新: {{domain}} -> {{ip}}")
else:
    print(f"未找到华为云公网域名区: {{zone_name}}")
PY
"""
        code, out = run_remote_or_local(node, hw_script, timeout_sec=45)
        for line in out.splitlines():
            if line.strip():
                append_log(sid, f"[DNS-HW] {line}")
        if code != 0:
            append_log(sid, f"[DNS-HW失败] exit={code}")
    else:
        append_log(sid, f"[DNS提示] 未配置 CF 或华为云凭据，目标解析 {domain} -> {target_ip}")


def build_step_script(step: str, g: dict, node: dict, override_node_ids: str = "", override_ip: str = "") -> str:
    ddns_domain = str(node.get("ddns_domain") or "").strip()
    target_ip = (override_ip or node.get("ip") or "").strip()
    node_ids = sanitize_node_ids(override_node_ids or node.get("active_node_ids") or "")
    limit_gb = float(node.get("traffic_limit_gb") if node.get("traffic_limit_gb") is not None else g.get("traffic_limit_gb", 900.0))
    count_mode = str(g.get("traffic_count_mode") or "tx")
    check_port = int(node.get("check_port") or g.get("check_port") or 443)
    wall_fail_th = int(g.get("wall_fail_threshold") or 3)
    stop_v2node = "true" if g.get("stop_v2node_on_limit") else "false"
    poll_sec = int(g.get("ddns_poll_interval") or 10)

    if step == "dns_wall":
        return f"""
set -e
echo "[1/5] DNS/防墙配置 -> 域名: {ddns_domain or '-'} | 目标IP: {target_ip or '-'} | 端口: {check_port} | 间隔: {poll_sec}s | 阈值: {wall_fail_th}"
if [ -n "{target_ip}" ] && [ -n "{check_port}" ]; then
  if timeout 3 bash -c "</dev/tcp/{target_ip}/{check_port}" >/dev/null 2>&1; then
    echo "端口 {check_port} TCP 探测可达"
  else
    echo "端口 {check_port} TCP 探测未通"
  fi
fi
"""

    if step == "v2node":
        return f"""
set -e
echo "[2/5] 更新 v2node 节点配置 -> Host: {g.get('v2node_api_host') or '-'} | NodeIDs: {node_ids or '-'}"
if [ -d /etc/v2node ] && command -v jq >/dev/null 2>&1 && [ -n "{node_ids}" ]; then
  NODES_JSON="[]"
  for nid in {node_ids}; do
    NODES_JSON=$(jq -n --argjson arr "$NODES_JSON" \\
      --arg host "{g.get('v2node_api_host', '')}" \\
      --argjson id "$nid" \\
      --arg key "{g.get('v2node_api_key', '')}" \\
      --argjson timeout {int(g.get('v2node_timeout') or 15)} \\
      '$arr + [{{"ApiHost":$host,"NodeID":$id,"ApiKey":$key,"Timeout":$timeout}}]')
  done
  jq -n --arg lvl "{g.get('v2node_log_level') or 'warning'}" --argjson nodes "$NODES_JSON" \\
    '{{"Log":{{"Level":$lvl,"Output":"","Access":"none"}},"Nodes":$nodes}}' > /etc/v2node/config.json
  systemctl restart v2node 2>/dev/null || true
  echo "已写入 /etc/v2node/config.json 并尝试重启 v2node"
else
  echo "未检测到 /etc/v2node 或未填写有效数字 NodeID，跳过写文件"
fi
"""

    if step == "tune":
        url = str(g.get("bbr_dns_script_url") or "").strip()
        return f"""
set -e
echo "[3/5] 网络调优脚本: {url or '未配置'}"
if [ -n "{url}" ]; then
  yes '' | bash <(curl -fsSL "{url}") || true
fi
"""

    if step == "probe":
        srv = str(g.get("probe_server") or "").strip()
        tok = str(g.get("probe_token") or "").strip()
        return f"""
set -e
echo "[4/5] 探针配置 -> Server: {srv or '未配置'}"
if [ -n "{srv}" ] && [ -n "{tok}" ]; then
  curl -fsSL "{srv}/install.sh" | sh -s -- --server "{srv}" --token "{tok}" || true
fi
"""

    if step == "traffic_check":
        return f"""
set -e
IFACE=$(ip route get 1.1.1.1 2>/dev/null | awk '{{for(i=1;i<=NF;i++) if($i=="dev") {{print $(i+1); exit}}}}')
if command -v vnstat >/dev/null 2>&1 && command -v jq >/dev/null 2>&1 && [ -n "$IFACE" ]; then
  JSON=$(vnstat -i "$IFACE" --json m 1 2>/dev/null || echo "")
  RX=$(echo "$JSON" | jq -r '.interfaces[0].traffic.month[-1].rx // 0' 2>/dev/null || echo 0)
  TX=$(echo "$JSON" | jq -r '.interfaces[0].traffic.month[-1].tx // 0' 2>/dev/null || echo 0)
  if [ "{count_mode}" = "total" ]; then
    USED=$((RX + TX))
  else
    USED=$TX
  fi
  USED_GB=$(awk "BEGIN {{printf \\"%.2f\\", $USED / 1073741824}}")
else
  USED_GB="0.00"
fi
LIMIT_GB="{limit_gb}"
OVER=$(awk "BEGIN {{print ($USED_GB >= $LIMIT_GB) ? 1 : 0}}")
echo "[5/5] USED_GB=${{USED_GB}} LIMIT_GB=${{LIMIT_GB}} OVER=${{OVER}}"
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
            append_log(server_id, f"--- 开始 {st} (server_id={server_id}, initial_ip={node.get('initial_ip')}, ip={node.get('ip')}) ---")
            if st == "dns_wall":
                target_ip = (override_ip or node.get("ip") or "").strip()
                domain = str(node.get("ddns_domain") or "").strip()
                apply_dns_update(g, domain, target_ip, node)
            script = build_step_script(st, g, node, override_node_ids=override_node_ids, override_ip=override_ip)
            code, out = run_remote_or_local(node, script)
            for line in out.splitlines():
                if line.strip():
                    append_log(server_id, line)
            append_log(server_id, f"--- 结束 {st} (exit={code}) ---")
        with JOB_LOCK:
            LAST_JOB_SUMMARY = f"{node.get('name')} [{server_id}] ({', '.join(steps)}) 完成"
    except Exception as e:
        append_log(server_id, f"任务异常: {e}")
    finally:
        with JOB_LOCK:
            JOB_RUNNING = False


def pick_healthy_backup(cfg: dict, g: dict) -> dict | None:
    backups = [n for n in cfg.get("nodes", []) if n.get("role") == "backup" and not n.get("traffic_exceeded")]
    for b in backups:
        bip = str(b.get("ip") or "").strip()
        bport = int(b.get("check_port") or g.get("check_port") or 443)
        if not bip:
            continue
        code, out = run_remote_or_local(
            b,
            f"systemctl is-active v2node >/dev/null 2>&1 || systemctl start v2node 2>/dev/null || true; "
            f"(ss -tlnp 2>/dev/null || netstat -tlnp 2>/dev/null) | grep -q ':{bport}\\b' && echo 'PORT_OK'",
            timeout_sec=20,
        )
        if code == 0 and "PORT_OK" in out:
            return b
    return backups[0] if backups else None


def trigger_failover_now(primary_server_id: str, reason: str = "手动触发切机"):
    cfg = load_config()
    g = cfg["global"]
    primary = next((n for n in cfg["nodes"] if n["server_id"] == primary_server_id), None)
    if not primary:
        return False, "未找到主服务器"

    target_backup = pick_healthy_backup(cfg, g)
    failover_ids = sanitize_node_ids(primary.get("failover_node_ids") or primary.get("active_node_ids") or "")
    backup_ip = str(target_backup.get("ip") or primary.get("ip") or "").strip() if target_backup else str(primary.get("ip") or "").strip()
    domain = str(primary.get("ddns_domain") or (target_backup.get("ddns_domain") if target_backup else "") or "").strip()

    primary["traffic_exceeded"] = True
    save_config(cfg)

    append_log(
        primary_server_id,
        f"[切机触发] 原因={reason} | 目标备机={target_backup['server_id'] if target_backup else '无'} ({backup_ip}) | 域名={domain or '-'} | NodeIDs={failover_ids}",
    )
    send_tg_alert(
        g,
        "⚠️ 主备自动/手动切机通知",
        primary,
        f"原因: {reason}；切往 IP: {backup_ip}；域名: {domain or '-'}；NodeIDs: {failover_ids}",
    )

    def _run():
        if domain and backup_ip:
            apply_dns_update(g, domain, backup_ip, target_backup or primary)
        if target_backup:
            execute_steps_for_node(
                target_backup["server_id"],
                ["dns_wall", "v2node"],
                override_node_ids=failover_ids,
                override_ip=backup_ip,
            )
        if g.get("stop_v2node_on_limit"):
            run_remote_or_local(primary, "systemctl stop v2node 2>/dev/null || true")

    threading.Thread(target=_run, daemon=True).start()
    return True, f"已切往备机 {backup_ip}"


def reset_exceeded(server_id: str) -> tuple[bool, str]:
    cfg = load_config()
    node = next((n for n in cfg.get("nodes", []) if n["server_id"] == server_id), None)
    if not node:
        return False, "未找到服务器"
    node["traffic_exceeded"] = False
    node["wall_notified"] = False
    save_config(cfg)
    append_log(server_id, "已重置 traffic_exceeded / wall_notified 状态")
    return True, "状态已重置"


def background_guard_loop():
    while True:
        time.sleep(AUTO_GUARD_INTERVAL)
        try:
            cfg = load_config()
            g = cfg["global"]
            for node in list(cfg.get("nodes", [])):
                sid = node["server_id"]
                ip = str(node.get("ip") or "").strip()
                if not ip:
                    continue
                if not node.get("initial_ip"):
                    node["initial_ip"] = ip
                    save_config(cfg)

                _, out = run_remote_or_local(node, build_step_script("traffic_check", g, node), timeout_sec=45)
                used_gb = ""
                limit_gb = str(node.get("traffic_limit_gb") if node.get("traffic_limit_gb") is not None else g.get("traffic_limit_gb", 900.0))
                over = any("OVER=1" in line for line in out.splitlines())
                for line in out.splitlines():
                    if line.startswith("[5/5] USED_GB="):
                        parts = line.split()
                        if parts:
                            used_gb = parts[1].split("=", 1)[-1]

                if over and not node.get("traffic_exceeded"):
                    if node.get("role") == "primary":
                        trigger_failover_now(sid, reason=f"已用 {used_gb}GB >= 阈值 {limit_gb}GB")
                    else:
                        node["traffic_exceeded"] = True
                        save_config(cfg)
                        send_tg_alert(g, "⚠️ 备用机流量超限", node, f"已用 {used_gb}GB >= 阈值 {limit_gb}GB")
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
  header { background: #1e293b; padding: 14px 24px; border-bottom: 1px solid #334155; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; }
  h1 { font-size: 18px; margin: 0; }
  .wrap { max-width: 1320px; margin: 20px auto; padding: 0 16px; }
  .card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 16px; margin-bottom: 16px; }
  .grid2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; }
  label { display: block; font-size: 12px; color: #94a3b8; margin-bottom: 4px; }
  input, select, textarea { width: 100%; box-sizing: border-box; background: #0f172a; color: #f8fafc; border: 1px solid #475569; border-radius: 6px; padding: 8px 10px; font-size: 13px; }
  button { background: #2563eb; color: #fff; border: none; border-radius: 6px; padding: 7px 11px; font-size: 12px; cursor: pointer; margin-right: 5px; margin-top: 6px; }
  button.warn { background: #d97706; }
  button.danger { background: #dc2626; }
  button.secondary { background: #475569; }
  button.ok { background: #059669; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { border-bottom: 1px solid #334155; padding: 8px; text-align: left; }
  pre { background: #020617; color: #86efac; padding: 12px; border-radius: 8px; max-height: 320px; overflow: auto; font-size: 12px; }
  .badge-over { color: #fca5a5; font-weight: bold; }
</style>
</head>
<body>
<header>
  <h1>第三方中控 Web 面板</h1>
  <div>
    <input id="tokenInput" type="password" placeholder="面板 Token（可留空）" style="width:190px;display:inline-block;" />
    <button class="secondary" onclick="saveToken()">保存 Token</button>
  </div>
</header>
<div class="wrap">
  <div class="card">
    <h3>全局参数</h3>
    <div class="grid2" id="globalForm"></div>
    <button onclick="saveConfig()">保存全局配置</button>
    <button class="ok" onclick="testTg()">测试 TG 通知</button>
    <span id="statusBanner" style="margin-left:12px;color:#38bdf8;font-size:13px;"></span>
  </div>

  <div class="card">
    <h3>批量导入备用服务器（统一密码 + 批量 IP）</h3>
    <div class="grid2">
      <div><label>批量备用 IP（逗号、空格或换行分隔）</label><textarea id="b_ips" rows="3" placeholder="2.2.2.2, 3.3.3.3"></textarea></div>
      <div>
        <label>统一 SSH 密码</label><input id="b_pwd" type="password" placeholder="统一 root 密码" />
        <label style="margin-top:8px;">SSH 端口</label><input id="b_port" type="number" value="22" />
      </div>
      <div>
        <label>DDNS 域名</label><input id="b_domain" placeholder="node.example.com" />
        <label style="margin-top:8px;">主用 / 切机 NodeID</label><input id="b_ids" placeholder="104 137" />
      </div>
      <div>
        <label>流量上限 (GB)</label><input id="b_limit" type="number" step="10" value="900" />
        <label style="margin-top:8px;">探测端口</label><input id="b_chk_port" type="number" value="443" />
      </div>
    </div>
    <button onclick="batchImportBackups()">批量添加备用机并保存</button>
  </div>

  <div class="card">
    <h3>服务器列表（1.DNS防墙 → 2.对接节点 → 3.调优 → 4.探针 → 5.流量监测）</h3>
    <div style="overflow:auto;">
      <table>
        <thead>
          <tr><th>名称 / server_id / 角色</th><th>initial_ip / 当前 IP</th><th>域名</th><th>主 / 切 NodeID</th><th>流量 / 状态</th><th>操作</th></tr>
        </thead>
        <tbody id="nodesTable"></tbody>
      </table>
    </div>
    <h4 style="margin-top:16px;">新增 / 更新单台服务器</h4>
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
    <button onclick="upsertNode()">保存单台服务器</button>
  </div>

  <div class="card">
    <h3>实时日志（server_id：<span id="selectedLogNode">-</span>）</h3>
    <button class="secondary" onclick="refreshLog()">刷新日志</button>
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
  const resp = await fetch(path, opts);
  return await resp.json();
}
function renderGlobal() {
  const g = CFG.global || {};
  document.getElementById("globalForm").innerHTML = Object.keys(g).map(k =>
    `<div><label>${k}</label><input id="g_${k}" value="${String(g[k] ?? "").replace(/"/g, "&quot;")}" /></div>`
  ).join("");
}
function renderNodes() {
  const list = CFG.nodes || [];
  document.getElementById("nodesTable").innerHTML = list.map(n => `
    <tr>
      <td><b>${n.name}</b><br/><code>${n.server_id}</code> (${n.role})</td>
      <td>初始: <code>${n.initial_ip || "-"}</code><br/>当前: <code>${n.ip}:${n.ssh_port || 22}</code></td>
      <td>${n.ddns_domain || "-"}</td>
      <td>主: ${n.active_node_ids || "-"}<br/>切: ${n.failover_node_ids || "-"}</td>
      <td>${n.traffic_limit_gb} GB<br/>${n.traffic_exceeded ? '<span class="badge-over">已超限</span>' : '正常'}</td>
      <td>
        <button onclick="runSteps('${n.server_id}', ['dns_wall','v2node','tune','probe','traffic_check'])">全量执行</button>
        <button class="secondary" onclick="runSteps('${n.server_id}', ['dns_wall'])">1.DNS防墙</button>
        <button class="secondary" onclick="runSteps('${n.server_id}', ['v2node'])">2.对接节点</button>
        <button class="secondary" onclick="runSteps('${n.server_id}', ['tune'])">3.调优</button>
        <button class="secondary" onclick="runSteps('${n.server_id}', ['probe'])">4.探针</button>
        <button class="secondary" onclick="runSteps('${n.server_id}', ['traffic_check'])">5.查流量</button>
        <button class="warn" onclick="failover('${n.server_id}')">切机</button>
        <button class="ok" onclick="resetState('${n.server_id}')">重置状态</button>
        <button class="secondary" onclick="fillEdit('${n.server_id}')">编辑</button>
        <button class="secondary" onclick="selectLog('${n.server_id}')">日志</button>
        <button class="danger" onclick="delNode('${n.server_id}')">删</button>
      </td>
    </tr>
  `).join("");
}
function fillEdit(sid) {
  const n = (CFG.nodes || []).find(x => x.server_id === sid);
  if (!n) return;
  document.getElementById("n_sid").value = n.server_id || "";
  document.getElementById("n_name").value = n.name || "";
  document.getElementById("n_role").value = n.role || "primary";
  document.getElementById("n_ip").value = n.ip || "";
  document.getElementById("n_init_ip").value = n.initial_ip || "";
  document.getElementById("n_port").value = n.ssh_port || 22;
  document.getElementById("n_pwd").value = n.ssh_password || "";
  document.getElementById("n_domain").value = n.ddns_domain || "";
  document.getElementById("n_active_ids").value = n.active_node_ids || "";
  document.getElementById("n_failover_ids").value = n.failover_node_ids || "";
  document.getElementById("n_limit").value = n.traffic_limit_gb ?? 900;
  document.getElementById("n_chk_port").value = n.check_port ?? 443;
}
async function loadAll() {
  const data = await api("/api/config");
  if (data.error) { document.getElementById("statusBanner").innerText = "Token 校验失败"; return; }
  CFG = data;
  renderGlobal();
  renderNodes();
  if (!CUR_LOG_NODE && CFG.nodes && CFG.nodes.length > 0) selectLog(CFG.nodes[0].server_id);
  document.getElementById("statusBanner").innerText = data.job_summary || "就绪";
}
async function saveConfig() {
  CFG.panel_token = getToken();
  for (const k of Object.keys(CFG.global || {})) {
    const el = document.getElementById("g_" + k);
    if (!el) continue;
    if (typeof CFG.global[k] === "number") CFG.global[k] = Number(el.value);
    else if (typeof CFG.global[k] === "boolean") CFG.global[k] = (el.value === "true" || el.value === "1");
    else CFG.global[k] = el.value;
  }
  const res = await api("/api/config", "POST", CFG);
  alert(res.message || "已保存");
  await loadAll();
}
async function testTg() {
  const res = await api("/api/test-tg", "POST", { server_id: CUR_LOG_NODE || "panel" });
  alert(res.message || "已发送");
  if (CUR_LOG_NODE) refreshLog();
}
async function resetState(sid) {
  const res = await api("/api/reset-state", "POST", { server_id: sid });
  alert(res.message || "已重置");
  await loadAll();
}
async function batchImportBackups() {
  const rawIps = document.getElementById("b_ips").value || "";
  const ips = rawIps.split(/[\s,]+/).map(s => s.trim()).filter(Boolean);
  if (ips.length === 0) { alert("请先输入至少一个备用 IP"); return; }
  const pwd = document.getElementById("b_pwd").value;
  const port = parseInt(document.getElementById("b_port").value || "22", 10);
  const dom = document.getElementById("b_domain").value.trim();
  const ids = document.getElementById("b_ids").value.trim();
  const lim = parseFloat(document.getElementById("b_limit").value || "900");
  const cport = parseInt(document.getElementById("b_chk_port").value || "443", 10);
  CFG.nodes = CFG.nodes || [];
  ips.forEach((ip, idx) => {
    const sid = "bak-" + ip.replace(/[^0-9a-zA-Z]/g, "-");
    const item = {
      server_id: sid,
      name: `备用机-${idx + 1}`,
      role: "backup",
      ip: ip,
      initial_ip: ip,
      ssh_port: port,
      ssh_user: "root",
      ssh_password: pwd,
      ddns_domain: dom,
      active_node_ids: ids,
      failover_node_ids: ids,
      traffic_limit_gb: lim,
      check_port: cport,
      traffic_exceeded: false,
      wall_notified: false
    };
    const i = CFG.nodes.findIndex(x => x.server_id === sid);
    if (i >= 0) CFG.nodes[i] = item; else CFG.nodes.push(item);
  });
  await saveConfig();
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
  CFG.nodes = CFG.nodes || [];
  const idx = CFG.nodes.findIndex(x => x.server_id === item.server_id);
  if (idx >= 0) CFG.nodes[idx] = item; else CFG.nodes.push(item);
  saveConfig();
}
async function delNode(sid) {
  CFG.nodes = (CFG.nodes || []).filter(x => x.server_id !== sid);
  await saveConfig();
}
async function runSteps(sid, steps) {
  selectLog(sid);
  const res = await api("/api/run", "POST", { server_id: sid, steps });
  alert(res.message || "已下发");
}
async function failover(sid) {
  selectLog(sid);
  const res = await api("/api/failover", "POST", { primary_server_id: sid, reason: "手动触发切机" });
  alert(res.message || "已触发");
}
function selectLog(sid) {
  CUR_LOG_NODE = sid;
  document.getElementById("selectedLogNode").innerText = sid;
  refreshLog();
}
async function refreshLog() {
  if (!CUR_LOG_NODE) return;
  const res = await api("/api/log?server_id=" + encodeURIComponent(CUR_LOG_NODE));
  document.getElementById("logBox").innerText = res.log || "";
}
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
        expected = str(cfg.get("panel_token") or "").strip()
        if not expected:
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
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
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
        if self.path in ("/api/run", "/api/run-steps"):
            sid = str(data.get("server_id") or "").strip()
            steps = data.get("steps") if isinstance(data.get("steps"), list) and data.get("steps") else STEPS_ORDER
            threading.Thread(target=execute_steps_for_node, args=(sid, steps), daemon=True).start()
            self._json(200, {"ok": True, "message": f"已启动: {', '.join(steps)}"})
            return
        if self.path == "/api/failover":
            ok, msg = trigger_failover_now(str(data.get("primary_server_id") or ""), reason=str(data.get("reason") or "手动触发切机"))
            self._json(200 if ok else 400, {"ok": ok, "message": msg})
            return
        if self.path == "/api/reset-state":
            ok, msg = reset_exceeded(str(data.get("server_id") or ""))
            self._json(200 if ok else 400, {"ok": ok, "message": msg})
            return
        if self.path == "/api/test-tg":
            cfg = load_config()
            sid = str(data.get("server_id") or "panel").strip()
            node = next((n for n in cfg.get("nodes", []) if n["server_id"] == sid), {"server_id": sid, "name": sid, "role": "panel"})
            ok, msg = send_tg_alert(cfg.get("global", {}), "🔔 中控面板测试通知", node, "这是一条测试消息")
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
