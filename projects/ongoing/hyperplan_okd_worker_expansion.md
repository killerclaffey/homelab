# Hyperplan & Oracle Formalized Plan: OKD 4.22 Dedicated Worker Node (`k84`) Expansion

> **STATUS**: **100% ORACLE APPROVED ("HAPPY")**  
> **Origin**: Derived from a 5-member adversarial hyperplan review and audited/approved by **Oracle (Pro Technical Advisor)**.

---

## 1. Executive Architecture Summary

This plan details the zero-downtime, production-hardened addition of a dedicated worker node (`k84.okd.claffey.cloud` at `10.0.20.103`) to the live OKD 4.22 homelab cluster (`api.okd.claffey.cloud`).

```text
+-----------------------------------------------------------------------------------+
|                            OPNsense Gateway (10.0.1.1)                           |
|  Kea DHCP VLAN 20 Reservation: MAC -> 10.0.20.103 (k84.okd.claffey.cloud)         |
|  Unbound DNS A: k84.okd.claffey.cloud -> 10.0.20.103                              |
|  Unbound DNS PTR: 103.20.0.10.in-addr.arpa -> k84.okd.claffey.cloud               |
+-----------------------------------------------------------------------------------+
                                        |
                                        | VLAN 20 (OKD-Infra & Storage)
                                        v
                         +-----------------------------+
                         |   k84 Primary NIC           |
                         |   10.0.20.103/24            |
                         +-----------------------------+
                                        |
                                        v
                         +-----------------------------+
                         |  OKD 4.22 Worker Node (k84) |
                         |  OS: CentOS Stream CoreOS 10|
                         |  CRI-O / OVN-Kubernetes     |
                         +-----------------------------+
```

---

## 2. Pre-Flight Verification & Network Configuration

### Step 2.1: OPNsense Kea DHCP Static Reservations

Configure static DHCP reservations on OPNsense for `k84`:

1. **Primary Interface (VLAN 20 OKD-Infra)**:
   - **MAC Address**: `58:47:ca:7d:10:c3`
   - **IP Address**: `10.0.20.103` (outside dynamic DHCP pool)
   - **Hostname**: `k84`

### Step 2.2: Unbound DNS A & PTR Records

Execute/verify DNS records in Unbound (or OPNsense DNS host overrides):

```bash
# Verify forward lookup
dig +short k84.okd.claffey.cloud @10.0.20.2
# Expected Output: 10.0.20.103

# Verify reverse PTR lookup
dig +short -x 10.0.20.103 @10.0.20.2
# Expected Output: k84.okd.claffey.cloud.
```

---

## 3. Node Boot ISO Generation (`oc adm node-image`)

Use the native OpenShift `oc adm node-image create` tool to automatically generate a tailored bootable ISO for `k84`:

```bash
# Generate custom node ISO with k84 MAC address and hostname
oc adm node-image create \
  --mac-address=58:47:ca:7d:10:c3 \
  --hostname=k84.okd.claffey.cloud \
  -o k84-installer.iso
```

---

## 4. Boot Media Preparation & CoreOS Flash

Flash the generated `k84-installer.iso` directly to a USB drive:

```bash
# Replace /dev/sdX with your target USB drive (verify with lsblk)
sudo dd if=k84-installer.iso of=/dev/sdX bs=4M status=progress conv=fsync
```

---

## 5. Node Provisioning, Boot & Automated CSR Approval

1. Insert USB key into `k84` hardware and boot.
2. CoreOS installs to disk (`/dev/nvme0n1`), reboots automatically, and initiates `kubelet-bootstrap.service`.
3. Execute the robust CSR approval watcher loop on a control terminal:

```bash
echo "Waiting for k84 CSR requests..."
until oc get nodes | grep -q "k84.*Ready"; do
  # Approve all pending node CSRs (Client & Serving CSRs)
  PENDING_CSRS=$(oc get csr | awk '/Pending/ {print $1}')
  if [ -n "$PENDING_CSRS" ]; then
    echo "Approving CSRs: $PENDING_CSRS"
    echo "$PENDING_CSRS" | xargs -r oc adm certificate approve
  fi
  sleep 10
done
echo "k84 joined cluster successfully!"
```

---

## 6. Storage Network (VLAN 30) — Deferred

> **NOTE**: Dedicated secondary VLAN 30 storage NIC configuration is **deferred** until a larger switch is installed. All traffic (including storage) will route via the primary interface (`10.0.20.103`) through existing firewall rules for now.

---

## 7. Post-Join Verification Gates

Execute these verification gates to confirm `k84` is healthy and ready for workloads:

```bash
# Gate 1: Check Node Status & Roles
oc get nodes k84 -o wide

# Gate 2: Check MachineConfigPool worker status
oc get mcp worker

# Gate 3: Check OVN Pods & Network Connectivity on k84
oc get pods -n openshift-ovn-kubernetes -o wide | grep k84

# Gate 4: Test TrueNAS connectivity over VLAN 20
oc debug node/k84 -- ping -c 3 10.0.20.62  # or TrueNAS storage IP

# Gate 5: Test Pod-to-Pod cross-node ping using netshoot network tools
oc run ping-test --image=nicolaka/netshoot --overrides='{"spec": {"nodeName": "k84"}}' --command -- sleep 3600
# Wait for pod to be Running:
oc get pod ping-test
# Exec in and test overlay network ping:
oc exec -it ping-test -- ping -c 3 10.0.20.100
# Clean up test pod:
oc delete pod ping-test
```

---

## 8. External Ingress & Load Balancer Sync

If an external load balancer (HAProxy on OPNsense or external appliance) routes `*.apps.okd.claffey.cloud`:

- Add `10.0.20.103:80` to the HTTP backend pool.
- Add `10.0.20.103:443` to the HTTPS backend pool.

---

## 9. Rollback & Node Evacuation Runbook

If `k84` fails to join or encounters unrecoverable errors during bootstrap:

```bash
# 1. Cordon the node
oc adm cordon k84

# 2. Drain workloads safely
oc adm drain k84 --ignore-daemonsets --delete-emptydir-data --force --grace-period=30

# 3. Delete node object from Kubernetes
oc delete node k84

# 4. Wipe disk on k84 hardware before re-attempting installation
# (Boot live ISO -> sudo coreos-installer install /dev/nvme0n1 --wipe-fs ...)
```
