#!/usr/bin/env bash
# ==============================================================================
# Script: setup-vault-gitlab-minio.sh
# Purpose: Create dedicated GitLab buckets and least-privilege IAM users on
#          external TrueNAS MinIO (https://minio.claffey.cloud:9000) and seed
#          HashiCorp Vault with the S3 credentials consumed by GitLab ExternalSecrets.
# Vault Paths (KV v2):
#   secret/homelab/gitlab/minio-rails     (access-key-id, secret-access-key)
#   secret/homelab/gitlab/minio-registry  (access-key-id, secret-access-key)
#   secret/homelab/gitlab/minio-toolbox   (access-key-id, secret-access-key)
# Usage:
#   ./scripts/setup-vault-gitlab-minio.sh
# ==============================================================================

set -euo pipefail

export VAULT_ADDR="${VAULT_ADDR:-https://vault.apps.okd.claffey.cloud}"
MINIO_ENDPOINT="${MINIO_ENDPOINT:-https://minio.claffey.cloud:9000}"
MC_IMAGE="${MC_IMAGE:-docker.io/bitnamilegacy/minio-client:2025.7.21-debian-12-r3}"

RAILS_BUCKETS=(
  gitlab-artifacts
  gitlab-uploads
  gitlab-packages
  gitlab-pages
  git-lfs
  gitlab-mr-diffs
  gitlab-terraform-state
  gitlab-ci-secure-files
  gitlab-dependency-proxy
)
REGISTRY_BUCKET="gitlab-registry"
TOOLBOX_BUCKETS=(
  gitlab-backups
  gitlab-tmp
)

TMPDIR_WORK="$(mktemp -d)"
chmod 700 "${TMPDIR_WORK}"
POLICY_DIR="$(mktemp -d)"
chmod 755 "${POLICY_DIR}"
trap 'rm -rf "${TMPDIR_WORK}" "${POLICY_DIR}"' EXIT

generate_secret() {
  local length="${1:-40}"
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 48 | tr -dc 'A-Za-z0-9' | head -c "${length}"
  else
    tr -dc 'A-Za-z0-9' </dev/urandom | head -c "${length}"
  fi
}

run_mc() {
  local env_file="$1"
  shift
  if command -v mc >/dev/null 2>&1; then
    (
      set -a
      # shellcheck disable=SC1090
      source "${env_file}"
      set +a
      mc "$@"
    )
  elif command -v podman >/dev/null 2>&1; then
    podman run --rm --entrypoint mc --env-file "${env_file}" -v "${POLICY_DIR}:/work:ro,Z" "${MC_IMAGE}" "$@"
  else
    echo "Error: neither 'mc' nor 'podman' is installed." >&2
    exit 1
  fi
}

make_mc_env() {
  local alias_name="$1"
  local user="$2"
  local pass="$3"
  local out_file="$4"
  (
    umask 077
    MINIO_ALIAS="${alias_name}" MINIO_U="${user}" MINIO_P="${pass}" MINIO_EP="${MINIO_ENDPOINT}" \
      python3 -c '
import os, urllib.parse
ep = os.environ["MINIO_EP"]
scheme, rest = ep.split("://", 1)
u = urllib.parse.quote(os.environ["MINIO_U"], safe="")
p = urllib.parse.quote(os.environ["MINIO_P"], safe="")
alias = os.environ["MINIO_ALIAS"]
print(f"MC_HOST_{alias}={scheme}://{u}:{p}@{rest}")
' > "${out_file}"
  )
}

write_policy_file() {
  local out_file="$1"
  local rw_list="$2"
  local ro_list="${3:-}"
  RW_BUCKETS="${rw_list}" RO_BUCKETS="${ro_list}" python3 - <<'PY' > "${out_file}"
import json, os

rw = [b for b in os.environ["RW_BUCKETS"].split() if b]
ro = [b for b in os.environ.get("RO_BUCKETS", "").split() if b]

stmts = [
    {
        "Effect": "Allow",
        "Action": ["s3:GetBucketLocation", "s3:ListBucket", "s3:ListBucketMultipartUploads"],
        "Resource": [f"arn:aws:s3:::{b}" for b in rw + ro],
    },
    {
        "Effect": "Allow",
        "Action": [
            "s3:AbortMultipartUpload",
            "s3:DeleteObject",
            "s3:GetObject",
            "s3:ListMultipartUploadParts",
            "s3:PutObject",
        ],
        "Resource": [f"arn:aws:s3:::{b}/*" for b in rw],
    },
]
if ro:
    stmts.append({
        "Effect": "Allow",
        "Action": ["s3:GetObject"],
        "Resource": [f"arn:aws:s3:::{b}/*" for b in ro],
    })

print(json.dumps({"Version": "2012-10-17", "Statement": stmts}, indent=2))
PY
  chmod 644 "${out_file}"
}

seed_vault() {
  local vault_path="$1"
  local ak="$2"
  local sk="$3"
  local payload_file="${TMPDIR_WORK}/payload.json"
  (
    umask 077
    AK="${ak}" SK="${sk}" python3 -c '
import json, os
print(json.dumps({"access-key-id": os.environ["AK"], "secret-access-key": os.environ["SK"]}))
' > "${payload_file}"
  )
  oc exec -i -n vault vault-0 -c vault -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${VAULT_TOKEN}" \
    vault kv put "${vault_path}" - < "${payload_file}"
}

echo "=================================================================="
echo "    GitLab External TrueNAS MinIO & Vault Provisioning Helper     "
echo "=================================================================="
echo "MinIO Endpoint : ${MINIO_ENDPOINT}"
echo "Rails Buckets  : ${RAILS_BUCKETS[*]}"
echo "Registry Bucket: ${REGISTRY_BUCKET}"
echo "Toolbox Buckets: ${TOOLBOX_BUCKETS[*]}"
echo "------------------------------------------------------------------"

MINIO_ROOT_USER="${MINIO_ROOT_USER:-}"
if [[ -z "${MINIO_ROOT_USER}" ]]; then
  read -rp "Enter MinIO Admin Username [admin]: " INPUT_USER
  MINIO_ROOT_USER="${INPUT_USER:-admin}"
fi
MINIO_ROOT_PASSWORD="${MINIO_ROOT_PASSWORD:-}"
if [[ -z "${MINIO_ROOT_PASSWORD}" ]]; then
  read -rsp "Enter MinIO Admin Password: " MINIO_ROOT_PASSWORD
  echo ""
fi

ADMIN_ENV="${TMPDIR_WORK}/admin.env"
make_mc_env "nas" "${MINIO_ROOT_USER}" "${MINIO_ROOT_PASSWORD}" "${ADMIN_ENV}"

echo "1. Checking existing buckets & creating missing GitLab buckets..."
for b in "${RAILS_BUCKETS[@]}" "${REGISTRY_BUCKET}" "${TOOLBOX_BUCKETS[@]}"; do
  run_mc "${ADMIN_ENV}" mb --ignore-existing "nas/${b}"
done

RAILS_SK="$(generate_secret 40)"
REGISTRY_SK="$(generate_secret 40)"
TOOLBOX_SK="$(generate_secret 40)"

write_policy_file "${POLICY_DIR}/gitlab-rails-rw.json" "${RAILS_BUCKETS[*]}" ""
write_policy_file "${POLICY_DIR}/gitlab-registry-rw.json" "${REGISTRY_BUCKET}" ""
write_policy_file "${POLICY_DIR}/gitlab-toolbox-rw.json" "${TOOLBOX_BUCKETS[*]}" "${RAILS_BUCKETS[*]}"

policy_arg() {
  local name="$1"
  if command -v mc >/dev/null 2>&1; then
    echo "${POLICY_DIR}/${name}"
  else
    echo "/work/${name}"
  fi
}

echo "2. Creating least-privilege IAM policies and users..."
for entry in \
  "gitlab-rails:gitlab-rails-rw:gitlab-rails-rw.json:${RAILS_SK}:gitlab-artifacts" \
  "gitlab-registry:gitlab-registry-rw:gitlab-registry-rw.json:${REGISTRY_SK}:${REGISTRY_BUCKET}" \
  "gitlab-toolbox:gitlab-toolbox-rw:gitlab-toolbox-rw.json:${TOOLBOX_SK}:gitlab-backups"; do
  IFS=':' read -r u pol pfile sk test_bucket <<< "${entry}"
  run_mc "${ADMIN_ENV}" admin policy create nas "${pol}" "$(policy_arg "${pfile}")"
  run_mc "${ADMIN_ENV}" admin user add nas "${u}" "${sk}"
  set +e
  run_mc "${ADMIN_ENV}" admin policy attach nas "${pol}" --user "${u}"
  set -e
  USER_ENV="${TMPDIR_WORK}/${u}.env"
  make_mc_env "check" "${u}" "${sk}" "${USER_ENV}"
  run_mc "${USER_ENV}" ls "check/${test_bucket}" >/dev/null
  echo "  ✅ Verified ${u} -> ${test_bucket}"
done

echo "3. Seeding HashiCorp Vault (secret/homelab/gitlab/*)..."
VAULT_TOKEN="${VAULT_TOKEN:-}"
if [[ -z "${VAULT_TOKEN}" ]]; then
  VAULT_TOKEN="$(oc get secret -n vault vault-unseal-keys -o jsonpath='{.data.ROOT_TOKEN}' 2>/dev/null | base64 -d 2>/dev/null || true)"
fi
if [[ -z "${VAULT_TOKEN}" ]]; then
  VAULT_TOKEN="$(oc get secret -n vault vault-unseal-keys -o jsonpath='{.data.vault-root-token}' 2>/dev/null | base64 -d 2>/dev/null || true)"
fi
if [[ -z "${VAULT_TOKEN}" ]]; then
  read -rsp "Enter Vault Root Token: " VAULT_TOKEN
  echo ""
fi

seed_vault "secret/homelab/gitlab/minio-rails"    "gitlab-rails"    "${RAILS_SK}"
seed_vault "secret/homelab/gitlab/minio-registry" "gitlab-registry" "${REGISTRY_SK}"
seed_vault "secret/homelab/gitlab/minio-toolbox"  "gitlab-toolbox"  "${TOOLBOX_SK}"

echo ""
echo "✅ Done! All 12 GitLab buckets, 3 least-privilege IAM users, and Vault secrets are ready."
