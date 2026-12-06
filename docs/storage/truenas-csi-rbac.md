# TrueNAS CSI RBAC & Credential Isolation

This document describes the declarative TrueNAS RBAC configuration, credential boundaries, key rotation workflow, and disaster recovery procedures for the OKD cluster's two TrueNAS CSI drivers (`tns-csi` and `truenas-csi`).

## Architecture Overview

Both CSI drivers authenticate against `nas.claffey.cloud` (`TrueNAS-28.0.0-MASTER`) over WebSocket (`wss://10.0.20.2/api/current`), with strict per-driver identity isolation:

| Component            | `tns-csi` (`v0.24.1`)                    | `truenas-csi` (`v1.4.0`)                                    | Legacy `api`                                           |
| :------------------- | :--------------------------------------- | :---------------------------------------------------------- | :----------------------------------------------------- |
| TrueNAS User         | `tns-csi-api` (`uid: 3100`)              | `truenas-csi-api` (`uid: 3101`)                             | `api` (`uid: 3002`, **locked**)                        |
| TrueNAS Group        | `tns-csi-api` (`gid: 3100`)              | `truenas-csi-api` (`gid: 3101`)                             | `api` (`gid: 3002`, no aux groups)                     |
| TrueNAS Privilege    | `TNS CSI Driver Admin`                   | `TrueNAS CSI Driver Admin`                                  | None (removed from `builtin_administrators`)           |
| TrueNAS Role         | `FULL_ADMIN` (`web_shell: false`)        | `FULL_ADMIN` (`web_shell: false`)                           | None                                                   |
| TrueNAS API Key Name | `tns-csi-driver`                         | `truenas-csi-driver`                                        | Revoked (`csi-driver-rotated`, `truenas-csi-official`) |
| Auth Method          | `auth.login_ex` (`username` + `api-key`) | API key WebSocket auth                                      | Disabled                                               |
| Live K8s Secret      | `tns-csi/tns-csi-secret`                 | `truenas-csi/truenas-api-credentials`                       | None                                                   |
| Vault Backup (KV v2) | `secret/homelab/tns-csi/common`          | `secret/homelab/truenas-csi/common`                         | None                                                   |
| StorageClasses       | `tns-nvmeof-nvme`, `tns-nfs-nvme`        | `truenas-nfs-bulk`, `truenas-nfs-hdd`, `truenas-iscsi-nvme` | None                                                   |

## Security & Least-Privilege Rationale

### Why `FULL_ADMIN` with `web_shell: false`

On `TrueNAS-28.0.0-MASTER`, `midclt call privilege.roles` exposes only four assignable top-level roles (`FULL_ADMIN`, `SHARING_ADMIN`, `REPLICATION_ADMIN`, `READONLY_ADMIN`). Atomic roles such as `DATASET_DELETE` and `SNAPSHOT_DELETE` are marked `builtin: true` (internal-only) and are omitted from both `SHARING_ADMIN` and `REPLICATION_ADMIN`. Because Kubernetes CSI `DeleteVolume` and `DeleteSnapshot` require dataset and snapshot deletion, `FULL_ADMIN` is the tightest functional role TrueNAS currently permits.

To minimize blast radius within that constraint:

- **No interactive access:** Both CSI users have `shell: /usr/sbin/nologin`, `password_disabled: true`, `smb: false`, `sudo_commands: []`, and `web_shell: false` (removed from `builtin_administrators`).
- **Per-driver isolation:** Separate users, groups, and privileges yield clean TrueNAS audit logs, independent key rotation/revocation, and allow narrowing each driver's role independently if a future TrueNAS release introduces a granular storage-delete role.
- **OpenShift workload hardening:** `tns-csi-driver-controller` runs non-root under OpenShift's default `restricted-v2` SCC (`readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `drop: ["ALL"]`). Only `tns-csi-driver-node` receives the scoped `tns-csi-driver-node` SCC required for host mounts.

### Why K8s Secrets Stay Standalone (No Runtime Vault Dependency)

Vault itself relies on cluster persistent storage. Wiring CSI credentials through an `ExternalSecret` creates a circular bootstrap dependency where a Vault outage or seal event could block CSI recovery.

Instead:

1. Both `tns-csi/tns-csi-secret` and `truenas-csi/truenas-api-credentials` live as standalone Kubernetes Secrets on the cluster.
2. ArgoCD is configured with `ignoreDifferences` on `/data` and `/stringData` for `tns-csi-secret` (and `truenas-api-credentials` is omitted from `kubernetes/truenas-csi/base/kustomization.yaml`), so GitOps never overwrites live credentials with `REPLACE_ME`.
3. Encrypted backup copies are stored in Vault at `secret/homelab/tns-csi/common` and `secret/homelab/truenas-csi/common` for disaster recovery.

## Declarative Management

All TrueNAS RBAC objects are declared in [truenas/rbac/spec.yaml](../../truenas/rbac/spec.yaml) and reconciled with [truenas/rbac/reconcile.py](../../truenas/rbac/reconcile.py):

```bash
# Check for RBAC or API key drift (read-only)
python3 truenas/rbac/reconcile.py --diff

# Reconcile groups, privileges, and users
python3 truenas/rbac/reconcile.py --apply

# Mint any missing declared API keys into K8s Secrets + Vault
python3 truenas/rbac/reconcile.py --ensure-keys
```

The reconciler never prints secret material to stdout/stderr and never writes secrets to disk.

## Key Rotation Runbook

Rotate either driver's TrueNAS API key independently without affecting the other driver:

```bash
# 1. Rotate key on TrueNAS and update K8s Secret + Vault in memory
python3 truenas/rbac/reconcile.py --rotate-key tns-csi-driver

# 2. Restart the driver pods to pick up the rotated key
oc rollout restart deploy/tns-csi-driver-controller ds/tns-csi-driver-node -n tns-csi
oc rollout status deploy/tns-csi-driver-controller -n tns-csi --timeout=60s
oc rollout status ds/tns-csi-driver-node -n tns-csi --timeout=90s

# 3. Verify clean auth in controller logs
oc logs -n tns-csi deploy/tns-csi-driver-controller -c tns-csi-plugin --tail=20
```

For `truenas-csi`, substitute `truenas-csi-driver` and recycle `truenas-csi-controller` + `truenas-csi-node` pods in namespace `truenas-csi` (note: `truenas-csi` manifests currently include a static `restartedAt` annotation, so deleting pods directly is more reliable than `oc rollout restart` while ArgoCD `selfHeal` is active).

## Disaster Recovery

### Scenario A — Restore Kubernetes Secret from Vault

If a namespace or Secret is recreated while Vault is healthy:

```bash
# Example for tns-csi (pipe in memory, never write secrets to git)
# Read secret/homelab/tns-csi/common from Vault and apply to tns-csi/tns-csi-secret
```

### Scenario B — Rebuild When Vault Is Unavailable

Because the TrueNAS RBAC spec and reconciler do not depend on Vault for TrueNAS operations:

1. Run `python3 truenas/rbac/reconcile.py --apply` to ensure TrueNAS users/groups/privileges exist.
2. Mint a fresh key on TrueNAS (`midclt call api_key.create '{"name":"tns-csi-driver","username":"tns-csi-api"}'`), apply it directly to the Kubernetes Secret with `oc create secret generic ... --dry-run=client -o yaml | oc apply -f -`, and restart the CSI pods.
3. Once Vault is back online, back up the secret to `secret/homelab/tns-csi/common` (or run `--rotate-key` to sync both).
