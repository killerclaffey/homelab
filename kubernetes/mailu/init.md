# Mailu Cloudflare Initialization & Multi-Domain Configuration Guide (`init.md`)

This guide documents the Cloudflare DNS, cert-manager DNS-01, OPNsense HAProxy, and post-deployment Mailu domain onboarding setup for all **5 active Cloudflare domains**:

- `claffey.cloud` (primary domain & shared MX host `mail.claffey.cloud`)
- `bikely.pro`
- `babyly.pro`
- `lifely.pro`
- `ryanclaffey.com`

---

## 🔐 1. Dedicated Least-Privilege Cloudflare API Token (Namespace-Scoped Issuer)

The `Certificate` resource in `kubernetes/mailu/base/cert-manager-certificate.yaml` uses a **dedicated, namespace-scoped `Issuer`** (`mailu-letsencrypt-prod` in `kubernetes/mailu/base/cert-manager-issuer.yaml`) rather than the cluster-wide `ClusterIssuer`. This isolates Mailu's 5-domain DNS-01 token strictly inside the `mailu` namespace so no other namespace can use it.

### Required Cloudflare API Token Permissions (Least Privilege)

1. Log into [Cloudflare Dashboard](https://dash.cloudflare.com/) -> **My Profile** -> **API Tokens** -> **Create Token** -> **Create Custom Token**.
2. Name: `okd-mailu-cert-manager-dns01`
3. **Permissions** (only these two):
   - `Zone` | `DNS` | `Edit`
   - `Zone` | `Zone` | `Read`
4. **Zone Resources** (explicitly enumerate only the 5 Mailu zones — do **not** select "All zones"):
   - `Include` | `Specific zone` | `claffey.cloud`
   - `Include` | `Specific zone` | `bikely.pro`
   - `Include` | `Specific zone` | `babyly.pro`
   - `Include` | `Specific zone` | `lifely.pro`
   - `Include` | `Specific zone` | `ryanclaffey.com`
5. _(Recommended)_ **Client IP Address Filtering**: `Is in` -> `50.4.0.123/32` (your OPNsense WAN IP).
6. Store the token directly in Vault at `secret/mailu/cloudflare` (`api-token`) via `./scripts/setup-vault-mailu.sh` (or `vault kv put secret/mailu/cloudflare api-token=<TOKEN>`). `ExternalSecret/mailu-cloudflare-dns` syncs it exclusively to `mailu/mailu-cloudflare-api-token`.

---

## 🌐 2. Cloudflare DNS Records Matrix (All 5 Domains)

> ⚠️ **CRITICAL MAIL RULE**: Cloudflare HTTP Proxy (**Orange Cloud 🟠**) **MUST BE DISABLED (Grey Cloud ⚪ / DNS Only)** for `A mail.claffey.cloud`, all `MX` records, and all `TXT` records (SPF, DMARC, DKIM). Cloudflare HTTP proxy only proxies HTTP/HTTPS and breaks raw SMTP (`25`/`465`/`587`) and IMAP (`993`).
>
> `autoconfig` and `autodiscover` are HTTPS endpoints served via OpenShift Routes (`kubernetes/mailu/overlays/okd/route.yaml`) and **should be Proxied (🟠)** through Cloudflare to OPNsense WAN (`50.4.0.123`), matching how `bikely.pro` is exposed.

### 2.1 Primary Domain: `claffey.cloud`

| Record Type | Name / Host                      | Target / Value                                            | Proxy Status | Purpose                                                            |
| ----------- | -------------------------------- | --------------------------------------------------------- | ------------ | ------------------------------------------------------------------ |
| **A**       | `mail`                           | `50.4.0.123`                                              | ⚪ DNS Only  | Shared Mailu TCP endpoint (OPNsense WAN -> HAProxy -> NodePorts)   |
| **MX**      | `@`                              | `mail.claffey.cloud` (Priority: `10`)                     | ⚪ DNS Only  | Directs incoming mail to Mailu                                     |
| **CNAME**   | `autoconfig`                     | `mail.claffey.cloud`                                      | 🟠 Proxied   | Thunderbird / client autoconfig HTTPS endpoint                     |
| **CNAME**   | `autodiscover`                   | `mail.claffey.cloud`                                      | 🟠 Proxied   | Outlook / Apple Mail autodiscover HTTPS endpoint                   |
| **TXT**     | `@`                              | `"v=spf1 mx ~all"`                                        | ⚪ DNS Only  | Root SPF (SMTP2GO handles SPF alignment via VERP CNAMEs)           |
| **TXT**     | `_dmarc`                         | `"v=DMARC1; p=none; rua=mailto:postmaster@claffey.cloud"` | ⚪ DNS Only  | DMARC policy reporting                                             |
| **TXT**     | `dkim._domainkey`                | `"v=DKIM1; k=rsa; p=<GENERATED_KEY>"`                     | ⚪ DNS Only  | DKIM public key (generated in Mailu Admin post-deploy)             |
| **TXT**     | `bikely.pro._report._dmarc`      | `"v=DMARC1"`                                              | ⚪ DNS Only  | RFC 7489 external DMARC report authorization for `bikely.pro`      |
| **TXT**     | `babyly.pro._report._dmarc`      | `"v=DMARC1"`                                              | ⚪ DNS Only  | RFC 7489 external DMARC report authorization for `babyly.pro`      |
| **TXT**     | `lifely.pro._report._dmarc`      | `"v=DMARC1"`                                              | ⚪ DNS Only  | RFC 7489 external DMARC report authorization for `lifely.pro`      |
| **TXT**     | `ryanclaffey.com._report._dmarc` | `"v=DMARC1"`                                              | ⚪ DNS Only  | RFC 7489 external DMARC report authorization for `ryanclaffey.com` |

> **Admin & Webmail Access**: Mailu Admin (`https://admin.apps.okd.claffey.cloud`) and Snappymail Webmail (`https://webmail.apps.okd.claffey.cloud`) are exposed via internal OpenShift Routes managed automatically by `external-dns` (matching Homepage and Uptime Kuma).

### 2.2 Secondary Domains: `bikely.pro`, `babyly.pro`, `lifely.pro`, `ryanclaffey.com`

Apply the following records to **each** of the 4 secondary zones:

| Record Type | Name / Host       | Target / Value                                            | Proxy Status | Purpose                                                    |
| ----------- | ----------------- | --------------------------------------------------------- | ------------ | ---------------------------------------------------------- |
| **MX**      | `@`               | `mail.claffey.cloud` (Priority: `10`)                     | ⚪ DNS Only  | Routes incoming mail to shared Mailu host                  |
| **CNAME**   | `autoconfig`      | `mail.claffey.cloud`                                      | 🟠 Proxied   | Client autoconfig HTTPS endpoint                           |
| **CNAME**   | `autodiscover`    | `mail.claffey.cloud`                                      | 🟠 Proxied   | Client autodiscover HTTPS endpoint                         |
| **TXT**     | `@`               | `"v=spf1 mx ~all"`                                        | ⚪ DNS Only  | Root SPF (SMTP2GO handles SPF alignment via VERP CNAMEs)   |
| **TXT**     | `_dmarc`          | `"v=DMARC1; p=none; rua=mailto:postmaster@claffey.cloud"` | ⚪ DNS Only  | DMARC reporting to `postmaster@claffey.cloud`              |
| **TXT**     | `dkim._domainkey` | `"v=DKIM1; k=rsa; p=<PER_DOMAIN_KEY>"`                    | ⚪ DNS Only  | Per-domain DKIM key (generated in Mailu Admin post-deploy) |

### 2.3 Legacy DNS Cleanup Checklist

- **`bikely.pro`**:
  - Replace the dangling `MX @ -> mx1.bikely.pro` (priority `1`, no `mx1` A record) with `MX @ -> mail.claffey.cloud` (priority `10`).
  - Remove the stale `TXT _acme-challenge.firewall.claffey.cloud.bikely.pro` record if no longer needed.
- **`babyly.pro`, `lifely.pro`, `ryanclaffey.com`**:
  - Replace the legacy GoDaddy `TXT _dmarc` records (`rua=mailto:dmarc_rua@onsecureserver.net`) with the Mailu DMARC record above.

---

## 🔀 3. OPNsense HAProxy & OKD Routing

### 3.1 Inbound Mail TCP Ports (OPNsense HAProxy -> OKD NodePorts)

Forward raw TCP mail traffic on WAN IP `50.4.0.123` to OKD worker NodePorts (`kubernetes/mailu/base/service.yaml`):

| Protocol   | External WAN Port | OKD NodePort (`mailu-front`) |
| ---------- | ----------------- | ---------------------------- |
| SMTP       | `25`              | `30025`                      |
| SMTPS      | `465`             | `30465`                      |
| Submission | `587`             | `30587`                      |
| IMAP       | `143`             | `30143`                      |
| IMAPS      | `993`             | `30993`                      |

### 3.2 HTTP/HTTPS Routing (OKD OpenShift Routes)

- **Internal UIs**: `admin.apps.okd.claffey.cloud` and `webmail.apps.okd.claffey.cloud` are exposed via OpenShift Routes (`termination: edge`).
- **Public Autoconfig / Autodiscover**: All 10 `autoconfig.<domain>` and `autodiscover.<domain>` Routes in `kubernetes/mailu/overlays/okd/route.yaml` carry `external-dns.alpha.kubernetes.io/exclude: "true"` so `external-dns` does not overwrite their public Cloudflare records with internal cluster CNAMEs.

---

## 🔑 4. Post-Deployment: Adding Domains & Publishing DKIM Keys

After ArgoCD syncs Mailu and the `mailu-admin` pod is `Running`:

### 4.1 Register Secondary Domains in Mailu

Add the 4 secondary domains via the Mailu Admin UI (`https://admin.apps.okd.claffey.cloud/admin`) or via CLI:

```bash
oc exec -n mailu deploy/mailu-admin -- flask mailu domain bikely.pro
oc exec -n mailu deploy/mailu-admin -- flask mailu domain babyly.pro
oc exec -n mailu deploy/mailu-admin -- flask mailu domain lifely.pro
oc exec -n mailu deploy/mailu-admin -- flask mailu domain ryanclaffey.com
```

### 4.2 Generate & Publish DKIM Keys for All 5 Domains

1. Open Mailu Admin UI at `https://admin.apps.okd.claffey.cloud/admin`.
2. Navigate to **Mail Domains** -> open each domain (`claffey.cloud`, `bikely.pro`, `babyly.pro`, `lifely.pro`, `ryanclaffey.com`) -> click **Details** -> **Regenerate keys** (if not yet generated).
3. Copy each domain's `dkim._domainkey` TXT value (`v=DKIM1; k=rsa; p=...`).
4. Publish the `TXT dkim._domainkey` record (Grey Cloud / DNS Only) in each domain's Cloudflare DNS zone.
5. **SMTP2GO Outbound Relay Verification (All 5 Domains)**:
   - In SMTP2GO (**Sending -> Verified Senders -> Sender domains**), add all 5 domains (`claffey.cloud`, `bikely.pro`, `babyly.pro`, `lifely.pro`, `ryanclaffey.com`).
   - Add the 3 DNS-only (Grey Cloud ⚪) CNAME records SMTP2GO generates for each domain (return-path VERP, DKIM, and link tracking) in Cloudflare — SMTP2GO handles outbound SPF/DKIM alignment via those CNAMEs without needing a root `include:` in SPF.
   - Create an SMTP User in SMTP2GO (**Sending -> SMTP Users**) and seed Vault (`secret/mailu/relay`) via `./scripts/setup-vault-mailu.sh` with `RELAYHOST=[mail.smtp2go.com]:587`, `RELAYUSER`, and `RELAYPASSWORD`.
