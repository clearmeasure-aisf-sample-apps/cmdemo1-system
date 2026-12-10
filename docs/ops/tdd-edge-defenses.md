# TDD edge defenses (FCOS-21) — removed Dec 9, 2026

> **Removed for cost (Jeffrey, Dec 9 2026, 8:35 PM CT).** `infra/own/edge.bicep` and its call in `infra/main.bicep` are gone; the tdd stack deletes `afd-cmdemo1-tdd` and `wafcmdemo1tdd` on its next apply (deleteResources). tdd is reached at the ui Container App's own address, with no edge rate limit. The rest of this page is the history of what was there.

Approved by Jeffrey on Dec 3 2026 ("I approve all your recommendations"), from the TDD DoS review (cmdemo1-system #1030).

| Part | Where | What |
|---|---|---|
| Azure Front Door Standard | `infra/own/edge.bicep`, called from `infra/main.bicep` (variable `edgeEnvironments`, tdd only) | `afd-cmdemo1-tdd`: one endpoint, one origin (the ui Container App), probe `/_healthcheck` every 255 s |
| WAF policy (custom rules) | same file | Prevention mode. Rule `RateLimitPerClient`: more than 300 requests a minute from one client address (matched as RemoteAddr, every address except 192.0.2.0/24, the official Front Door quickstart pattern) is configured to answer with HTTP 429 at the edge. A 429 has not yet been confirmed from the factory box; see cmdemo1-system #1460. |
| Autoscale | `infra/modules/containerapps.bicep` (`autoscaleEnvironments`, tdd only) | up to 3 replicas when a replica has more than 50 requests in flight; other environments keep one replica |

The address is the stack output `edge` (`url`) of the tdd system release.

## Not included, on purpose

- **Azure DDoS Protection (about 3,000 USD a month):** not approved.
- **WAF managed rule sets and bot protection:** they need Front Door Premium (about 330 USD a month more); not approved. The Standard tier takes custom rules only.
- **Locking the app to Front Door:** the app's own address (`ca-cmdemo1-tdd-ui...`) still answers, because the pipeline and the acceptance tests use it. Checking the `X-Azure-FDID` header is a change of the application.

## Cost (estimate, Azure list prices)

About 35 USD a month for the profile, 5 USD for the WAF policy, 1 USD for the rule: **about 41 USD a month**, plus requests and outbound data (a few USD at demo traffic). Autoscale adds Container Apps consumption only while load is present.
