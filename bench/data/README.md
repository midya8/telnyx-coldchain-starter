# Published benchmark runs

Each run directory here is copied from the device's `bench/out/<run id>/` plus the laptop's
`sim_usage.csv`, then processed with `coldchain-bench-report`:

```
<run id>/
  plan.toml          the plan as run
  environment.json   device, modem, RAT, clock sync, settle time
  phases.jsonl       per phase: times, interface counters, radio context
  requests.jsonl     per request: TLS bytes, handshake, reuse, RTT, ingest lag, status
  sim_usage.csv      billed usage polled from the Wireless API (coldchain-bench-observe)
  REPORT.md          tables and projections   summary.json   chart.svg
```

No runs yet: the first one needs the device on a Telnyx SIM.
