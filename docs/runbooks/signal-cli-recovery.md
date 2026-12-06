# Runbook: signal-cli-rest-api PVC Recovery

Recovers alert delivery when the signal-cli-rest-api registration PVC is lost
([ADR-012](../decisions/ADR-012-alerting.md), rule ALT-02 in the
[rulebook](../infra-rulebook.md)). The registration data (linked device
account) lives on a `longhorn` PVC with 3 replicas. Losing it unlinks the
Signal account from this server. Alertmanager keeps its config, but every
`/v2/send` call fails until one of the paths below runs.

Three paths:

- **Path A, re-register.** Fresh PVC, fresh registration. Always possible, needs a Signal verification code.
- **Path B, restore.** Longhorn backup restore, no registration needed. Needs a Longhorn backup.
- **Path C, import.** Copy an existing signal-cli data directory into the PVC. Use this when moving the Docker Compose service to Kubernetes. No registration needed.

## Prerequisites

- Cluster admin kubeconfig, `kubectl`
- Access to the Signal number: you get the verification code by SMS or call
- The Signal number, as used at first registration (`+<country><digits>`)
- For Path C: the compose `config/` directory and `kubectl cp`
- `curl`

## Path A: re-register

### 1. Find and drop the broken PVC

```bash
kubectl -n observability get pvc,deploy,pods -l app=signal-cli-rest-api
```

Check the volume first. Longhorn keeps a broken volume even when the PVC is
gone, so delete the volume in the Longhorn UI if it shows up there.

```bash
kubectl -n observability scale deploy/signal-cli-rest-api --replicas=0
kubectl -n observability delete pvc <pvc-name>
```

The storage class stays `longhorn` (3 replicas, ALT-02). Do not accept a
`longhorn-single-replica` fallback.

### 2. Recreate the PVC and the app

Apply the manifests from the repo, then scale back up:

```bash
git -C <repo> checkout main -- kubernetes/apps/
kubectl -n observability apply -f <pvc-manifest>.yaml
kubectl -n observability scale deploy/signal-cli-rest-api --replicas=1
```

If the manifests are missing, this is a 100% IaC rule violation in progress.
Fix it: write the manifests, commit, let ArgoCD converge. A manual apply may
serve only as the temporary verification step.

### 3. Register

```bash
kubectl -n observability port-forward svc/signal-cli-rest-api 8080:8080
```

```bash
curl -X POST 'http://localhost:8080/v1/register/<number>'
```

The code arrives by SMS on the number. Enter it within the deadline:

```bash
curl -X POST 'http://localhost:8080/v1/register/<number>/verify/<code>'
```

This is a full new registration on this machine. Signal chat history and
group memberships that this number created are gone. Group members see a
device-less number rejoin as a plain number. Personal Signal on your phone
keeps its own history.

### 4. Check alert delivery

Send one test message:

```bash
curl -X POST 'http://localhost:8080/v2/send' \
  -H 'Content-Type: application/json' \
  -d '{"number": "<number>", "recipients": ["<number>"], "message": "test"}'
```

Then fire an Alertmanager test alert or wait for the next warning. Alert
recipients that reference group IDs are dead and need group names or plain
numbers instead.

## Path B: restore from Longhorn backup

Faster history-preserving path once Longhorn backups exist. Today no backup
target runs for Longhorn, so mark this path unavailable until the backup
target lands.

1. Scale the deployment to 0.
2. Longhorn UI, back to "Restore" the backup, restore to a new PVC in `observability` with storage class `longhorn`.
3. Point the deployment's volume at the restored PVC, keep the claim name stable or rename the volume reference in git.
4. Scale up. No registration needed, the linked device account comes back with the volume.
5. Check alert delivery as in Path A, step 4.

If the backup is older than the loss, alert delivery works but with stale
registration state. Test before you rely on it.

## Path C: import from Docker Compose

Moves the registered account into Kubernetes without a new verification code.
signal-cli stores the account, contacts and trust state in one directory, so
copying that directory preserves them. Do this before the Application lands on
`main`: the temporary `kubectl` steps below are a data move on an unmerged
branch, not a cluster fix.

### 1. Create the PVC

```bash
kubectl -n observability apply -f kubernetes/apps/observability/signal-cli-rest-api/pvc.yaml
```

The claim name matches the Deployment volume. ArgoCD adopts this PVC when the
Application lands; it does not create a second one.

### 2. Mount it in a temporary pod

```bash
kubectl -n observability apply -f - <<'EOF'
apiVersion: v1
kind: Pod
metadata:
  name: signal-import
  namespace: observability
spec:
  restartPolicy: Never
  securityContext:
    fsGroup: 1000
  containers:
    - name: import
      image: bbernhard/signal-cli-rest-api:0.102
      command: ["sleep", "3600"]
      volumeMounts:
        - name: data
          mountPath: /home/.local/share/signal-cli
  volumes:
    - name: data
      persistentVolumeClaim:
        claimName: signal-cli-rest-api
EOF
```

### 3. Copy the compose data and check ownership

Run from the compose directory. The trailing dot copies the directory contents,
not the directory itself.

```bash
kubectl -n observability cp ./config/. signal-import:/home/.local/share/signal-cli/
kubectl -n observability exec signal-import -- ls -lan /home/.local/share/signal-cli
```

The container runs as uid 1000, so `kubectl cp` creates the data files as
1000\. `fsGroup: 1000` gives that group access to the mount. The mount root and
`lost+found` stay root-owned; chowning them as uid 1000 fails and changes
nothing.

Only if the files under `data/` have the wrong owner, fix that directory as
root:

```bash
kubectl -n observability exec -u 0 signal-import -- chown -R 1000:1000 /home/.local/share/signal-cli/data
```

### 4. Finish the move

```bash
kubectl -n observability delete pod signal-import
```

Merge the branch to `main`. ArgoCD creates the Deployment and Service on the
PVC that now holds the imported data. No registration step follows.

### 5. Check the import

Port-forward the service, then list contacts for the registered number:

```bash
kubectl -n observability port-forward svc/signal-cli-rest-api 8080:8080
curl 'http://localhost:8080/v1/contacts/<number>'
```

The trusted contacts from the compose instance appear in the response. Then
check alert delivery as in Path A, step 4.
