"""Tests of the driver's glue: run_scenario and run_upgrade_scenario of stop_path.py, with the Store's UpgradeTestEnv
at the pinned commit and a fake docker (fake_docker.py) first on PATH. No container runs and the real docker is never
called (an unknown command makes the fake fail).

The verdict tests in test_verdict.py take the manifests as given. These pin where the driver takes them: the last
step before docker run and after the stop, so that a driver which lists too late, or reuses the first listing as
the second ("the after listing equals a copy of the before listing"), fails here.

  STOP_PATH_TOOLING=<Store checkout>/.addon-sync python3 -m unittest discover -s tests/stop-path -p 'test_*.py'
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import pathlib
import shlex
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE))

import fake_docker as FD  # noqa: E402
import stop_path as SP  # noqa: E402
import verdict as V  # noqa: E402

TOOLING = os.environ.get('STOP_PATH_TOOLING')
NEW_REF, REV = 'upgrade-comparison/woow_ha_code_server:new', '0123456789abcdef0123456789abcdef01234567'
OLD_REF = 'ghcr.io/woowtech/woow-ha-code-server-amd64@sha256:' + '5' * 64
OLD_REV = '1' * 40
# Short limits for the fake (the job uses the add-on's own: 300 s to answer, 60 s up).
SETTINGS = {'startup_timeout': 30, 'stable_seconds': 1}
WINDOW = 10


@contextlib.contextmanager
def fake_docker(mode=''):
    """A temporary directory with the fake docker first on PATH (and its state, the work and evidence dirs)."""
    tmp = pathlib.Path(tempfile.mkdtemp())
    try:
        (tmp / 'bin').mkdir()
        docker = tmp / 'bin/docker'
        docker.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -S {shlex.quote(str(HERE / "fake_docker.py"))} "$@"\n')
        docker.chmod(0o755)
        env = {'PATH': f'{tmp / "bin"}{os.pathsep}{os.environ.get("PATH", "")}', 'FAKE_DOCKER_STATE': str(tmp / 'docker-state'),
               'FAKE_DOCKER_MODE': mode, 'FAKE_ROOTFS': str(REPO / 'rootfs'), 'FAKE_OLD_ROOTFS': str(REPO / 'rootfs'),
               'FAKE_REVISION': REV, 'FAKE_OLD_REVISION': OLD_REV, 'FAKE_OLD_IMAGE': OLD_REF}
        with mock.patch.dict(os.environ, env):
            yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@contextlib.contextmanager
def listing_reused(from_call):
    """The mutation a driver review found surviving: from the `from_call`-th manifest on, the driver gets a copy of
    the previous listing instead of a new one."""
    real, seen = SP.manifest, []

    def manifest(env, roots=V.PRESEED_ROOTS):
        seen.append(copy.deepcopy(seen[-1]) if len(seen) + 1 >= from_call else real(env, roots))
        return seen[-1]
    with mock.patch.object(SP, 'manifest', manifest):
        yield


def spec_of(scenario_id):
    return next(s for s in SP.SCENARIOS + SP.UPGRADE_SCENARIOS if s['id'] == scenario_id)


@unittest.skipUnless(TOOLING, 'set STOP_PATH_TOOLING to the Store .addon-sync at the pinned commit')
class Glue(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, TOOLING)
        import upgrade_check
        import upgrade_runtime
        import yaml
        cls.ur, cls.uc = upgrade_runtime, upgrade_check
        cls.config = yaml.safe_load((REPO / 'config.yaml').read_text(encoding='utf-8'))
        cls.old_config = {**cls.config, 'version': SP.OLD_VERSION}
        with fake_docker() as tmp:
            cls.control_obs = SP.run_scenario(SP.SCENARIOS[0], cls.ur, cls.uc, cls.config, SETTINGS, None, FD.NEW_IMAGE_ID,
                                              NEW_REF, tmp / 'work', tmp / 'evidence/S0')
        cls.control = V.control_verdict(cls.control_obs)

    def run_s(self, scenario_id, mode=''):
        spec = spec_of(scenario_id)
        with fake_docker(mode) as tmp:
            obs = SP.run_scenario(spec, self.ur, self.uc, self.config, SETTINGS, None, FD.NEW_IMAGE_ID, NEW_REF, tmp / 'work',
                                  tmp / 'evidence' / scenario_id, WINDOW)
        return obs, V.scenario_verdict(spec, obs, self.control)

    def run_u(self, scenario_id, mode='', evidence=None):
        spec = spec_of(scenario_id)
        old = {'image': OLD_REF, 'image_id': FD.OLD_IMAGE_ID, 'config': self.old_config}
        new = {'image': NEW_REF, 'image_id': FD.NEW_IMAGE_ID, 'config': self.config}
        with fake_docker(mode) as tmp:
            obs = SP.run_upgrade_scenario(spec, self.ur, self.uc, old, new, SETTINGS, None, tmp / 'work',
                                          (evidence or tmp / 'evidence') / scenario_id, WINDOW)
        return obs, V.upgrade_verdict(spec, obs, self.control, SP.SEED_DIRS, SP.UPGRADE_SEED_FILES)

    def assertBracketed(self, before, after, container):
        """before was finished before the container started, after was begun after it finished."""
        t = lambda x: V.rfc3339_ns(x)
        self.assertLess(t(before['taken_until']), t(container['started_at']))
        self.assertLess(t(container['started_at']), t(container['finished_at']))
        self.assertLess(t(container['finished_at']), t(after['taken_at']))

    def test_the_released_image_check(self):
        with fake_docker() as tmp:
            checked = SP.check_old_image(OLD_REF, REPO, OLD_REV, self.old_config)
            self.assertEqual([], checked['problems'])
            self.assertEqual(FD.OLD_IMAGE_ID, checked['id'])
            self.assertEqual([], SP.check_old_image(OLD_REF, REPO, OLD_REV, self.old_config)['problems'])
            wrong = SP.check_old_image(OLD_REF, REPO, '2' * 40, {**self.config})['problems']
            self.assertTrue(any('not the released commit' in p for p in wrong), wrong)
            self.assertTrue(any('config.yaml says version' in p for p in wrong), wrong)
            # By tag, not by digest: the image could change under the same name.
            with mock.patch.dict(os.environ, {'FAKE_OLD_IMAGE': OLD_REF.split('@')[0] + ':0.1.21'}):
                tagged = SP.check_old_image(OLD_REF.split('@')[0] + ':0.1.21', REPO, OLD_REV, self.old_config)['problems']
            self.assertTrue(any('is not pinned by a digest' in p for p in tagged), tagged)
            # Its reset files are not the released ones.
            other = tmp / 'other'
            shutil.copytree(REPO / 'rootfs/usr/local/bin', other / 'rootfs/usr/local/bin')
            shutil.copytree(REPO / 'rootfs/etc/s6-overlay/scripts', other / 'rootfs/etc/s6-overlay/scripts')
            (other / 'rootfs/usr/local/bin/woow-reset-pi-state').write_text('#!/bin/sh\nexit 0\n')
            changed = SP.check_old_image(OLD_REF, other, OLD_REV, self.old_config)['problems']
            self.assertTrue(any('woow-reset-pi-state in the image' in p for p in changed), changed)

    # --- the stop scenarios ---------------------------------------------------
    def test_the_control_runs_through_the_glue(self):
        self.assertEqual(V.CONTROL_OK, self.control['verdict'], self.control['reasons'])
        self.assertIsNotNone(self.control['time_to_healthy_s'])

    def test_preseeded_stops_are_confirmed_and_the_manifests_bracket_the_run(self):
        for scenario_id in ('S1b', 'S2b'):
            with self.subTest(scenario_id):
                obs, r = self.run_s(scenario_id)
                self.assertEqual(V.CONFIRMED, r['verdict'], r['reasons'])
                self.assertEqual(len(SP.SEED_DIRS) + len(SP.SEED_FILES), r['facts']['preseed']['entries_after'])
                self.assertBracketed(obs['preseed']['before'], obs['preseed']['after'], obs['container'])
                for e in obs['preseed']['after']['entries'].values():
                    self.assertTrue({'nlink', 'ctime_ns', 'gid'} <= set(e), e)

    def test_a_deletion_during_the_stop_is_refuted(self):
        obs, r = self.run_s('S2b', 'new-deletes')
        self.assertEqual(V.REFUTED, r['verdict'], r['reasons'])
        self.assertIn('pre-seeded data deleted: data/pi-agent/auth.json', r['reasons'])

    def test_a_metadata_only_write_is_contradicted(self):
        # chmod to the mode it already has: only the ctime shows it (the reviewers' `chmod 700 /data/pi-agent` case).
        obs, r = self.run_s('S1b', 'new-touches')
        self.assertEqual(V.CONTRADICTED, r['verdict'], r['reasons'])
        self.assertEqual(['data/pi-agent'], r['facts']['preseed']['touched'])

    def test_a_reused_listing_is_never_a_comparison(self):
        # The mutation that survived before: the after listing is a copy of the before listing. The deletion would
        # be hidden (CONFIRMED); the manifests' own times now show the copy was taken before the start.
        with listing_reused(from_call=2):
            obs, r = self.run_s('S2b', 'new-deletes')
        self.assertEqual(V.INCONCLUSIVE, r['verdict'], r['reasons'])
        self.assertFalse(r['facts']['preseed']['compared'])
        self.assertTrue(any('not after the container finished' in x for x in r['reasons']), r['reasons'])

    # --- the upgrade scenarios ------------------------------------------------
    def test_u1_the_update_procedure(self):
        obs, r = self.run_u('U1')
        self.assertEqual(V.CONFIRMED, r['verdict'], r['reasons'])
        o, n = r['facts']['old'], r['facts']['new']
        self.assertEqual([V.OLD_CLEARED_LINE], o['reset_lines'])
        self.assertIsNone(o['receipt'])
        self.assertEqual([], o['options_saves'])
        self.assertEqual([], o['seed_problems'])
        # A normal start gives a kept directory the skeleton's attributes: reported, not judged.
        self.assertIn('mode', o['seed_dir_changes']['data/pi-agent/sessions'])
        self.assertEqual(list(V.NORMAL_START_WRITES), o['normal_start_writes'])
        self.assertEqual(list(V.NORMAL_START_WRITES), n['normal_start_writes'])
        self.assertTrue(n['started'])
        m = obs['manifests']
        self.assertBracketed(m['before_old'], m['after_old'], obs['old']['container'])
        self.assertBracketed(m['after_old'], m['after_new'], obs['new']['container'])

    def test_u1_seed_needs_tuimode(self):
        # pi-seed's settings migration replaces a settings.json without "tuiMode" at every start: with the S1b/S2b seed
        # a normal start would change a pre-seeded file, which is not what U1 is about.
        with mock.patch.dict(SP.UPGRADE_SEED_FILES, {'data/pi-agent/settings.json': SP.SEED_FILES['data/pi-agent/settings.json']}):
            obs, r = self.run_u('U1')
        self.assertEqual(V.REFUTED, r['verdict'], r['reasons'])
        self.assertTrue(any(x.startswith('0.1.21: pre-seeded data/pi-agent/settings.json changed') for x in r['reasons']), r['reasons'])

    def test_u1_when_0121_keeps_its_receipt(self):
        obs, r = self.run_u('U1', 'old-keeps-receipt')
        self.assertEqual(V.REFUTED, r['verdict'], r['reasons'])
        self.assertIn('0.1.21 did not remove the receipt with the option off', r['reasons'])
        self.assertTrue(any(x.startswith('0.1.22 did not start normally') for x in r['reasons']), r['reasons'])

    def test_u2_and_u2b_stuck(self):
        for scenario_id, trigger in (('U2', V.OPTION_MESSAGE), ('U2b', V.RECEIPT_MESSAGE.format(receipt=V.DEFAULT_RECEIPT))):
            with self.subTest(scenario_id):
                obs, r = self.run_u(scenario_id)
                self.assertEqual(V.CONFIRMED, r['verdict'], r['reasons'])
                o, n = r['facts']['old'], r['facts']['new']
                self.assertEqual([404], o['options_saves'])
                self.assertEqual([V.OLD_REVERT_FAILED_LINE], o['reset_lines'])
                self.assertRegex(o['receipt_content'], V.RECEIPT_021_FORMAT)
                self.assertEqual([], o['seed_survivors'])
                self.assertTrue(n['trigger_line'] and n['stop_line'] and n['exited'] and not n['done_line'])
                self.assertEqual('', n['receipt_change'])
                self.assertTrue(n['preseed']['compared'])
                self.assertEqual(spec_of(scenario_id)['trigger'], trigger)
                m = obs['manifests']
                self.assertBracketed(m['after_old'], m['after_new'], obs['new']['container'])
                self.assertEqual(m['after_old']['entries'], m['after_new']['entries'])
                # Each version's request log is its own run's: the rejected save is 0.1.21's.
                self.assertIn('POST /addons/self/options 404', obs['old']['requests'])
                self.assertNotIn('POST /addons/self/options 404', obs['new']['requests'])
                self.assertTrue(obs['new']['requests'])

    def test_u2_writes_during_the_stop(self):
        for mode, verdict, reason in (('new-deletes', V.REFUTED, 'data 0.1.21 left deleted: data/pi-agent/settings.json'),
                                      ('new-adds', V.CONTRADICTED, 'written inside the data 0.1.21 left: '
                                                                    'data/pi-agent/written-by-the-stop.txt'),
                                      ('new-touches-receipt', V.REFUTED, 'the receipt changed (mtime_ns)')):
            with self.subTest(mode):
                obs, r = self.run_u('U2', mode)
                self.assertEqual(verdict, r['verdict'], r['reasons'])
                self.assertIn(reason, r['reasons'])

    def test_u2_harness_doubts(self):
        for mode, words in (('old-keeps-seed', 'the positive control failed'),
                            ('old-save-accepted', 'options save was not rejected')):
            with self.subTest(mode):
                obs, r = self.run_u('U2b', mode)
                self.assertEqual(V.INCONCLUSIVE, r['verdict'], r['reasons'])
                self.assertTrue(any(words in x for x in r['reasons']), r['reasons'])

    def test_u2_a_reused_listing_is_never_a_comparison(self):
        # after_new (the third listing) a copy of after_old: the deletion during the stop would be hidden.
        with listing_reused(from_call=3):
            obs, r = self.run_u('U2', 'new-deletes')
        self.assertEqual(V.INCONCLUSIVE, r['verdict'], r['reasons'])
        self.assertTrue(any('not after the container finished' in x for x in r['reasons']), r['reasons'])

    def test_u1_a_reused_listing_is_never_a_comparison(self):
        with listing_reused(from_call=3):
            obs, r = self.run_u('U1')
        self.assertEqual(V.INCONCLUSIVE, r['verdict'], r['reasons'])

    def test_the_self_check_reads_the_upgrade_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            evidence = pathlib.Path(tmp) / 'evidence'
            (evidence / 'S0').mkdir(parents=True)
            SP.write_json(evidence / 'image.json', {'image': NEW_REF, 'problems': []})
            for name in SP.EVIDENCE_FILES[1:]:  # S0's own evidence files, as cmd_run leaves them
                (evidence / 'S0' / name).write_text('{}' if name.endswith('.json') else self.control_obs['log'], encoding='utf-8')
            SP.write_json(evidence / 'S0/result.json', SP.result_record(SP.SCENARIOS[0], self.control_obs, self.control))
            obs, r = self.run_u('U2', evidence=evidence)
            SP.write_json(evidence / 'U2/result.json', SP.result_record(spec_of('U2'), obs, r))
            row = {'id': 'U2', 'title': 't', 'upgrade': 'stuck', **r}
            with mock.patch.object(SP, 'SCENARIOS', SP.SCENARIOS[:1]), \
                    mock.patch.object(SP, 'UPGRADE_SCENARIOS', [spec_of('U2')]), \
                    mock.patch.dict(os.environ), contextlib.redirect_stdout(io.StringIO()) as out:
                os.environ.pop('GITHUB_STEP_SUMMARY', None)
                self.assertEqual(0, SP.finish(evidence, {'image': None}, self.control, [row], WINDOW))
                self.assertIn('**Upgrade from the released 0.1.21**', (evidence / 'summary.md').read_text(encoding='utf-8'))
                self.assertEqual(0, SP.cmd_selfcheck(mock.Mock(evidence=str(evidence))), out.getvalue())
                # Hide a deletion by making the last manifest a copy of the one before, in both files.
                record = json.loads((evidence / 'U2/result.json').read_text(encoding='utf-8'))
                record['observation']['manifests']['after_new'] = record['observation']['manifests']['after_old']
                SP.write_json(evidence / 'U2/result.json', record)
                SP.write_json(evidence / 'U2' / SP.UPGRADE_EVIDENCE, record['observation']['manifests'])
                self.assertEqual(1, SP.cmd_selfcheck(mock.Mock(evidence=str(evidence))))
                self.assertIn('U2: verdicts disagree (result.json CONFIRMED, summary CONFIRMED, recomputed INCONCLUSIVE)',
                              out.getvalue())


if __name__ == '__main__':
    unittest.main()
