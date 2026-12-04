# Bundle Dashboard

A public **Service** in the BYOX PR-bundle chain
([spec](../dev-planning/byox-pr-bundle-chain/dashboard-spec.md)). One page per `run_id`:
the `bundle-verdict` table, the #1211 closed-window chart, the #1213 window-update chart
with restarted windows marked, and the #1207 Postgres counts against `bundle-raw`. It
refreshes every 10 s.

QS reads `bundle-verdict`, `bundle-windows`, `bundle-updates` and `bundle-raw` into memory
on the main thread; a stdlib HTTP server on port 8080 serves the page and the JSON. The
consumer group is `<CONSUMER_GROUP_PREFIX>_<random>`, fresh per start from `earliest`, so
a restart rebuilds the same view after a 10-30 s replay. Postgres is queried per request.

| route | returns |
|---|---|
| `/` | the page |
| `/healthz` | `{"runs": n}` |
| `/api/runs` | `[{"run_id", "summary"}]`, oldest first |
| `/api/runs/<run_id>` | the run's payload; `postgres` is `null` before the sink creates the table; 404 for an unknown run |

## Open it

Once, on the workstation:

- Add to `C:\Windows\System32\drivers\etc\hosts` (admin):
  `100.127.209.85  bundle-dashboard-demo-quixstreamstests-quixstreamdeployed.edge.byox.demo`
- Tailscale up; Chrome's Secure DNS off (it bypasses the hosts file); trust the Quix
  Test Root CA or click through the certificate warning.

Start Bundle Dashboard (any time; it replays) and open
<https://bundle-dashboard-demo-quixstreamstests-quixstreamdeployed.edge.byox.demo>.

Probe without the hosts line:

```bash
H=bundle-dashboard-demo-quixstreamstests-quixstreamdeployed.edge.byox.demo
curl -sk --resolve "$H:443:100.127.209.85" "https://$H/healthz"
```

Locally, `docker compose -f tools/bundle_local/compose.yaml up -d --build` starts it on
<http://localhost:8080>. Variables are described in `app.yaml`.
