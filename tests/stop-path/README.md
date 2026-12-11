# Reset stop path on the built image

Verification for the 0.1.22 reset change: does a start that the reset check
stops really leave code-server down? The `stop-path` job in
`.github/workflows/build.yml` (pull requests only, not a required check) runs
this run's amd64 image, the one Build (amd64) saved for the upgrade test,
under the Woow_HA_App_Store mock Supervisor. `stop_path.py` imports the
Store's `.addon-sync/upgrade_runtime.py` at a pinned commit and uses its
`UpgradeTestEnv`, so the network, the mock, the data directories, the options
and the `docker run` arguments are the upgrade test's own. The argv is captured
from `UpgradeTestEnv.start()`, not rewritten; only S3 adds one `-e`.

| scenario | before the start | expected |
|---|---|---|
| S0 control | no receipt, `reset_pi_state: false` | starts as the upgrade test judges it (watchdog `/healthz`, then 60 s up); if not, the environment is broken and S1-S3 do not run |
| S1 | `/data/.woow-reset-pi-state` present | the helper's receipt message and init-woow's stop line are logged, `init-woow: done` is not; code-server never starts; the container exits |
| S2 | `reset_pi_state: true` in `/data/options.json` and the mock | the same, with the helper's option message |
| S3 | `/data/not-a-dir` is a regular file, `WOOW_RESET_RECEIPT=/data/not-a-dir/receipt` | the same, with the receipt message for that path (the lookup fails with ENOTDIR) |

S3 uses the helper's own override: a symlink at the default receipt path is
simply present (the helper uses `lstat`), and an unsearchable `/data` does not
stop root with `CAP_DAC_OVERRIDE`, so a lookup error needs another path.

Each scenario gets a fresh data root. S1-S3 are watched from `docker run`
until the container exits, or for a window of three times S0's cold start
plus 60 s (180-600 s). The watchdog is probed from the mock about once a
second, and `s6-rc -a list` is polled while the container runs.

Verdicts (`verdict.py`; log lines are matched whole against the strings in
`init-woow` and `woow-reset-pi-state`, and the run fails if the source no
longer contains them):

- **CONFIRMED**: stopped as documented. The messages are logged, there is no
  `done` line, no watchdog answer and no code-server marker that S0 showed. No
  dependent of init-woow (init-code-server, init-user, code-server,
  woow-connectors) started, none of the paths written after the first check
  exists, the receipt is as it was, and the container exited.
- **PARTIAL**: code-server stayed down, but the container kept running, a
  dependent started, a later path was written or a stop line is missing.
  Reported as a warning, not a failure.
- **REFUTED**: the watchdog answered, code-server started, init-woow logged
  `done`, or the receipt changed. The job fails.
- **INVALID / INCONCLUSIVE / ERROR**: the scenario did not test what it
  claims (setup differs, the stop path or the S3 override was not observed,
  or the driver failed). The job fails; these are not product verdicts.

Exit codes of `stop_path.py run`: 0 confirmed or partial, 1 refuted, 2 harness
problem, 3 environment broken. A self-check step then fails if any scenario's
evidence is missing or a verdict does not follow from it. The evidence
artifact `reset-stop-path-evidence-attempt-N` holds, per scenario, the full
add-on log, `docker inspect`, the data listing, the mock's request log and the
argv.

This does not cover a real Supervisor (watchdog restarts, the HA UI state,
AppArmor, devices), a real HA, the aarch64 image, or the image the Release
builds after the merge.

    python3 -m unittest discover -s tests/stop-path -p 'test_*.py'
