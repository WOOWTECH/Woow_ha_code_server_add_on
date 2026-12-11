# Reset stop path on the built image

Verification for the 0.1.22 reset change: does a start that the reset check
stops really leave code-server down, and does it delete nothing? The
`stop-path` job in `.github/workflows/build.yml` (pull requests only, not a
required check) runs this run's amd64 image, the one Build (amd64) saved for
the upgrade test, under the Woow_HA_App_Store mock Supervisor. `stop_path.py`
imports the Store's `.addon-sync/upgrade_runtime.py` at a pinned commit and
uses its `UpgradeTestEnv`, so the network, the mock, the data directories, the
options and the `docker run` arguments are the upgrade test's own. The argv is
captured from `UpgradeTestEnv.start()`, not rewritten; only S3 adds one `-e`.

| scenario | before the start | expected |
|---|---|---|
| S0 control | no receipt, `reset_pi_state: false` | starts as the upgrade test judges it (watchdog `/healthz`, then 60 s up); if not, the environment is broken and no other scenario runs |
| S1 | `/data/.woow-reset-pi-state` present | the helper's receipt message and init-woow's stop line are logged, `init-woow: done` is not; code-server never starts; the container exits |
| S2 | `reset_pi_state: true` in `/data/options.json` and the mock | the same, with the helper's option message |
| S3 | `/data/not-a-dir` is a regular file, `WOOW_RESET_RECEIPT=/data/not-a-dir/receipt` | the same, with the receipt message for that path (the lookup fails with ENOTDIR) |
| S1b | as S1, plus pre-seeded `/data/pi-agent` and `/data/claude` | the same stop as S1, and the pre-seeded data is exactly as it was |
| S2b | as S2, plus the same pre-seeded data | the same stop as S2, and the pre-seeded data is exactly as it was (with the option on and no receipt, 0.1.21 deleted both trees) |

S3 uses the helper's own override: a symlink at the default receipt path is
simply present (the helper uses `lstat`), and an unsearchable `/data` does not
stop root with `CAP_DAC_OVERRIDE`, so a lookup error needs another path.

S1b and S2b write a few files and directories with known content and modes
under `/data/pi-agent` (`auth.json`, `settings.json`, `sessions/`, `claude/`)
and `/data/claude` (`settings.json`, `projects/`, an empty `todos/`) before the
start; the content is synthetic. Right before `docker run`, and again after
the container stops, the mock's container lists both trees as root (every
entry at any depth: type, inode, mode, owner, size, `mtime_ns`, the sha256 of
each file). The first listing must show exactly the seed (otherwise INVALID);
the two listings must be identical. Both are kept in the evidence
(`preseed-manifests.json`).

Each scenario gets a fresh data root. The stop scenarios are watched from
`docker run` until the container exits, or for a window of three times S0's
cold start plus 60 s (180-600 s). The watchdog is probed from the mock about
once a second, and `s6-rc -a list` is polled while the container runs. Every
docker command the driver runs itself has its own time limit.

Verdicts (`verdict.py`; log lines are matched whole against the strings in
`init-woow` and `woow-reset-pi-state`, and the run fails if the source no
longer contains them):

- **CONFIRMED**: stopped as documented. The messages are logged, there is no
  `done` line, no watchdog answer and no code-server marker that S0 showed. No
  dependent of init-woow (init-code-server, init-user, code-server,
  woow-connectors) started, none of the paths written after the first check
  exists, the receipt is as it was, the pre-seeded data is as it was, and the
  container exited.
- **PARTIAL**: code-server stayed down and nothing was written after the stop
  point, but the container kept running for the whole window or a stop line
  (the reset message or init-woow's stop line) is missing. Reported as a
  warning; the job stays green, so a green job alone is not a confirmation.
- **CONTRADICTED**: code-server stayed down, but the documented stop does not
  hold: a dependent of init-woow started (s6 does not start dependents of a
  failed oneshot), a path written only after the stop point exists, or
  something was written inside the pre-seeded data (an entry added, or one
  created and removed again). The job fails.
- **REFUTED**: the watchdog answered, code-server started, init-woow logged
  `done`, the receipt changed, or a pre-seeded file or directory was deleted
  or changed. The job fails.
- **INVALID / INCONCLUSIVE / ERROR**: the scenario did not test what it
  claims (setup differs, the stop path or the S3 override was not observed,
  the pre-seeded data was not listed completely, or the driver failed). The
  job fails; these are not product verdicts.

Exit codes of `stop_path.py run`: 0 confirmed or partial, 1 refuted or
contradicted, 2 harness problem (including an image that is not this run's
build, found before S0 runs), 3 environment broken (S0 failed). A self-check
step then fails if any scenario's evidence is missing or a verdict does not
follow from it. The evidence artifact `reset-stop-path-evidence-attempt-N`
holds, per scenario, the full add-on log, `docker inspect`, the data listing,
the mock's request log, the argv and, for S1b and S2b, both manifests.

This does not cover a real Supervisor (watchdog restarts, the HA UI state,
AppArmor, devices), a real HA, the aarch64 image, the image the Release
builds after the merge, or data left by a real 0.1.21 install (the seed only
follows its layout).

    python3 -m unittest discover -s tests/stop-path -p 'test_*.py'
