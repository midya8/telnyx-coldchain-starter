# Device authentication and secrets

## Scheme

Each device holds one 32-byte key, `K_dev`. The server never stores it: it derives it.

```
K_dev     = HMAC-SHA256(MASTER_KEY_v<m>, "coldchain/device-key/v1|<device_id>|<kid>")     kid = "<m>.<n>"
signature = HMAC-SHA256(K_dev, "CC1\n<device_id>\n<kid>\n<X-Timestamp>\n<hex sha256(body)>")
```

Headers on every POST: `X-Device-Id`, `X-Key-Id`, `X-Timestamp` (ms), `X-Signature` (hex).

The server checks, in order: the device is registered and not revoked; the kid is one of
the device's accepted kids; the timestamp is within ±300 s; the signature matches
(constant-time); the body's `device_id` equals the header. A valid signature for device A
can never write as device B.

Both sides are tested against the same vectors (`schema/auth-test-vectors.json`, checked in
`edge/test/auth.test.ts` and `device/tests/test_protocol.py`).

## Why derived keys

- No per-device secret store to protect or scale: 10,000 devices are 10,000 registry
  entries holding only kids, not keys.
- The master key lives only in a Telnyx secret (`COLDCHAIN_DEVICE_MASTER_KEY_V1`) and a
  backup in a secret manager. It never leaves the server side.
- A leaked device key compromises that device only.

## Replays

A replayed request outside ±300 s is refused. Inside the window, replaying a batch is
harmless: its readings are already seen and come back `duplicate`. A replay of an old
`seq_epoch` cannot reset duplicate detection: retired epochs are refused.

## Rotation

- **One device (routine or suspected leak):** `POST /v1/admin/devices/<id>/rotate-key`
  returns the new key and kid `<m>.<n+1>`. The registry accepts both kids. Install the new
  key on the device; the first request signed with it retires the old kid automatically
  (`key_rotation_completed` in the logs). If a device never switches, both stay valid until
  an admin revokes or rotates again (at most three kids are kept).
- **Master key (server-side leak):** add `COLDCHAIN_DEVICE_MASTER_KEY_V2`, set
  `MASTER_KEY_VERSION = "2"`, ship. New rotations issue `2.x` kids while `1.x` keys keep
  working; rotate every device, then delete V1.
- **Revocation:** `POST /v1/admin/devices/<id>/revoke` → every request gets 403.
  Takes effect within `KV_CACHE_TTL_S` (15 s) in every container.

Next step for a production fleet: deliver new keys over the downlink command channel
(already used for `set_interval`) instead of by hand.

## Where secrets live

| Secret | Where | Never |
|---|---|---|
| Master key, admin token, read token | Telnyx secrets (injected as env vars) + Bitwarden backup | in `telnyx.toml`, git, logs |
| Device key | device: `/etc/coldchain/device.key`, 0600, owned by the `coldchain` user | printed, logged, or on the laptop after install |
| Telnyx API key | Bitwarden; injected with `bws run --` | in `.env`, scripts, shell history |

`edge/dev/compose.override.yaml` holds throwaway values for the local stack only, never
used by `ship`.

## Admin and read APIs

Bearer tokens compared in constant time. The admin token can register, rotate, revoke,
change config and queue commands; the read token only reads (dashboard, fleet, metrics,
diagnosis). Health probes are unauthenticated, as the platform requires.
