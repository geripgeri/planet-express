# Runbook: Talos + Kubernetes Upgrade

Upgrade the Talos cluster (Talos minor/patch + Kubernetes minor). Follow top to
bottom. Current cluster Talos version: v1.14.6. The worked example below uses
v1.12.4 → v1.14.0, Kubernetes 1.35.8 → 1.37.0.

## Automated upgrade

For a normal two-phase upgrade, start the automation from the repository root
on the host at the chosen maintenance window:

```bash
export FORGE_URL="https://forge.example.com"
export FORGE_TOKEN="<host-local token>"
export FORGE_REPO="<owner>/<repo>"
uv run python -m scripts.cluster_upgrade
```

The operator starts this command by hand. No scheduler or timer starts it,
and the tool never merges unattended. The operator decides when to start the
command.
The full decision is in
[ADR-024](../decisions/ADR-024-automated-cluster-upgrades.md).

The tool lists all open PRs, selects those whose diff changes only the expected
version pins, and merges ready ones one at a time. Labels are not required.
Revert PRs created by this tool are excluded, even when their diff changes the
same pins.
It checks the runbook preconditions before the first merge, reruns a failing
CI check once, and stops if the check still fails. It applies the Talos phase
first and the Kubernetes phase second, each from its own merged pin, and
compares the declared pins with the live cluster after each phase. After both
phases and the section 6 verification steps finish, it compares Argo CD
application health with its pre-run baseline once. A change from healthy to
unhealthy stops the run. An application that was already unhealthy and stays
unhealthy does not stop the run.

Failure behavior:

- The tool stops at the first failed gate or verification. It prints the
  reason and exits non-zero.
- A Talos phase failure opens a revert PR for the Talos pin commit. A
  Kubernetes phase failure, including the final health regression, opens a
  revert PR for both pin commits.
- The tool creates and pushes the revert branch, then opens the PR for
  operator review. It never merges the revert PR.
- A stop before any merge opens no revert PR, because no pin commit exists. A
  failure in the runbook version edit after the health check opens no revert PR.

A revert restores declared state in git. **Talos does not downgrade by
itself.** A node that must return to an older Talos needs a reinstall from the
installer image; see section 7. Out-of-scope PRs, including the Talos provider
bump, are reported and left for manual work. The same applies to a pull
request that changes only the Ansible ISO pin.

The numbered steps below are the manual path and the exact commands the tool
runs. Use them for unusual upgrades, provider bumps, and recovery. Keep them
current when the tool's command set changes.

## 0. Control-plane sizing requirement

The control-plane node (`talos-controller-01`) must run with at least
**4 vCPU / 4 GB RAM** (`vcores = 4`, `vram = 4096` in
`infrastructure/units/public/proxmox/talos-vms/terragrunt.hcl`). A 2 vCPU /
2 GB control plane saturates under the Cilium operator reconnect storm, and the
kube-apiserver fails its lease and health checks. Observed on this cluster:
100 % CPU for an hour, all control-plane static pods flapping,
`cilium-operator` CrashLoopBackOff with `Leader election lost`. Verify before an
upgrade with `kubectl get pods -n kube-system` (operator and agents `Running`,
not `CrashLoopBackOff`).

## Prerequisites

- Clean git tree on `main`, pinned versions in
  `infrastructure/units/public/talos/talos-cluster/terragrunt.hcl` (`version`,
  `kubernetes_version`)
- `siderolabs/talos` provider pinned to `0.12.0` in
  `infrastructure/catalogs/public/talos/main.tf`, and
  `.terraform.lock.hcl` agrees. 0.12.0 renders the Talos v1.14 multi-document
  config set, which the templates in
  `infrastructure/catalogs/public/talos/files/` now patch. A provider bump that
  changes the rendered document set needs the templates migrated in the same
  change: a v1alpha1 field next to its replacement document is rejected by
  every node. `tofu init` prints the provider version it resolved; check it
  against the lockfile before anything else. See
  `docs/incidents/talos-provider-012-machine-config-incident-2026-10-10.md`.
- `tofu`, `terragrunt`, `talosctl`, `kubectl` available (tfswitch/tgswitch)
- Maintenance window. Expected downtime: brief per-node service restarts,
  ArgoCD auth breakage (secrets regeneration)
- `talosctl etcd snapshot <path>` (see §4;
  [ADR-015](../decisions/ADR-015-disaster-recovery.md)) before starting

## 1. Back up and verify current state

Machine secrets must survive this upgrade unchanged; they are pinned by
`machine_secrets_version` (see §7). Back everything up first: lose the state
file or the talosconfig and the cluster is unrecoverable without a rebuild.

```bash
# 1. Terraform state (contains all cluster CAs and admin keys). Lives in
#    Garage S3 now; pull a local copy out of the backend:
mkdir -p /tmp/tfstate-backup-$(date +%s)
cd infrastructure/units/public/talos/talos-cluster
terragrunt state pull > /tmp/tfstate-backup-$(date +%s)/talos-cluster.tfstate
cd -

# 2. talosconfig (root access; mirror the dated-copy convention in ~/.talos)
cp -a ~/.talos/talos-cluster-01.yaml ~/.talos/talos-cluster-01-$(date +%Y%m%d).yaml
sha256sum ~/.talos/talos-cluster-01*.yaml | tee /tmp/talosconfig-sha256.txt

# 3. Optional but recommended: Proxmox VM snapshot (fast, zero downtime,
#    rollback point for every node). Works with qcow2/ZFS/LVM-thin storage.
for vmid in <controller-vmid> <worker-vmids...>; do
  qm snapshot $vmid upgrade-pre-$(date +%Y%m%d)
done
# Full VM backup instead of snapshot (slower, movable off-host):
#   vzdump <vmid> --mode snapshot --compress zstd --notes-template "pre-upgrade {{guestname}}"
```

Verify current state:

```bash
kubectl get nodes -o wide
talosctl version
```

Sanity: `talosctl -n <controller-ip> version` must succeed. If it fails with
x509 errors, the machine secrets were already rotated or the talosconfig is
gone. See §7 before touching anything.

## 2. Update version pins

Talos minor and Kubernetes minor must land in **separate applies** (two
commits): this module applies the new machine config *before* the Talos
upgrade, and a node still on the old Talos rejects configs whose Kubernetes
version is outside its support range (e.g. `version of Kubernetes 1.36.2 is too new to be used with Talos 1.12.4`).

1. Phase 1: bump only `version` (e.g. `v1.13.8`), keep `kubernetes_version`
   on the currently running release (e.g. `1.35.0`). Check the support matrix
   first: the old Talos must accept that Kubernetes version.
2. Apply, let nodes upgrade to the new Talos.
3. Phase 2: bump `kubernetes_version` (e.g. `1.36.2`), apply again.

```bash
# edit infrastructure/units/public/talos/talos-cluster/terragrunt.hcl
# phase 1:
#   version            = "v1.13.8"
#   kubernetes_version = "1.35.0"     # unchanged, still accepted by old Talos
# phase 2 (after apply):
#   kubernetes_version = "1.36.2"
```

Commit + push + merge per phase (normal PR flow), then pull `main`.

## 3. Plan

```bash
cd infrastructure/units/public/proxmox/talos-vms
terragrunt plan          # expect: no changes (static IP reservations are stable
                         # since the 2026-08-29 incident fix; no more IP re-probe)

cd infrastructure/units/public/talos/talos-cluster
terragrunt plan          # expect: 2 add + 2 destroy (null_resource.rolling_upgrade
                         # and null_resource.verify_upgrade replaced) +
                         # 4 change (talos_machine_configuration_apply in-place)
```

Expected plan (sanity check, observed on PR 88, Talos v1.14.0 -> v1.14.1,
2026-09):

- `-/+` on `null_resource.rolling_upgrade` and `null_resource.verify_upgrade`
- `~` on `talos_machine_configuration_apply` ×4
- `talos_cluster_kubeconfig` NOT in plan (unchanged while `machine_secrets_version`
  is pinned)
- `talos_machine_secrets` NOT in plan (version pinned to bootstrap). Secrets
  never regenerate; if it appears, `machine_secrets_version` was bumped
- `talos_image_factory_schematic` NOT in plan (IDs are version-independent)

## 4. Snapshot etcd (before apply)

```bash
talosctl -n <controller-ip> etcd snapshot /tmp/etcd-before-upgrade.snapshot
```

## 5. Apply

```bash
# 5a. talos-vms first (settles IP outputs the cluster unit reads)
cd infrastructure/units/public/proxmox/talos-vms
terragrunt apply

# 5b. talos-cluster (applies new machine config, runs talosctl upgrade on all nodes)
cd infrastructure/units/public/talos/talos-cluster
terragrunt apply
```

Known issue: the first apply may abort with

```
Error: Provider produced inconsistent final plan
... invalid new value for .machine_configuration_hash: was ... but now ...
```

Cause: machine secrets rotate in the same apply, so the provider planned a
stale `machine_configuration_hash` and rejects the recomputed one. State has
advanced past the conflict. Re-run `terragrunt apply`; the second run plans
with the new secrets and succeeds. Upstream:
siderolabs/terraform-provider-talos#352, fixed on the provider 0.12.0 line
(alpha releases only, no stable 0.12.x yet). With `machine_secrets_version`
pinned this no longer occurs in normal upgrades.

Notes:

- `talosctl upgrade` blocks until the node reboots and reports the new
  version. `null_resource.rolling_upgrade` at
  `infrastructure/catalogs/public/talos/main.tf:205` loops workers sorted by
  IP one by one, controller last. Only one node is `NotReady,SchedulingDisabled`
  at a time, so workloads reschedule. Failures surface in the apply; the old
  parallel `upgrade_worker` `for_each` rebooted all four nodes at once, so it
  was replaced.

- The final `null_resource.verify_upgrade` re-checks every node's Talos and
  Kubernetes version and fails the apply if any node is stale. That is a
  belt-and-braces guard against partial installs and k8s rollouts. It probes the
  plain-text `talosctl version` output (the JSON form has no `server.tag` key
  and `-o json` is not a valid flag) and prints the raw talosctl output if a
  node never converges, so probe failures fail loudly instead of silently.

- For any node that still fails to upgrade, re-run its upgrade manually
  (workers first, controller last) with the installer image from the plan:

  ```bash
  talosctl -n <ip> upgrade \
    --image factory.talos.dev/metal-installer/<schematic-id>:<version>
  ```

### A node that fails to upgrade: drain blocked by disruption budgets

`talosctl upgrade` cordons, drains, reboots, then uncordons. On a node running
Longhorn the drain never finishes:

```
talos-j1p-g4i: error cordoning node: failed to drain node "talos-j1p-g4i":
  [error when evicting pods/"instance-manager-..." -n "longhorn-system":
   client rate limiter Wait returned an error: rate: Wait(n=1) would exceed
   context deadline, ...]
```

Longhorn creates one PodDisruptionBudget per instance-manager pod with
`minAvailable: 1`. There is exactly one pod behind each budget, so
`ALLOWED DISRUPTIONS` is `0` and evictions are refused. `talosctl upgrade` retries
until its client-side rate limiter exceeds the deadline, returns non-zero, and
leaves the node cordoned and still on the old version. `kubectl drain` run by hand
loops indefinitely with `Cannot evict pod as it would violate the pod's disruption budget`.

Check what is blocking the node:

```bash
kubectl get pdb -A
```

`kubectl drain --disable-pdb` is feature-gated and absent from some builds.
`kubectl drain --help | grep disable-pdb` tells you which you have. Where it is
missing, relax the budgets instead:

```bash
# Longhorn recreates each budget at minAvailable 1 when its instance-manager
# comes back, so nothing needs restoring by hand.
kubectl get pdb -n longhorn-system -o name | xargs -I{} \
  kubectl patch {} -n longhorn-system --type=merge \
    -p '{"spec":{"minAvailable":0}}'

# Any single-replica budget on the node needs the same treatment.
kubectl get pdb -A -o wide          # identify the pods still pinned to this node
kubectl patch pdb <budget-name> -n <namespace> --type=merge \
  -p '{"spec":{"minAvailable":0}}'

kubectl drain <node-name> \
  --ignore-daemonsets --delete-emptydir-data --force --timeout=300s
```

`--ignore-daemonsets` is required. `instance-manager`, `longhorn-manager`,
`engine-image` and the `cilium` agents are DaemonSets that the node reboot kills
anyway; they must not gate the eviction of everything else.

Then upgrade the node and confirm it took:

```bash
talosctl -n <ip> upgrade \
  --image factory.talos.dev/metal-installer/<schematic-id>:<version>
talosctl -n <ip> version
```

`talosctl version` prints a client tag and a server tag. The **server** tag is the
one that must read the new version. Do not rely on the `rolling_upgrade` log line:
after a failed upgrade it reports `Worker <ip> back up after upgrade` because that
wait loop polls reachability, and a node that never rebooted answers just fine.

## 6. Post-upgrade verification

```bash
kubectl get nodes -o wide            # all v1.37.0, Ready
kubectl get pods -A | grep -v Running | grep -v Completed   # nothing stuck
talosctl -n <controller-ip> version  # v1.14.0

# ArgoCD auth (SA token invalidated by new signing key)
kubectl -n argocd rollout restart deployment/argocd-server
kubectl -n argocd rollout status deployment/argocd-server
# repo-server liveness probe on metrics port (8084) may fail under K8s 1.37
kubectl -n argocd rollout restart deployment/argocd-repo-server
kubectl -n argocd rollout status deployment/argocd-repo-server
# check apps sync
kubectl -n argocd get applications

# Cluster DNS (CoreDNS upstream) regression across upgrades
# dnsPolicy: Default pods (CoreDNS) get nameserver 169.254.116.108 = Talos
# hostDNS link-local socket, which has no daemon behind it after an upgrade
# and makes all cluster DNS dead (SERVFAIL/empty answers for every record,
# including gitea.yourdomain.internal). Talos v1.14 enables hostDNS by
# default and its config lives in the ResolverConfig document, so
# hostDNS.enabled: false is a template change (see ADR-023). Fixed in the
# interim by the
# coredns-upstream-keeper CronJob
# (kubernetes/infrastructure/private/coredns-upstream/cronjob.yaml;
# export-ignored, carries the real resolver IPs) that re-applies the pinned
# coreDNS ConfigMap every 5 minutes, so any re-render during an upgrade
# self-heals. Sanitized TEST-NET example in ADR-023. Once Kyverno lands
# (ADR-014), the keeper is replaced by a ClusterPolicy (form in ADR-023).
# No manual CM edit needed after this fix lands.
# Verify the keeper pinned a forward upstream into the Talos-rendered
# ConfigMap and that CoreDNS resolves through it (hostDNS socket stays
# inert). The grep deliberately matches any forward . line, not real IPs:
kubectl -n kube-system get cronjob coredns-upstream-keeper
kubectl -n kube-system get cm coredns -o jsonpath='{.data.Corefile}' | grep -c 'forward . '   # expect 1
kubectl run dnsok --rm -i --restart=Never --image=busybox:1.36 -- nslookup gitea.yourdomain.internal   # expect the internal A record
kubectl -n kube-system get pods -l k8s-app=kube-dns   # coredns pods Running, upstream healthy
```

## 7. If upgrade fails / cluster unhealthy

```bash
# Revert: roll back version pins, plan, apply (machine config reverts; Talos
# does not auto-downgrade - downgrade requires reinstall from installer image)
# Quick health checks:
kubectl get nodes                      # NotReady?
talosctl -n <controller-ip> get machinestatus
talosctl -n <controller-ip> etcd status
# Recovering a broken control plane node: reimage from installer image and
# let it rejoin (etcd re-bootstraps; no talosctl etcd restore - talosctl has
# no restore command, snapshots are archival/inspection only)
# Full recovery: docs/runbooks/cluster-rebuild.md (GAP: not yet written)
```

### Machine secrets rotated / TLS lockout (x509 errors)

Symptom: `talos_machine_configuration_apply` fails on every node with
`x509: certificate signed by unknown authority ... candidate authority certificate "talos"`.
Cause: `talos_machine_secrets` regenerated because its `talos_version` changed.
The pin `machine_secrets_version` (see
`infrastructure/catalogs/public/talos/main.tf`) exists to stop that. Without
it, the provider's client certs carry a new CA while the nodes still present
the original one.

Recovery (state surgery, no cluster impact; nodes stay untouched):

1. Confirm a pre-rotation talosconfig still works against the cluster
   (dated copies in `~/.talos`, e.g. the bootstrap-era one):
   ```bash
   TALOSCONFIG=~/.talos/talos-cluster-01-<date>.yaml talosctl -n <ip> version
   ```
   No working talosconfig left? Extract the original `machine.ca` cert+key
   from any node's STATE partition (mount via `qm` disk attach / vzdump
   archive / rescue ISO) and mint a client cert from the CA key with
   openssl. Then build the talosconfig manually.
2. Dump the original config from the controller (contains all CA keys):
   ```bash
   export TALOSCONFIG=~/.talos/talos-cluster-01-<date>.yaml
   talosctl -n <controller-ip> get machineconfig v1alpha1 \
     -o jsonpath='{.spec}' > /tmp/orig-mc.yaml
   ```
3. Restore the original secrets into the state file. Pull the state from
   the Garage S3 backend, patch it locally at the repo root, push it back:
   ```bash
   (cd infrastructure/units/public/talos/talos-cluster && \
     terragrunt state pull > /tmp/talos-cluster.tfstate)
   uv run python scripts/restore_machine_secrets.py \
     --state /tmp/talos-cluster.tfstate \
     --machine-config /tmp/orig-mc.yaml \
     --talosconfig ~/.talos/talos-cluster-01-<date>.yaml
   ```
   (writes a `.pre-restore.bak` copy next to the pulled file and prints only
   lengths and checksums. The file contains cluster root credentials, keep it
   local)
4. Push the patched state back, then converge (from the unit dir):
   ```bash
   cd infrastructure/units/public/talos/talos-cluster
   terragrunt state push /tmp/talos-cluster.tfstate
   terragrunt plan   # talos_machine_secrets must show no changes
   terragrunt apply
   rm /tmp/talos-cluster.tfstate
   ```
   `terragrunt state push` refuses on serial mismatch. The pulled file has the
   latest serial, so retry only makes sense after re-pulling.

Afterwards: delete the dumped config. It holds the full CA keys
(`rm /tmp/orig-mc.yaml`). Keep the talosconfig dated copies and state backups
until the upgrade is complete.

## 8. Update docs

- `docs/install.md` / README if they mention the old versions (grep
  `1.35.0` / `v1.12.4`; none expected)
