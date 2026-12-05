# Runbook: Editing the Renovate Config

Validate and ship changes to `renovate.json5` (and triage the PRs it raises).

Guard rules, and the incident behind each one, are recorded in
[ADR-004](../decisions/ADR-004-renovate.md). They are not repeated here:
Renovate's config migration deletes every comment in `renovate.json5`, so
anything written in that file is lost the next time the bot rewrites it.

## Prerequisites

- Node.js **>= 24.11.0** (Renovate 44 hard-requires `^24.11.0`; node 22/24.0
  fails with "Unsupported node environment detected")
- npm registry access for the initial install (the sandbox blocks npm; install
  once and keep the copy)
- Gitea token **on the host** for full lookup tests; the sandbox has none and
  GitHub is rate-limited there (`skipReason: github-token-required`)

## 1. Validate + emulate locally (sandbox)

Install Renovate once, then dry-run against the repo with no platform/token:

```bash
mkdir -p /tmp/opencode/renodry && cd /tmp/opencode/renodry
npm init -y && npm install renovate          # e.g. 44.16.1

cd <repo>
RENOVATE_CONFIG_FILE=renovate.json5 \
  LOG_LEVEL=debug \
  /tmp/opencode/renodry/node_modules/.bin/renovate \
  --platform=local --dry-run=true
```

- `--platform=local` reads the local git repo, no token and no remote. Do
  NOT pass a repo path argument: `repositories` is unsupported with
  `platform=local`.
- `LOG_LEVEL=debug` only when inspecting; the default run prints little.
- Known warnings, not errors: `RE2 not usable` (falls back to RegExp),
  `Rate limit exceeded for api.github.com` / `github-token-required`
  (no hostRules in sandbox).

### What to check in the debug log

- Extraction: `"depName": "siderolabs/talos"` with
  `"currentValue": "v1.13.8"`, `"datasource": "github-tags"`,
  `"replaceString"` showing the exact matched span, and the correct
  `packageFile` (`infrastructure/units/public/talos/talos-cluster/terragrunt.hcl`).
- Kubernetes manager: `"currentValue": "1.37.0"` + `"extractVersion"` present.
- Cilium manager: `"currentValue": "1.20.2"` + `"extractVersion"` present.
  Cilium tags are `v`-prefixed, but the `matchStrings` regex captures only
  digits. Without `extractVersionTemplate`, Renovate writes `v1.21.0` into the
  file, re-extraction finds no dependency, and the branch fails with
  `Error updating branch: update failure`.
- Garage manager: `"depName": "Deuxfleurs/garage"`, `"currentValue": "2.3.0"`,
  `"datasource": "gitea-tags"`, live tag lookup resolves (`sourceUrl`
  present). The sandbox reaches git.deuxfleurs.fr.
- Debian LXC template manager: `"depName": "debian-12-standard"`,
  `"currentValue": "12.12-1"`, correct `replaceString`. The pveam registry is
  **HTTP on purpose**: download.proxmox.com does not serve TLS for that
  hostname, and HTTPS answers with the enterprise.proxmox.com certificate
  (`ERR_TLS_CERT_ALTNAME_INVALID`). A
  `Failed to look up custom.pveam package ... no-result` warning means the
  fetch failed at all, not just TLS: Renovate swallows every custom-datasource
  fetch error into a null result, which surfaces as `no-result`. The sandbox
  also blocks port 80 by policy, so this lookup stays a known warning here. On
  the host/runner confirm the warning disappears and the debug log lists
  debian-12-standard releases for the manager.
- Guard rule merged: in the resolved config dump, the final `packageRules`
  entry has `"matchPackageNames": ["siderolabs/talos", ...]`,
  `"automerge": false`, `"prPriority": 10`,
  `"labels": ["renovate", "cluster-upgrade"]`. It must stay the LAST rule (or
  at least after the automerge rules) so `automerge: false` wins.
- The comment in that last rule explains why. Renovate's config migration
  deletes it, so the same rationale now lives in
  [ADR-004](../decisions/ADR-004-renovate.md) under "Automerge Guards and the
  Config Migration". Read that before reordering or adding a guard.

## 2. Ship

```bash
git add renovate.json5 docs/runbooks/renovate-config-edit.md
git commit        # scope: chore(renovate) for config, docs(runbooks) for this file
```

Normal PR flow (leela/fry). Do not merge the config PR and a
`cluster-upgrade` PR in the same batch if you want to review lookups first.

## 3. Triage Renovate PRs

The config-migration PR ("chore(config): migrate Renovate config") is special:
it rewrites the whole file in single quotes with every comment stripped, and
drops the deprecated `requiredStatusChecks` key. It changes no guard rule.
Merge it once the tooling can read the result; the rationale it deletes already
lives in [ADR-004](../decisions/ADR-004-renovate.md).

- **`cluster-upgrade` label** (Talos/K8s): never automerged by design.
  Follow `docs/runbooks/talos-k8s-upgrade.md`: maintenance window, etcd
  snapshot, plan expectations.
- **`garage-upgrade` label**: never automerged. The garage-checksum workflow
  auto-fills the sha256 checksum. Still verify the binary with `--version` and
  `sha256sum` during review before merging.
- **`security` label**: OSV vulnerability alerts, `prPriority: 20`, not held
  by `minimumReleaseAge`. Merge promptly.
- **Everything else** (minor/patch, non-0.x): automerged by the last rules,
  nothing to do. Digests and lockfile maintenance also automerge.
- **`ignored: gitea-incompatible actions`**: `enabled: false`. An immortal PR
  here means the ignore rule stopped matching. Re-check the action name.

## 4. If a config change misbehaves

- Re-run step 1. The debug log shows the merged config, extraction and
  `skipReason`s. Most issues are regex or `managerFilePatterns` mismatches.
- Confirm the guard is still the last matching rule for
  `siderolabs/talos`/`kubernetes/kubernetes`. Rule order is decisive for
  `automerge`.
- On the host, full validation with a real token:
  `RENOVATE_TOKEN=<gitea-token> npx renovate-config-validator`
