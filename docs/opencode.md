# Building with Telnyx inference (OpenCode)

The repo carries [`.opencode/opencode.json`](../.opencode/opencode.json) (and `tui.json`) with
the `@telnyx/opencode` plugin, so OpenCode in this folder uses Telnyx-hosted models.
[AGENTS.md](../AGENTS.md) tells any coding agent how to build and test the repo.

## Setup

```bash
opencode plugin @telnyx/opencode                                  # already done: writes .opencode/*.json
opencode auth login --provider telnyx --method "API Key"          # stores the key in OpenCode's auth.json
```

Here the key never goes into OpenCode's own store: the plugin also reads `TELNYX_API_KEY`
from the environment, so it comes from the secret manager for each run:

```bash
bws run -- opencode models telnyx
bws run -- opencode run --model 'telnyx/zai-org/GLM-5.2' 'Say hello in one sentence.'
```

Models the plugin enabled on 2026-12-11 (OpenCode 1.19.6, plugin 0.1.6):
`telnyx/moonshotai/Kimi-K2.6`, `telnyx/zai-org/GLM-5.2`, `telnyx/MiniMaxAI/MiniMax-M3-MXFP8`.
Run `/telnyx` in the TUI to enable more.

One thing that didn't work the first time: OpenCode refused to start with
`Database is not empty and has no session table`. An `opencode.db` left by an older version
was in `~/.local/share/opencode/`; moving it aside fixed it.

## A real change, made with a Telnyx-hosted model

After the first run on the iPhone, a loose copy of `run_iphone.py` failed with a bare
`ModuleNotFoundError` (docs/dev-log.md, entry 11). This prompt went to OpenCode as is:

```text
In device/coldchain/provision.py, the IPHONE_RUNNER template (written into the iPhone bundle as
run_iphone.py) does `from coldchain.ios import run`. On a real iPhone, Pythonista ran a loose copy
of run_iphone.py that had been imported on its own, outside its coldchain-iphone folder, and it
stopped with "ModuleNotFoundError: No module named 'coldchain'", which did not tell the user what
to do.

1. Change IPHONE_RUNNER so that, before importing, it checks that HERE/coldchain/__init__.py exists.
   If it does not, raise SystemExit with a short message saying this copy of run_iphone.py is
   outside its coldchain-iphone folder, and to open the run_iphone.py that sits inside the
   coldchain-iphone folder next to agent.json and the coldchain folder. Standard library only.
2. Add one test to device/tests/test_ios.py: write provision.IPHONE_RUNNER alone into an empty
   tmp_path folder, run it with sys.executable in a subprocess, and assert a non-zero exit code
   and that stderr mentions "coldchain-iphone".
3. Run: cd device && uv run pytest -q tests/test_ios.py && uv run ruff check . && uv run ruff format --check .
   and fix anything that fails. Change nothing else.
```

| Model | Result |
|---|---|
| `telnyx/moonshotai/Kimi-K2.6` | Nothing: no tool call and no text before the 15-minute timeout. A one-line prompt on the same model answered within seconds |
| `telnyx/zai-org/GLM-5.2` | Read `provision.py`, `test_ios.py` and `pyproject.toml`; edited the runner template and added the test; ran pytest (18 passed) and both ruff checks; reported a two-file diff |

The diff was reviewed and kept as is: the check before any `sys.path` change, the message,
and the subprocess test (`test_the_iphone_runner_run_from_outside_its_folder_says_what_to_open`).
The runner template was later generalised to the benchmark runner as well, by hand.
