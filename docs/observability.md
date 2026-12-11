# Observability runbook

## What exists

| Surface | What it shows | How |
|---|---|---|
| Ingest log line | one per POST: `device_id`, `seq_min`/`seq_max`, counts by outcome, per-seq outcomes (batches ≤ 20), `latency_ms`, `lag_ms_max`, `skew_ms`, `queue_depth`, `bytes`, `kid` | `telnyx-edge logs coldchain-ingest --tail` or `--json \| jq` |
| Rejection log line | `ingest_rejected` with `http_status` and `reason` (bad_signature, timestamp_out_of_window, unknown_device, invalid_envelope, rate_limited...) | same |
| Transition log line | alert raised/cleared, device offline/online (with gap and burst), seq epoch change, agent restart | `telnyx-edge actors logs Device --tail` |
| Platform invocation logs and metrics | one record per HTTP request and per actor method call; latency percentiles, error rates | `telnyx-edge logs ... --type invocations`, `telnyx-edge metrics coldchain-ingest`, `telnyx-edge actors metrics Device` |
| `/v1/fleet` | readings/min, duplicate rate (15 min), ingest lag p50/p95/p99, stalest devices, counts by alert and connectivity | dashboard at `/`, or curl with the read token |
| `/metrics` | Prometheus text: per-device counters, last-post age, temperature, RSRP, queue depth, alert, online, open gaps; fleet lag quantiles | any scraper with the read token |
| `/v1/devices/<id>/diagnose` | verdict + checks + next steps | dashboard "diagnose" button |
| Device journal | capture, sent (status, RTT, bytes, connection reuse), backoff, clock correction, dead letters | `journalctl -u coldchain-agent -f` |

## Within a minute: device silent, ingest broken, or SIM blocked?

Set the reporting interval to 20 s and `offline_after_s` to 45
(`PUT /v1/admin/config {"alerts":{"offline_after_s":45}}`), and run a canary (below).

**(a) The device went silent.** Its actor alarm fires 45 s after its last authenticated
POST: `device_offline` in the actor logs, `coldchain_device_online{device=...} 0`, red
badge on the dashboard. Diagnosis then splits it with the SIM's network-side view:
- `device_offline_network`: no live data session. Power, antenna, coverage, modem.
- `device_app_silent`: the SIM has a data session but the agent is not posting. Check
  `journalctl -u coldchain-agent`; systemd's watchdog restarts a hung agent within 3 min.
- `device_rejected`: it *is* talking but being refused; the reason is in the diagnosis.

**(b) Ingest broke.** Two cases:
- *Partial* (function up, actors or KV failing): every device goes offline at once and
  diagnosis says `ingest_suspect`. The function logs `event: "unhandled"` with the error;
  `telnyx-edge metrics coldchain-ingest --errors` shows the 5xx rate.
- *Total* (function down or unreachable): nothing inside can report it, so it is detected
  from outside. The canary's POSTs fail (non-200 or timeout) within one interval; an
  uptime check on `/health/readiness` fails. Alert on the canary's failures, not on the
  dashboard.

**(c) SIM disabled or out of data.** The Wireless API says so directly: diagnosis shows
`sim_blocked` (disabled, standby, `data_limit_exceeded`) or `sim_out_of_data`, and warns at
80 % of the limit. SIM status is cached for 60 s, so this appears within a minute of the
change. For push instead of pull, Telnyx SIM data usage notifications can call a webhook.

## The canary

A device that only proves ingest works end to end, from a different network than the
fleet:

```bash
cd device
COLDCHAIN_ADMIN_TOKEN=... COLDCHAIN_READ_TOKEN=... \
  uv run coldchain-sim --url https://<host> --scenario canary --interval 20 --duration 86400
```

It registers `canary-01`, then signs and posts like a real device. Diagnosis compares every
quiet device against it.

## Useful queries

```bash
# everything one device did in the last 15 minutes
telnyx-edge logs coldchain-ingest --since 15m --json | jq -r '.data[].message' | jq -c 'select(.device_id=="cc-fridge-01")'
# rejected requests by reason
telnyx-edge logs coldchain-ingest --since 1h --json | jq -r '.data[].message' | jq -r 'select(.event=="ingest_rejected") | .reason' | sort | uniq -c
# ingest lag outliers
telnyx-edge logs coldchain-ingest --since 1h --json | jq -r '.data[].message' | jq -c 'select(.event=="ingest" and .lag_ms_max > 60000)'
```
