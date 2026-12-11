# Development log

What broke, what signal showed it, and what changed. Newest at the bottom. This is the
evidence trail for demo day ("one thing that broke during development and how you found
it"), so every entry names the signal, not a guess.

Hardware and network entries go here too once the device is on the bench: modem output,
APN problems, signal readings, anything that did not work the first time.

---

## 1. Off-by-one at the edge of the dedupe window

- **Symptom:** unit test `seq.test.ts > calls readings older than the window stale` failed:
  expected gaps `[12..19]`, got `[13..19]`.
- **Signal:** the test asserted both the gap list and the `lost` counter at the window boundary.
- **Cause:** new gaps were recorded from `seq - window`, but staleness and eviction used
  `highest - window` with `<=`. The oldest gap was recorded, then evicted on the same
  commit: counted as missing *and* lost.
- **Fix:** the window is `(highest - window, highest]` everywhere; gaps start at
  `seq - window + 1`. Test now also checks that seq 12 is stale and 13 is late.

## 2. A device refused on every request was reported as "never seen"

- **Symptom:** end-to-end test `ingest.test.ts > rejects bad signatures...` expected the
  diagnosis `device_rejected` and got `never_seen`.
- **Signal:** the test registers a device, sends only badly signed requests, then asks
  `/v1/devices/:id/diagnose`.
- **Cause:** the verdict checks ran `never_seen` before `device_rejected`. A device that
  has never succeeded but is actively being refused (wrong key, broken clock) is the more
  useful answer.
- **Fix:** check recent rejections first.

## 3. Unit tests green, real actor runtime returned 500 on every ingest (hardest one)

- **Symptom:** all 80 vitest tests passed. The first smoke test against the local
  `telnyx-edge dev` stack got `500 {"error":"internal"}` on `POST /v1/telemetry`.
  `GET /v1/devices/:id` still worked.
- **Signal:** the function's structured log line `event: "unhandled"` in
  `docker compose ... logs function-runtime`:
  `actor invocation v0-dev__Device/smoke-01.ingest returned 500 ... CodecError: cannot encode circular reference at .window[2]`.
  The actor runtime's invocation log showed `method: ingest, outcome: error`.
- **Cause:** `state.latest` was the same object as the newest entry in `state.window`.
  There is no cycle, but the actor storage codec refuses any object reachable twice in one
  value. My test fake used `structuredClone`, which allows shared references, so tests
  could not see it.
- **Fix:** store a copy in `latest`. Then make the fake as strict as production:
  `assertCodecSafe()` in `test/fake-runtime.ts` rejects shared references on every
  `storage.put` and every stub call, plus a test that the state is codec-safe.
- **Proof the guard works:** put the bug back (`s.latest = stored`), and 8 tests fail with
  the same message as the real runtime. With the fix, all pass.
- **Lesson:** a fake that is more permissive than the real thing hides a whole class of
  bugs. Run against `telnyx-edge dev` before trusting a green unit suite.

## 4. Rejected readings showed up as lost data

- **Symptom:** simulator `malformed` scenario: `rej=4 gaps=3 delivery=0.8421`.
- **Signal:** `coldchain-sim --check` prints the server's view of each device; the delivery
  ratio was below 1 although every reading had reached the server.
- **Cause:** a reading rejected for a bad value was not committed to the sequence tracker,
  so its seq stayed a gap forever. Delivery (a transport property) was mixed up with
  validity (a data property).
- **Fix:** a rejected reading with a usable seq is marked seen but not stored; its retry
  is a duplicate. Delivery ratio counts rejected readings as delivered. Re-run: `rej=6 gaps=0 delivery=1`.

## 5. The reorder scenario never reordered anything

- **Symptom:** `FAIL reorder ... late=0`.
- **Cause:** the simulated device flushed after every capture, so every batch had one
  reading and there was nothing to shuffle.
- **Fix:** the reorder device sends every third capture. Re-run: `late=3`, no gaps.

## 6. After a 413 the agent waited a whole interval before retrying

- **Symptom:** `test_payload_too_large_halves_the_batch`: requests `[8]`, expected `[8, 4, 4]`.
- **Cause:** `flush()` stopped on any non-OK result, including the ones the agent had just
  fixed itself (halved batch, corrected clock).
- **Fix:** retry immediately after a local fix (413 or 401 `timestamp_out_of_window`); stop
  only on failures that need time or a human.

## 7. The CLI said "API key is invalid"; the key was fine (account level)

- **Symptom:** right after creating an API key, `telnyx-edge status` printed
  `❌ API key is invalid`, and the setup script stopped there.
- **Signal:** the same key returned 200 on `GET /v2/balance`. `telnyx-edge status -v` showed
  the check calls `GET /v2/compute/funcs`; called directly, that returned 403, code 10038:
  "This feature is not permitted at this account level".
- **Cause:** new accounts start at the Pretrial level, which has no Edge Compute and no
  Wireless. Trial (fraud review: connect GitHub or LinkedIn in the portal) unlocks Edge
  Compute; registering a physical SIM needs Paid.
- **Fix:** upgraded to Trial in the portal; `status` passed and `setup-telnyx.sh` deployed on
  the first run. DX note for the CLI: it reports every non-200 from that check as an invalid
  key instead of showing the API's error detail.

## 8. Signup sign-in links failed when pasted from chat

- **Symptom:** `GET` on the emailed single-use sign-in link returned 401, several times.
- **Signal:** the error detail differed ("Your sign-in link has expired" vs "You must be
  authenticated"), and the `portal_redirect_token` is a UUIDv7, so its issue time could be
  compared with when each signup request was sent.
- **Cause:** links expire about 15 minutes after they are sent, and a newer signup request
  invalidates the previous link. `POST /v2/bot_signup/resend_magic_link` returned 404 (the
  runbook says it always returns 200), so every retry meant a new signup request and a new
  email.
- **Fix:** created the API key in the portal instead. Lesson for the agent flow: the human
  hop between the inbox and the agent has to happen within minutes.

## 9. Simulator against the deployment: `CERTIFICATE_VERIFY_FAILED` on macOS

- **Symptom:** the first `coldchain-sim` run against the `telnyxcompute.com` URL died on the
  first request with `CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate`.
- **Signal:** `curl` to the same URL worked; the Python traceback pointed at the TLS handshake.
- **Cause:** python.org builds of Python on macOS ship without CA roots (they need the
  "Install Certificates" step). The device itself uses the Pi's system CA store.
- **Fix:** `SSL_CERT_FILE=/etc/ssl/cert.pem`; then all 11 scenarios passed against the live
  deployment. Documented in the README.

## 10. No bars on the eSIM: coverage, not the SIM

- **Symptom:** after installing the Telnyx eSIM in a hotel room, the line showed no bars, and
  manual network selection listed no networks at all.
- **Signal:** the Wireless API's connectivity log
  (`GET /v2/sim_cards/{id}/wireless_connectivity_logs`) had **zero** entries, while the SIM was
  `enabled` and `installed`: the phone had never reached a network to try. The phone's own SIM
  had no service in that room either.
- **Cause:** no coverage indoors. Nothing was wrong with the eSIM or its provisioning.
- **Fix:** none needed. Outside, the eSIM attached to Telcel (MCC 334, MNC 020) on LTE within
  minutes, and the log filled with data sessions. Device health is not SIM health, and
  neither is coverage: the log tells the three apart (docs/connectivity.md).

## 11. A loose copy of the runner: `ModuleNotFoundError: No module named 'coldchain'`

- **Symptom:** the first run in Pythonista stopped on that import error.
- **Signal:** the editor tab said `run_iphone.py (1)`: Pythonista had a copy of the runner
  imported on its own, outside the `coldchain-iphone` folder, so `coldchain/` wasn't next to it.
- **Fix:** run the copy inside the folder. The runner now checks for `coldchain/__init__.py`
  next to itself and says which file to open instead of a bare import error. That change was
  made by OpenCode on Telnyx's GLM-5.2 (docs/opencode.md has the prompt); the same prompt
  on Kimi-K2.6 produced nothing before the 15-minute timeout, while a one-line prompt on
  Kimi-K2.6 answered at once. GLM-5.2 read the code, edited `provision.py` and
  `test_ios.py`, ran the tests and both ruff checks, and reported a two-file diff, which was
  reviewed and kept as is.
