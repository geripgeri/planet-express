# ADR-012: Alert Delivery via Signal and signal-cli-rest-api

## Status

Accepted

## Context

The observability stack is in place, see [ADR-011](ADR-011-observability.md) for the components. The remaining gap is last-mile alert delivery: getting a firing alert to a human reliably.

The constraints for this homelab are:

- **Solo operator.** No on-call rotation, no escalation path. Alerts must reach one person on a personal device
- **Mobile push required.** The most likely scenario for a firing alert is being away from a desk, so the channel must push to a phone rather than require dashboard polling
- **Low infrastructure dependency.** The delivery path should not depend on the services being monitored, because a channel routing through in-cluster infrastructure shares fate with what it reports on
- **No vendor lock-in on a critical path.** A commercial SaaS changing pricing or terms should not break alerting

Incident Response Management (IRM) platforms ([PagerDuty](https://www.pagerduty.com), [OpsGenie](https://www.atlassian.com/software/opsgenie), [Grafana OnCall](https://grafana.com/products/oncall/)) are out of scope by design: they exist for teams with escalation policies, acknowledgement workflows, and on-call schedules. A solo operator's incident response is to see the notification, decide whether to act now or in the morning, and act, so IRM complexity adds nothing.

Two candidates were ruled out before evaluation:

- **[Grafana OnCall OSS](https://github.com/grafana/oncall)** was archived in March 2026. The repository is read-only with no further security patches or development, and deploying freshly archived infrastructure as a core alerting component is not reasonable
- **OpsGenie** has a published end-of-life (EOL) date in 2027, and building on a platform with a known wind-down date forces a migration whether you want one or not

Email was rejected as a primary channel because it has pull semantics: the alert waits in a queue until you check, instead of interrupting. Slack was rejected as a SaaS dependency on the alert path, with an uncertain free tier trajectory under Salesforce ownership. Telegram was passed over because end-to-end (E2E) encryption is opt-in rather than default, which conflicts with preferring platforms that are private by design. ntfy self-hosted was rejected because it runs inside the cluster and shares fate with the infrastructure it would report on. Pushover was rejected as a small commercial SaaS with no open-source fallback.

[Signal](https://signal.org) addresses all of these directly: E2E encrypted by default with a published, audited protocol, an open-source client, and a service run by a non-profit. The [signal-cli-rest-api](https://github.com/bbernhard/signal-cli-rest-api) project wraps [signal-cli](https://github.com/AsamK/signal-cli) in a REST API, which gives Alertmanager's `webhook_configs` receiver a clean integration point with no custom code.

The shared-fate concern applies here too: signal-cli-rest-api runs inside the cluster. On single-host hardware there is no "outside the cluster" that is meaningfully more reliable, because both live on the same physical machine, and the failure modes that would take down signal-cli-rest-api and Alertmanager's routing together are the same ones that break any delivery path. The in-cluster deployment therefore does not materially change the reliability picture for this topology.

## Decision

I will route alerts through Alertmanager's `webhook_configs` receiver to a signal-cli-rest-api instance running as a Kubernetes deployment in the `observability` namespace, delivering push notifications to a personal Signal account.

signal-cli-rest-api is deployed with a ClusterIP service on port 8080. Alertmanager targets `http://signal-cli-rest-api.observability.svc:8080/v2/send`. I also expose the API at `signal.peidl.net` through the shared Gateway (see [ADR-005](ADR-005-cilium-gateway-api.md)) so other services and my own machine can call it. The route has no OIDC or forward auth. Authentik forward auth is not configured in this cluster yet. The two API clients cannot send a token either: Home Assistant's signal_messenger integration has no auth setting, and Apprise sends Basic Auth only. I accept the AUTH-01 gap and keep `signal.peidl.net` resolvable on internal DNS only. Anyone on the internal network can still send messages as the registered number.

```yaml
alertmanager:
  config:
    receivers:
      - name: signal
        webhook_configs:
          - url: 'http://signal-cli-rest-api.observability.svc:8080/v2/send'
            send_resolved: true
            http_config:
              bearer_token_file: /var/run/secrets/alertmanager/token
    route:
      receiver: signal
      group_by: ['alertname', 'namespace']
      group_wait: 30s
      group_interval: 5m
      repeat_interval: 4h
```

`send_resolved: true` sends a follow-up notification when a firing alert clears. The grouping and repeat intervals are conservative by design: one notification when something starts firing, one when it clears, and a periodic reminder while it stays open. A homelab does not need sub-minute alerting latency.

The first deployment imports the existing signal-cli data directory into the PVC, so the number stays registered and contacts keep their trust state. A fresh deployment without that data needs a one-time registration through the REST API with an SMS verification code. The import and registration paths are in the [signal-cli recovery runbook](../runbooks/signal-cli-recovery.md). Registration data persists to a Longhorn (see [ADR-007](ADR-007-longhorn.md)) 3-replica PVC (not `longhorn-single-replica`) to survive pod restarts without re-registration.

## Consequences

**Positive:**

- Push notifications reach a personal mobile device within seconds of an alert firing, with no intermediate SaaS dependency beyond Signal's own infrastructure
- `send_resolved: true` confirms when a condition clears, which removes the need to poll Grafana to verify recovery
- Alertmanager grouping prevents notification storms during flapping conditions
- signal-cli-rest-api is a standard Kubernetes workload: Renovate (see [ADR-004](ADR-004-renovate.md)) bumps the image, ArgoCD (see [ADR-003](ADR-003-argocd.md)) reconciles it, and the same operational patterns apply as for every other app in the cluster
- Alert payloads (hostnames, IPs, service names) are E2E encrypted in transit, so Signal's infrastructure cannot read them

**Negative:**

- No IRM workflows: no acknowledgement, no escalation, no runbook links in the notification. Not a gap for a solo operator, but it would be for a team
- Alert delivery depends on the cluster being healthy enough to route. If Alertmanager cannot reach the webhook endpoint, no alerts get delivered whatever endpoint is chosen. A truly independent path (a sidecar process on the Proxmox host, for example) is more resilient but adds significant complexity for marginal gain on single-host hardware
- External callers reach the API without authentication until forward auth is configured
- Signal message history is not indexed or searchable. Post-incident review of "all alerts over the past 72 hours" comes from Alertmanager's storage and Grafana, not the message thread
