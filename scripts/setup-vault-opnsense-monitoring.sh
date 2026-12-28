#!/usr/bin/env bash
# ==============================================================================
# Script: setup-vault-opnsense-monitoring.sh
# Purpose: Verify a read-only OPNsense API key against https://firewall.claffey.cloud:4443
#          and seed HashiCorp Vault with:
#            1. secret/homelab/opnsense/exporter    (api-key, api-secret)
#            2. secret/homelab/monitoring/mailu-smtp (alert-from, alert-to, smtp-username, smtp-password)
# Usage:
#   ./scripts/setup-vault-opnsense-monitoring.sh
#   ./scripts/setup-vault-opnsense-monitoring.sh --opnsense-only
#   ./scripts/setup-vault-opnsense-monitoring.sh --smtp-only
# ==============================================================================

set -euo pipefail

OPNSENSE_URL="${OPNSENSE_URL:-https://firewall.claffey.cloud:4443}"

DO_OPNSENSE=true
DO_SMTP=true
case "${1:-}" in
  --opnsense-only) DO_SMTP=false ;;
  --smtp-only) DO_OPNSENSE=false ;;
  "") ;;
  *)
    echo "Usage: $0 [--opnsense-only|--smtp-only]" >&2
    exit 1
    ;;
esac

TMPDIR_WORK="$(mktemp -d)"
chmod 700 "${TMPDIR_WORK}"
trap 'rm -rf "${TMPDIR_WORK}"' EXIT

get_vault_token() {
  local token="${VAULT_TOKEN:-}"
  if [[ -z "${token}" ]]; then
    token="$(oc get secret -n vault vault-unseal-keys -o jsonpath='{.data.ROOT_TOKEN}' 2>/dev/null | base64 -d 2>/dev/null || true)"
  fi
  if [[ -z "${token}" ]]; then
    token="$(oc get secret -n vault vault-unseal-keys -o jsonpath='{.data.vault-root-token}' 2>/dev/null | base64 -d 2>/dev/null || true)"
  fi
  if [[ -z "${token}" ]]; then
    read -rsp "Enter Vault Root Token: " token
    echo "" >&2
  fi
  printf '%s' "${token}"
}

seed_vault_kv() {
  local vault_path="$1"
  local k1="$2"
  local v1="$3"
  local k2="$4"
  local v2="$5"
  local payload_file="${TMPDIR_WORK}/vault-payload.json"
  (
    umask 077
    K1="${k1}" V1="${v1}" K2="${k2}" V2="${v2}" python3 - <<'PY' > "${payload_file}"
import json, os
print(json.dumps({
    os.environ["K1"]: os.environ["V1"],
    os.environ["K2"]: os.environ["V2"],
}))
PY
  )
  oc exec -i -n vault vault-0 -c vault -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${VAULT_TOKEN}" \
    vault kv put "${vault_path}" - < "${payload_file}"
}

echo "=================================================================="
echo "    OPNsense WAN Failover & Mailu SMTP Vault Seeding Helper       "
echo "=================================================================="

VAULT_TOKEN="$(get_vault_token)"

if [[ "${DO_OPNSENSE}" = true ]]; then
  echo ""
  echo "Create a read-only API user in OPNsense (${OPNSENSE_URL})"
  echo "  System -> Access -> Users -> privileges:"
  echo "    - Status: Gateways (or System: Gateways)"
  echo "    - Interfaces: Overview"
  echo "    - Lobby: Dashboard (optional, for system/temp metrics)"
  echo "------------------------------------------------------------------"
  OPN_KEY="${OPNSENSE_API_KEY:-}"
  if [[ -z "${OPN_KEY}" ]]; then
    read -rp "Enter OPNsense API Key: " OPN_KEY
  fi
  OPN_SECRET="${OPNSENSE_API_SECRET:-}"
  if [[ -z "${OPN_SECRET}" ]]; then
    read -rsp "Enter OPNsense API Secret: " OPN_SECRET
    echo ""
  fi

  echo "Testing OPNsense API access (${OPNSENSE_URL})..."
  OPN_URL="${OPNSENSE_URL}" OPN_KEY="${OPN_KEY}" OPN_SECRET="${OPN_SECRET}" python3 - <<'PY'
import base64, json, os, sys, urllib.request, urllib.error

url = os.environ["OPN_URL"].rstrip("/")
auth = base64.b64encode(f"{os.environ['OPN_KEY']}:{os.environ['OPN_SECRET']}".encode()).decode()
headers = {"Authorization": f"Basic {auth}", "User-Agent": "wan-failover-setup"}

for path in ["/api/routes/gateway/status", "/api/interfaces/overview/export"]:
    req = urllib.request.Request(url + path, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())
        if path.endswith("status"):
            items = data.get("items", [])
            print(f"  OK {path} -> {len(items)} gateway(s):")
            for gw in items:
                print(f"     - {gw.get('name')} status={gw.get('status_translated')} rtt={gw.get('delay')} loss={gw.get('loss')}")
        else:
            wans = [i for i in data if i.get("device") in ("igc0", "pppoe0") or str(i.get("identifier", "")).startswith("wan")]
            print(f"  OK {path} -> {len(data)} interface(s) ({len(wans)} WAN):")
            for iface in wans:
                print(f"     - {iface.get('description')} ({iface.get('device')}) status={iface.get('status')} addr4={iface.get('addr4')}")
    except urllib.error.HTTPError as e:
        print(f"  FAIL {path} -> HTTP {e.code} {e.reason}", file=sys.stderr)
        sys.exit(1)
PY

  echo "Seeding Vault path secret/homelab/opnsense/exporter..."
  seed_vault_kv "secret/homelab/opnsense/exporter" "api-key" "${OPN_KEY}" "api-secret" "${OPN_SECRET}"
fi

if [[ "${DO_SMTP}" = true ]]; then
  echo ""
  echo "Mailu alert email addresses & SMTP credentials for Alertmanager"
  echo "------------------------------------------------------------------"
  ALERT_FROM="${ALERT_FROM_EMAIL:-}"
  if [[ -z "${ALERT_FROM}" ]]; then
    read -rp "Enter Alert Sender Email (alert-from): " ALERT_FROM
  fi
  ALERT_TO="${ALERT_TO_EMAIL:-}"
  if [[ -z "${ALERT_TO}" ]]; then
    read -rp "Enter Alert Recipient Email (alert-to): " ALERT_TO
  fi
  SMTP_USER="${MAILU_SMTP_USER:-}"
  if [[ -z "${SMTP_USER}" ]]; then
    read -rp "Enter Mailu SMTP Username [${ALERT_FROM}]: " INPUT_SMTP_USER
    SMTP_USER="${INPUT_SMTP_USER:-${ALERT_FROM}}"
  fi
  SMTP_PASS="${MAILU_SMTP_PASSWORD:-}"
  if [[ -z "${SMTP_PASS}" ]]; then
    read -rsp "Enter Mailu SMTP Password for ${SMTP_USER}: " SMTP_PASS
    echo ""
  fi

  echo "Seeding Vault path secret/homelab/monitoring/mailu-smtp..."
  payload_file="${TMPDIR_WORK}/mailu-payload.json"
  (
    umask 077
    ALERT_FROM="${ALERT_FROM}" ALERT_TO="${ALERT_TO}" SMTP_USER="${SMTP_USER}" SMTP_PASS="${SMTP_PASS}" python3 - <<'PY' > "${payload_file}"
import json, os
print(json.dumps({
    "alert-from": os.environ["ALERT_FROM"],
    "alert-to": os.environ["ALERT_TO"],
    "smtp-username": os.environ["SMTP_USER"],
    "smtp-password": os.environ["SMTP_PASS"],
}))
PY
  )
  oc exec -i -n vault vault-0 -c vault -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${VAULT_TOKEN}" \
    vault kv put "secret/homelab/monitoring/mailu-smtp" - < "${payload_file}"
fi

echo ""
echo "✅ Vault secrets seeded successfully!"
