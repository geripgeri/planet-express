# ADR-024: Automate the Talos and Kubernetes Upgrade Flow

## Status

Accepted (2026-11-29)

## Context

Renovate ([ADR-004](ADR-004-renovate.md)) opens one pull request per version
pin. The operator upgrades the cluster at least twice a month. For each
upgrade the operator reviews the PRs, merges them, then copies the steps from
`docs/runbooks/talos-k8s-upgrade.md` into a shell on the host. Every step is
fixed by the runbook. The work is repetition.

The runbook exists because the two phases cannot be applied together
([ADR-001](ADR-001-kubernetes.md)). A node still on the old Talos rejects a
machine config whose Kubernetes version is outside its support range. The
OpenTofu and Terragrunt applies must also follow the recorded order
([ADR-002](ADR-002-opentofu-terragrunt.md)). Post-upgrade checks cover Argo CD
([ADR-003](ADR-003-argocd.md)) and the coreDNS upstream keeper
([ADR-023](ADR-023-coredns-upstream-kyverno.md)). Recovery stays a separate,
operator-owned action ([ADR-015](ADR-015-disaster-recovery.md)).

The forge server is Gitea 1.27.3. The official CLI needs a newer release, so
the tool uses the REST API behind one adapter module. The tool stores no token
in the repository. It reads the forge URL, token, and repository from
host-local environment variables; public examples use an RFC 2606 domain such
as `forge.example.com`.

Talos does not downgrade by itself. A downgrade needs a reinstall from the
installer image. An automatic revert must therefore change declared git state
only, and it must report that limit.

## Decision

Provide one command that the operator starts by hand at the chosen maintenance
window:

```bash
uv run python -m scripts.cluster_upgrade
```

There is no scheduler, no timer, and no unattended merge. The operator keeps
the human time gate. The operator decides when to start the command. Before
the run,
the operator sets `FORGE_URL`, `FORGE_TOKEN`, and `FORGE_REPO` in the host
environment. The tool reads Argo CD health through `kubectl` and resolves the
controller address from the live `talos-vms` outputs. It never stores a token.

The run performs these gates in order:

1. **Discovery.** List every open pull request and classify each diff as a
   Talos pin, a Kubernetes pin, or other. Do not depend on labels: Gitea 1.27
   expects integer label IDs in its query, and the live Renovate PRs carry no
   labels. The diff guard is the safety check. Exclude revert PRs created by
   this tool: their diff changes the same pins and would otherwise be merged
   as a new upgrade. Report out-of-scope pull requests, including the Talos
   provider bump, and leave them for manual work.
   Two in-scope pull requests of the same kind stop the run instead of guessing.
   A pull request that changes only the Ansible ISO pin is out of scope.
2. **Preconditions.** Before the first merge, require a control plane with at
   least 4 vCPU and 4 GB RAM, the Talos provider pinned to `0.12.0` with a
   matching lockfile, a clean git tree on `main`, and `tofu`, `terragrunt`,
   `talosctl`, and `kubectl` on `PATH`. Check for `CrashLoopBackOff` pods in
   `kube-system` and capture the Argo CD health baseline and the live kubelet
   version.
3. **Per-pull-request gate.** Refuse a pull request whose head changed since
   discovery. Read the current CI status for each context. A failing check is
   rerun once; a check that still fails stops the run. Merge one pull request
   with the repository merge method, then pull the new `main` before apply.
4. **Two-phase apply.** Apply the Talos phase first, then the Kubernetes
   phase. Each phase is a separate apply from a separate pull request. The
   Talos phase runs the full runbook sequence: state and talosconfig backup,
   etcd snapshot, plan sanity check, `talos-vms` apply, then `talos-cluster`
   apply. The Kubernetes phase applies only the new Kubernetes pin. After the
   Kubernetes phase, run the runbook section 6 verification commands: Argo CD
   rollout restarts, application sync check, and coreDNS keeper and DNS
   checks.
5. **Pin verification after each phase.** Compare the declared pin with the
   live cluster. The Talos server tag must equal the `version` pin, and the
   kubelet version must equal `v` plus the `kubernetes_version` pin. A
   final health check updates the current version line in the runbook.
6. **Health check after the full upgrade.** Poll Argo CD application health
   against the baseline after both phases and the section 6 steps finish. Two
   consecutive clean samples end the poll. A change from healthy to unhealthy
   that persists through the poll stops the run. An application that was
   already unhealthy and stays unhealthy does not stop the run, and neither
   does a change from unhealthy to healthy. There is no intermediate health
   comparison between the two phases.
7. **Revert policy.** Stop at the first failed gate or verification and do not
   continue to the next pull request. A Talos phase failure opens a revert PR
   for the Talos pin commit. A Kubernetes phase failure, including the final
   health regression, opens a revert PR for both pin commits. The tool creates
   and pushes the revert branch, then opens the PR for operator review. It
   never merges the revert PR. A stop before any merge opens no revert PR,
   because no pin commit exists. A failure in the runbook version edit after
   health passes opens no revert PR.

The revert restores declared state in git. It does not downgrade Talos on the
nodes. The revert PR body states that limit; a node that must move back to an
older Talos is reimaged from the installer image under the manual recovery
procedure in the runbook.

The runbook keeps all manual steps. The tool runs the recorded commands.

## Consequences

**Positive**

- One manual start per upgrade window. Repetition moves out of the operator
  workflow while the timing decision stays with the operator.
- The two-phase order, precondition gates, and per-phase pin checks keep the
  failure modes already documented in the runbook.
- Health is compared once, at the point where the full upgrade is observable.
  An already unhealthy application does not block an otherwise good upgrade.
- The revert PR stays open for review. Its body states the Talos downgrade
  limit.
- Forge operations stay in one adapter, so a later Forgejo migration changes
  the adapter and not the upgrade flow. The public examples use an RFC 2606
  domain and contain no private hostname, URL, token, or path.

**Negative**

- The operator must be present to start the run. No scheduler means no
  automatic upgrade during an unattended window.
- The tool only handles one Talos and one Kubernetes pin pull request.
  Provider bumps, lockfiles, and template changes still need manual work.
- A revert PR restores git state only. Talos stays on the new version until an
  operator reinstalls from the installer image, so recovery remains a manual
  decision.
- The tool reads live version and health output as text. Malformed output
  stops the run rather than guessing, which adds false stops when a command
  changes shape.
- Running the recorded runbook commands requires host access to the state
  backend, `talosctl`, and Argo CD. The tool cannot run from the sandbox.
