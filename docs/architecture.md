# Architecture

## Request path

1. **Device** captures a reading every `interval_s`. The reading gets its `seq` inside the
   SQLite transaction that stores it, then the agent sends whatever is queued (up to
   `batch_max`) as one signed POST.
2. **Edge Function** (`edge/src/index.ts`), per request:
   rate limit by device (`[[ratelimits]]`) → read body (≤ 512 KB) → parse auth headers →
   registry lookup in KV (cached per container) → verify HMAC and timestamp window →
   parse and validate the envelope → validate each reading on its own → load alert config
   (KV, cached) → one RPC: `env.DEVICE.idFromName(device_id).ingest(batch)` → log one
   structured line → compact response.
3. **Device actor** (`edge/src/device-actor.ts` over `core/device-state.ts`): sorts the batch
   by seq, classifies each reading (new / late / duplicate / stale), stores accepted ones,
   advances the alert state machine on new readings only, updates counters and lag samples,
   persists, and pushes its alarm out to `now + offline_after_s`.
4. **Response** lists only the exceptions (duplicates, late, rejected) plus any pending
   commands. Every reading in a 200 is final, so the device deletes the whole batch.

## Primitive choices

| Job | Primitive | Reason | Rejected alternative |
|---|---|---|---|
| Auth, validation, routing, read fan-out | Function | Stateless, scales per request | Doing auth in the actor: would serialize unauthenticated traffic behind real traffic |
| Dedupe, alert streak, rolling window, last-seen | Actor per device | Read-modify-write on every batch; the runtime guarantees one instance and one call at a time per name | KV: last-writer-wins, no compare-and-set: two overlapping requests would lose a gap or double count |
| Offline detection | Actor alarm | Fires only for the device that went quiet; wakes a sleeping instance | A cron scanning all devices: O(fleet) work every minute |
| Device registry, thresholds, flags | KV | Read-mostly, shared across all function containers, editable without a redeploy | Actor storage: config is not per-device; a "global" actor would be a throughput ceiling |
| SIM status cache | KV with TTL | One Wireless API call per SIM per minute however many viewers | No cache: the dashboard alone would hit the API every 3 s per device |

## Device actor state

One key, `state`, holding: sequence tracker (`epoch`, `highest`, sorted `missing` gaps,
`lost`, retired epochs), latest reading, last 120 readings by seq, connectivity
(`online`/`offline`, gap and burst size of the last reconnect), alert machine, last 50
transitions, lifetime totals, 60 one-minute buckets, the last 500 ingest-lag samples and 50
clock-skew samples, pending commands, the last 20 auth rejections. A few tens of KB.

Writes are durable before the caller sees the result (output gate), so an acknowledged
reading is never lost. The instance keeps an in-memory copy of the state, which is safe
because only one instance per name exists; it is dropped if a write fails.

## Messy device behaviour

| Behaviour | Handling | Test |
|---|---|---|
| Retry after a lost ACK | same seq → `duplicate`, acknowledged, not stored again | `seq.test.ts`, sim `retry` |
| Out-of-order delivery | batch sorted by seq; a seq inside a known gap is `late`, stored, never moves alerts backwards | `device-state.test.ts`, sim `reorder` |
| Reconnect burst after a dead zone | agent drains backlog in batches; actor records gap length and burst size on the offline → online transition | sim `dead-zone` |
| Malformed payload | envelope invalid → 400 (agent dead-letters it); one bad reading → rejected alone, batch still accepted | `schema.test.ts`, sim `malformed` |
| Clock skew | `timestamp_out_of_window` → 401 with `x-server-time`; agent corrects its offset and retries; skew sample kept per device | `test_agent.py`, sim `skew` |
| Storage wiped (reflash) | new random `seq_epoch` restarts dedupe; old epochs retired so a replay cannot reset it | `device-state.test.ts`, sim `reflash` |
| Probe failure | `temp_c: null` → `sensor_fault` after 3 in a row (no `temp_c` at all means no probe: no temperature alert) | `alerts.test.ts`, `device-state.test.ts`, sim `sensor-fault` |
| Drop or knock in transit | `accel_peak_g` ≥ `shock_g` (2.5 g) → a `shock` event, kept even when the reading arrives late | `device-state.test.ts` |
| Retry storm | per-device rate limit (120/min) → 429 with `retry-after` | — |

## At 10,000 devices

- **Ingest scales out as is:** per-device actors spread load by name, and each actor sees
  one device's rate (one call per 30 s), far below one instance's serial ceiling.
- **The fleet view does not:** `/v1/fleet` fans out to every actor. Replace it with
  aggregation on write: each ingest also bumps one of N shard actors (`metrics-<hash % N>`),
  or export the structured logs (`telnyx-edge log-export set ... --endpoint <OTLP>`) and
  aggregate in a metrics backend.
- **Registry reads** are cached per container; KV list is paged.
- **Keys** are derived, so 10,000 devices add no secrets. Master key rotation is staged
  through key ids (`2.x` kids accepted alongside `1.x`).
- **Wireless API:** status reads are on demand and cached; for fleet-wide watching use
  SIM data usage notifications and webhooks instead of polling.
