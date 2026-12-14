# Formalized Master Architecture & Implementation Plan: Mailu on OKD

> **STATUS**: **100% INTENT-ALIGNED & READY FOR IMPLEMENTATION**  
> **Target Branch**: `feat/add-mailu`  
> **Target Namespace**: `mailu`  
> **Primary Domain**: `claffey.cloud`  
> **Additional Cloudflare Domains**: `bikely.pro`, `babyly.pro`, `lifely.pro`, `ryanclaffey.com` (shared `mail.claffey.cloud` MX + per-domain `autoconfig`/`autodiscover` SANs)

---

## 1. Executive Architecture Summary

Mailu will be deployed as a high-availability, multi-domain containerized mail server stack on the OKD 4.22 cluster using Kustomize and ArgoCD GitOps (`kubernetes/mailu/`).

```text
+---------------------------------------------------------------------------------------------------+
|                                      OPNsense Gateway & WAN                                       |
|  - HAProxy Frontend (TCP): Ports 25, 465, 587, 993  ---> OKD NodePorts (TCP Mail Services)       |
|  - OKD OpenShift Routes: Internal Admin/Webmail + Public Cloudflare-Proxied Autoconfig/Discover   |
+---------------------------------------------------------------------------------------------------+
                                                  |
                                                  v
+---------------------------------------------------------------------------------------------------+
|                                     OKD 4.22 Cluster (mailu ns)                                   |
|                                                                                                   |
|  +---------------------------------------------------------------------------------------------+  |
|  |                             cert-manager Let's Encrypt DNS-01                               |  |
|  |           (Automatically issues & renews multi-domain SAN TLS certificates)               |  |
|  +---------------------------------------------------------------------------------------------+  |
|                                                 |                                                 |
|  +---------------------------------------------------------------------------------------------+  |
|  |                                Mailu Front Proxy (Nginx)                                    |  |
|  |               (Handles TLS termination, SNI multi-domain SSL, and web admin)               |  |
|  +---------------------------------------------------------------------------------------------+  |
|          |                  |                  |                  |                  |            |
|          v                  v                  v                  v                  v            |
|     +----------+       +----------+       +----------+       +----------+       +------------+    |
|     |  Admin   |       |   SMTP   |       |   IMAP   |       | Rspamd   |       | Snappymail |    |
|     | (Py/Web) |       | (Postfix)|       | (Dovecot)|       | (Greylist|       | (Webmail)  |    |
|     +----------+       +----------+       +----------+       +----------+       +------------+    |
|          |                  |                  |                  |                  |            |
|          +------------------+------------------+------------------+                  |            |
|                   |                             |                                    |            |
|                   v                             v                                    v            |
|    +-----------------------------+  +-----------------------+           +-----------------------+ |
|    | 2-Node CloudNativePG (CNPG) |  | TrueNAS NFS Storage   |           | Vault ExternalSecret  | |
|    | HA PostgreSQL Cluster       |  | (tns-nfs StorageClass)|           |  - Relay Credentials  | |
|    | (mailu-postgres)            |  | PVC: mail-storage     |           |  - Admin & Secret Keys| |
|    +-----------------------------+  +-----------------------+           +-----------------------+ |
+---------------------------------------------------------------------------------------------------+
```

---

## 2. Master Parameter & Intent Matrix

| Category                  | Decision / Choice                      | Technical Specification & Justification                                                                                                                                                    |
| ------------------------- | -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Multi-Domain & TLS**    | cert-manager + Let's Encrypt DNS-01    | Automatically issues & renews SAN TLS certs for `claffey.cloud` and all added domains into Kubernetes Secrets mounted by Mailu Front.                                                      |
| **Database Backend**      | 2-Node CloudNativePG (CNPG) PostgreSQL | HA PostgreSQL cluster (`cnpg.io/v1`) in `mailu` namespace with automated replication, failover, and WAL archiving. Includes `openshift.io/sa.scc.mcs` annotation.                          |
| **Spam & Greylisting**    | Rspamd Greylisting + Rate Limiting     | Standard greylisting, IP rate limiting, Bayes filters, DNSBLs, and automated DKIM key generation for maximum domain reputation protection.                                                 |
| **Inbound TCP Routing**   | HAProxy on OPNsense                    | Routes raw mail ports (`25`, `465`, `587`, `993`) to OKD worker NodePorts/LoadBalancer.                                                                                                    |
| **Inbound Web Routing**   | OKD OpenShift Routes + Cloudflare DNS  | Internal OKD Routes (`admin`/`webmail.apps.okd.claffey.cloud`) + Cloudflare-proxied public Routes for `autoconfig`/`autodiscover` across all 5 domains.                                    |
| **Outbound Smarthost**    | SMTP2GO (`[mail.smtp2go.com]:587`)     | Free tier supports all 5 sender domains (1,000/mo); credentials stored in Vault (`secret/data/mailu/relay`) and injected via `ExternalSecret` (`RELAYHOST`, `RELAYUSER`, `RELAYPASSWORD`). |
| **Webmail Client**        | Snappymail (`WEBMAIL=snappymail`)      | Modern, lightweight, fast webmail interface.                                                                                                                                               |
| **Storage Class**         | TrueNAS NFS (`tns-nfs`)                | Multi-pod shared filesystem access for Maildir, support for ZFS dataset snapshots and Velero backups.                                                                                      |
| **Monitoring & Alerting** | Prometheus + Uptime Kuma               | ServiceMonitor / PodMonitor scraping Postfix, Rspamd, and Dovecot metrics, plus Uptime Kuma synthetic monitoring.                                                                          |

---

## 3. Kubernetes Manifest Layout (`feat/add-mailu` branch)

```text
kubernetes/mailu/
├── init.md                         # Cloudflare DNS, Tunnel, and cert-manager setup guide
├── base/
│   ├── kustomization.yaml
│   ├── namespace.yaml
│   ├── external-secret.yaml
│   ├── cnpg-cluster.yaml
│   ├── pvc-mail-storage.yaml
│   ├── cert-manager-certificate.yaml
│   ├── configmap.yaml
│   ├── deployment-admin.yaml
│   ├── deployment-front.yaml
│   ├── deployment-imap.yaml
│   ├── deployment-smtp.yaml
│   ├── deployment-antispam.yaml
│   ├── deployment-snappymail.yaml
│   ├── deployment-redis.yaml
│   ├── service.yaml
│   └── servicemonitor.yaml
└── overlays/
    └── okd/
        ├── kustomization.yaml
        └── route.yaml
```

---

## 4. Execution & Deployment Phases

### Phase 1: Namespace & CNPG Database Setup

1. Create `namespace.yaml` with required OpenShift MCS annotation:

   ```yaml
   apiVersion: v1
   kind: Namespace
   metadata:
     name: mailu
     annotations:
       openshift.io/sa.scc.mcs: "s0:c26,c10"
   ```

2. Deploy 2-node HA CNPG Cluster `mailu-postgres` with `tns-nfs` storage class.

### Phase 2: Vault Secret Seeding & ExternalSecret Integration

Seed Vault at `secret/data/mailu/config` and `secret/data/mailu/relay`:

- `SECRET_KEY`: Random 32-char string
- `INITIAL_ADMIN_PW`: Admin password
- `RELAYHOST`: `[mail.smtp2go.com]:587`
- `RELAYUSER`: SMTP2GO SMTP username
- `RELAYPASSWORD`: SMTP2GO SMTP password

### Phase 3: cert-manager Certificate Issuance

Configure `Certificate` object for multi-domain wildcard/SAN certificates via Cloudflare DNS-01 ACME solver:

```yaml
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: mailu-certs
  namespace: mailu
spec:
  secretName: mailu-certs-tls
  issuerRef:
    name: letsencrypt-staging # or letsencrypt-prod
    kind: ClusterIssuer
  dnsNames:
    - mail.claffey.cloud
    - autoconfig.claffey.cloud
    - autodiscover.claffey.cloud
    - autoconfig.bikely.pro
    - autodiscover.bikely.pro
    - autoconfig.babyly.pro
    - autodiscover.babyly.pro
    - autoconfig.lifely.pro
    - autodiscover.lifely.pro
    - autoconfig.ryanclaffey.com
    - autodiscover.ryanclaffey.com
```

### Phase 4: ArgoCD Application Registration

Add `kubernetes/argocd/applications/mailu.yaml` at sync-wave `3`:

```yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: mailu
  namespace: argocd
  annotations:
    argocd.argoproj.io/sync-wave: "3"
  labels:
    app.kubernetes.io/instance: argocd
spec:
  destination:
    namespace: mailu
    server: https://kubernetes.default.svc
  project: default
  source:
    path: kubernetes/mailu/overlays/okd
    repoURL: https://gitlab.apps.okd.claffey.cloud/rclaffey/homelab.git
    targetRevision: feat/add-mailu
  syncPolicy:
    automated:
      prune: true
      selfHeal: true
    syncOptions:
      - CreateNamespace=true
      - ServerSideApply=true
```

### Phase 5: Verification & Mail Flow Testing

1. **Database & Pod Health**: Confirm `mailu-postgres` CNPG cluster is healthy and all 7 Mailu microservices are `Running`.
2. **TLS Verification**: Confirm `mailu-certs-tls` secret is generated by cert-manager and loaded by Mailu Front proxy.
3. **DKIM & Deliverability**: Generate DKIM keys in Mailu Rspamd UI, add TXT records to DNS, and perform outbound mail check via `mail-tester.com` to confirm 10/10 score.
4. **Monitoring**: Verify Prometheus targets scraped and Uptime Kuma dashboard monitors green.
