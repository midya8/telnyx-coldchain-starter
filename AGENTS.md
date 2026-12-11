# AGENTS.md

Notes for AI coding agents (OpenCode with Telnyx-hosted models, or others) working in this repo.

## Layout

- `edge/`: Telnyx Edge Compute project (`telnyx.toml`, TypeScript). Business logic is in
  `edge/src/core/` as pure functions; `device-actor.ts` and `index.ts` are thin adapters.
- `device/`: Python package `coldchain` (agent, simulator, provisioning, benchmark). The
  agent must stay standard-library only (it runs on the device).
- `schema/`: the telemetry JSON Schema and the HMAC test vectors shared by both languages.

## Commands

```bash
cd edge && npm ci && npm run typecheck && npm test          # all edge tests, no Docker needed
cd device && uv sync --extra dev && uv run ruff check . && uv run ruff format --check . && uv run pytest -q
scripts/dev-up.sh                                            # real local runtime (Docker)
cd device && uv run coldchain-sim --scenario all --check --offline-after 15 --duration 40 --interval 2
```

## Rules

- Never commit secrets. Device keys, tokens and the master key come from a secret manager;
  `edge/dev/compose.override.yaml` holds throwaway dev values only.
- Change the wire format only together with `schema/telemetry.v1.schema.json`, both
  validators, and the signing vectors if signing changes. Both test suites must pass.
- Values stored in actor storage or passed to/from actor methods must not contain the same
  object twice (the runtime codec rejects it; see docs/dev-log.md entry 3). The test fake
  enforces this.
- After editing `telnyx.toml` bindings, run `telnyx-edge types` and commit `telnyx-env.d.ts`.
- Keep health probes (`/health`, `/health/*`) unauthenticated.
