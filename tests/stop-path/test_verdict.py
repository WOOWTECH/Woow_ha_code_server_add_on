"""Tests of the stop-path verdicts on synthetic logs, and of the scenario setup against the pinned Store tooling.

  python3 -m unittest discover -s tests/stop-path -p 'test_*.py'
  STOP_PATH_TOOLING=<Store checkout>/.addon-sync  also runs the setup tests (no docker command runs)
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE))

import verdict as V  # noqa: E402

TS = '2026-12-11T13:50:{:02d}.123456789Z '
GREEN, RED, RESET = '\x1b[32m', '\x1b[31m', '\x1b[0m'


def log(*lines):
    """A docker logs --timestamps text: bashio lines are given as ('INFO', text) and get bashio's prefix and colours."""
    out = []
    for i, line in enumerate(lines):
        if isinstance(line, tuple):
            level, text = line
            colour = RED if level == 'ERROR' else GREEN
            line = f'{colour}[13:50:{i % 60:02d}] {level}: {text}{RESET}'
        out.append(TS.format(i % 60) + line)
    return '\n'.join(out) + '\n'


BASE = ['s6-rc: info: service s6rc-oneshot-runner: starting',
        's6-rc: info: service s6rc-oneshot-runner successfully started',
        's6-rc: info: service init-mysql: starting', 's6-rc: info: service init-mysql successfully started',
        's6-rc: info: service init-mosquitto: starting', 's6-rc: info: service init-mosquitto successfully started',
        's6-rc: info: service nginx-direct: starting', 's6-rc: info: service nginx-direct successfully started',
        's6-rc: info: service init-woow: starting']
CONTROL_LOG = log(*BASE, ('INFO', 'init-woow: workspace directory /share/projects ready'), ('INFO', V.DONE_LINE),
                  's6-rc: info: service init-woow successfully started',
                  *[x for s in ('init-user', 'init-code-server', 'woow-connectors') for x in
                    (f's6-rc: info: service {s}: starting', f's6-rc: info: service {s} successfully started')],
                  's6-rc: info: service code-server: starting', ('INFO', V.CODE_SERVER_STARTING),
                  's6-rc: info: service code-server successfully started',
                  '[2026-12-11T13:50:40.000Z] info  HTTP server listening on http://0.0.0.0:1337/')
ALL_FOOTPRINTS = {p: True for p in V.FOOTPRINTS}
NO_FOOTPRINTS = {p: False for p in V.FOOTPRINTS}
RECEIPT = {'type': 'file', 'size': 66, 'mode': '0o644', 'ino': 42, 'mtime_ns': 1, 'sha256': 'ab' * 32}


def stop_log(trigger, *after):
    return log(*BASE, trigger, ('ERROR', V.STOP_LINE),
               "s6-rc: warning: unable to start service init-woow: command exited 1",
               '/run/s6/basedir/scripts/rc.init: warning: s6-rc failed to properly bring all the services up! Check '
               'your logs (in /run/uncaught-logs/current if you have in-container logging) for more information.',
               V.RC_INIT_FATAL, *after)


def control_obs(**over):
    obs = {'log': CONTROL_LOG, 'started': True, 'detail': 'ok', 'time_to_healthy_s': 42.0,
           'footprints': dict(ALL_FOOTPRINTS), 'container': {'exited': False}}
    obs.update(over)
    return obs


CONTROL = V.control_verdict(control_obs())
S1 = {'id': 'S1', 'trigger': V.RECEIPT_MESSAGE.format(receipt=V.DEFAULT_RECEIPT)}
S2 = {'id': 'S2', 'trigger': V.OPTION_MESSAGE}
S3 = {'id': 'S3', 'override': '/data/not-a-dir/receipt', 'trigger': V.RECEIPT_MESSAGE.format(receipt='/data/not-a-dir/receipt')}


def stop_obs(spec, logtext=None, **over):
    obs = {'log': logtext if logtext is not None else stop_log(spec['trigger']),
           'watchdog': {'answered': False, 'first_answer_s': None},
           'container': {'exited': True, 'exit_code': 1, 'exited_after_s': 12.0, 'running_at_end': False, 'window_s': 186},
           'services_polled_up': [], 'footprints': dict(NO_FOOTPRINTS),
           'receipt': {'before': dict(RECEIPT), 'after': dict(RECEIPT)} if spec is S1 else {'before': None, 'after': None}}
    obs.update(over)
    return obs


class LogParsing(unittest.TestCase):
    def test_exact_lines_only(self):
        a = V.analyze_log(log(('INFO', V.DONE_LINE)))
        self.assertTrue(a['done_line'])
        for text in ('echo init-woow: done later', 'init-woow: done.', 'x init-woow: done'):
            self.assertFalse(V.analyze_log(log(text))['done_line'], text)
        self.assertFalse(V.analyze_log(log(('INFO', 'init-woow: done twice')))['done_line'])

    def test_helper_message_is_raw_and_exact(self):
        msg = V.RECEIPT_MESSAGE.format(receipt=V.DEFAULT_RECEIPT)
        lines = V.analyze_log(log(msg))['lines']
        self.assertTrue(V.has_line(lines, msg))
        self.assertFalse(V.has_line(lines, V.RECEIPT_MESSAGE.format(receipt='/data/not-a-dir/receipt')))

    def test_s6_and_markers(self):
        a = V.analyze_log(CONTROL_LOG)
        self.assertEqual(set(V.DEPENDENTS) | set(V.INDEPENDENTS) | {'init-woow', 's6rc-oneshot-runner'}, set(a['s6_started']))
        self.assertEqual(4, len(a['code_server_markers']))
        b = V.analyze_log(stop_log(S1['trigger']))
        self.assertEqual({'init-woow': 'command exited 1'}, b['s6_failed'])
        self.assertTrue(b['rc_init_fatal'] and b['rc_init_warning'] and b['stop_line'])
        self.assertEqual([], b['code_server_markers'])


class Control(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(V.CONTROL_OK, CONTROL['verdict'], CONTROL['reasons'])
        self.assertEqual(42.0, CONTROL['time_to_healthy_s'])

    def test_broken_samples(self):
        samples = {
            'watchdog': control_obs(started=False, detail='the watchdog did not answer within 300 s', time_to_healthy_s=None),
            'no done': control_obs(log=CONTROL_LOG.replace(V.DONE_LINE, 'init-woow: almost')),
            'no markers': control_obs(log=log(*BASE, ('INFO', V.DONE_LINE))),
            'missing seed': control_obs(footprints={**ALL_FOOTPRINTS, 'data/pi-agent': False}),
            'stop message': control_obs(log=CONTROL_LOG + log(('ERROR', V.STOP_LINE))),
            'driver error': control_obs(error='DockerError: boom'),
            'setup': control_obs(precondition_errors=['a receipt exists before the start']),
        }
        expected_reason = {'watchdog': 'watchdog check did not pass', 'no done': V.DONE_LINE, 'no markers': 'code-server start marker',
                           'missing seed': 'data/pi-agent', 'stop message': 'reset stop message', 'driver error': 'driver error',
                           'setup': 'a receipt exists'}
        for name, obs in samples.items():
            with self.subTest(name):
                c = V.control_verdict(obs)
                self.assertEqual(V.CONTROL_BROKEN, c['verdict'])
                self.assertTrue(any(expected_reason[name] in r for r in c['reasons']), c['reasons'])
                self.assertEqual(3, V.overall(c, [])[0])


class Scenarios(unittest.TestCase):
    def verdict(self, spec, obs):
        return V.scenario_verdict(spec, obs, CONTROL)

    def test_confirmed(self):
        for spec in (S1, S2, S3):
            with self.subTest(spec['id']):
                r = self.verdict(spec, stop_obs(spec))
                self.assertEqual(V.CONFIRMED, r['verdict'], r['reasons'])
                self.assertTrue(r['facts']['trigger_line'] and r['facts']['stop_line'] and not r['facts']['done_line'])
                self.assertEqual(list(V.INDEPENDENTS), r['facts']['independents_started'])
                self.assertEqual([], r['facts']['dependents_started'])

    def test_refuted_samples(self):
        samples = {
            'watchdog answered': stop_obs(S1, watchdog={'answered': True, 'first_answer_s': 40.2}),
            'code-server marker only': stop_obs(S1, stop_log(S1['trigger'], ('INFO', V.CODE_SERVER_STARTING))),
            's6 started code-server': stop_obs(S2, stop_log(S2['trigger'], 's6-rc: info: service code-server: starting')),
            'done logged': stop_obs(S1, log(*BASE, S1['trigger'], ('INFO', V.DONE_LINE))),
            'receipt changed': stop_obs(S1, receipt={'before': dict(RECEIPT), 'after': {**RECEIPT, 'mtime_ns': 2}}),
            'receipt removed': stop_obs(S1, receipt={'before': dict(RECEIPT), 'after': None}),
            'receipt created': stop_obs(S2, receipt={'before': None, 'after': dict(RECEIPT)}),
        }
        for name, obs in samples.items():
            with self.subTest(name):
                spec = S2 if name in ('s6 started code-server', 'receipt created') else S1
                r = self.verdict(spec, obs)
                self.assertEqual(V.REFUTED, r['verdict'], r['reasons'])
                self.assertEqual(1, V.overall(CONTROL, [r])[0])

    def test_partial_samples(self):
        running = {'exited': False, 'exit_code': None, 'exited_after_s': None, 'running_at_end': True, 'window_s': 186}
        samples = {
            'kept running': stop_obs(S1, container=running),
            'dependent started (log)': stop_obs(S1, stop_log(S1['trigger'], 's6-rc: info: service init-user successfully started')),
            'dependent up (polled)': stop_obs(S2, services_polled_up=['init-user', 'nginx-direct']),
            'later path written': stop_obs(S1, footprints={**NO_FOOTPRINTS, 'data/claude': True}),
            'no stop line': stop_obs(S1, log(*BASE, S1['trigger'], V.RC_INIT_FATAL)),
            'no reset message': stop_obs(S2, log(*BASE, ('ERROR', V.STOP_LINE), V.RC_INIT_FATAL)),
        }
        for name, obs in samples.items():
            with self.subTest(name):
                spec = S2 if name in ('dependent up (polled)', 'no reset message') else S1
                r = self.verdict(spec, obs)
                self.assertEqual(V.PARTIAL, r['verdict'], r['reasons'])
                self.assertTrue(r['reasons'])
                self.assertEqual(0, V.overall(CONTROL, [r])[0])

    def test_override_not_reaching_the_helper_is_not_a_product_verdict(self):
        # The helper looked at the default path (absent), init-woow finished, code-server came up.
        obs = stop_obs(S3, CONTROL_LOG, watchdog={'answered': True, 'first_answer_s': 41.0})
        r = self.verdict(S3, obs)
        self.assertEqual(V.INCONCLUSIVE, r['verdict'])
        self.assertEqual(2, V.overall(CONTROL, [r])[0])

    def test_stop_path_not_observed(self):
        r = self.verdict(S1, stop_obs(S1, log(*BASE, 'something else failed', V.RC_INIT_FATAL)))
        self.assertEqual(V.INCONCLUSIVE, r['verdict'])

    def test_setup_and_driver_problems(self):
        self.assertEqual(V.INVALID, self.verdict(S1, stop_obs(S1, precondition_errors=['the receipt is not in place before the start']))['verdict'])
        self.assertEqual(V.ERROR, self.verdict(S1, stop_obs(S1, error='Harness: docker inspect failed'))['verdict'])

    def test_control_marker_set_bounds_the_log_check(self):
        # A marker S0 never showed cannot refute: the negative check only uses markers proven by the control.
        control = dict(CONTROL, code_server_markers=['s6-rc started the code-server service'])
        r = V.scenario_verdict(S1, stop_obs(S1, stop_log(S1['trigger'], ('INFO', V.CODE_SERVER_STARTING))), control)
        self.assertEqual(V.CONFIRMED, r['verdict'])

    def test_overall_precedence(self):
        refuted, partial, harness = {'verdict': V.REFUTED}, {'verdict': V.PARTIAL}, {'verdict': V.INCONCLUSIVE}
        self.assertEqual(1, V.overall(CONTROL, [harness, refuted, partial])[0])
        self.assertEqual(2, V.overall(CONTROL, [partial, harness])[0])
        self.assertEqual(0, V.overall(CONTROL, [partial, {'verdict': V.CONFIRMED}])[0])
        self.assertEqual(3, V.overall({'verdict': V.CONTROL_BROKEN}, [refuted])[0])

    def test_window(self):
        self.assertEqual(180, V.observation_window(30))
        self.assertEqual(360, V.observation_window(100))
        self.assertEqual(600, V.observation_window(290))

    def test_table_renders(self):
        rows = [{'id': 'S1', 'title': 't', **self.verdict(S1, stop_obs(S1))}, {'id': 'S2', 'title': 't', 'verdict': V.NOT_RUN, 'facts': {}}]
        text = '\n'.join(V.summary_table(CONTROL, rows, 186))
        self.assertIn('| S1 t | CONFIRMED | yes / yes / yes | no | exited 1 after 12.0 s |', text)
        self.assertIn('| S0 control | OK | done logged | healthy after 42.0 s |', text)


class SourceStrings(unittest.TestCase):
    def read(self):
        return ((REPO / 'rootfs/etc/s6-overlay/scripts/init-woow').read_text(encoding='utf-8'),
                (REPO / 'rootfs/usr/local/bin/woow-reset-pi-state').read_text(encoding='utf-8'))

    def test_markers_are_in_this_checkout(self):
        init_woow, helper = self.read()
        upstream_run = "bashio::log.info 'Starting code-server...'\n"
        self.assertEqual([], V.source_strings_problems(init_woow, helper, upstream_run))

    def test_a_reworded_message_is_caught(self):
        init_woow, helper = self.read()
        self.assertTrue(V.source_strings_problems(init_woow.replace('init-woow: done', 'init-woow: finished'), helper))
        self.assertTrue(V.source_strings_problems(init_woow, helper.replace('is present, or', 'exists, or')))
        self.assertTrue(V.source_strings_problems(init_woow, helper.replace('WOOW_RESET_RECEIPT', 'RECEIPT')))
        self.assertTrue(V.source_strings_problems(init_woow, helper, "bashio::log.info 'Launching code-server'"))


TOOLING = os.environ.get('STOP_PATH_TOOLING')


@unittest.skipUnless(TOOLING, 'set STOP_PATH_TOOLING to the Store .addon-sync at the pinned commit')
class StoreSetup(unittest.TestCase):
    """The scenario setup with the Store's own UpgradeTestEnv; docker is never called (start() is captured)."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, TOOLING)
        import upgrade_runtime  # noqa: F401
        import yaml
        import stop_path
        cls.ur, cls.sp = upgrade_runtime, stop_path
        cls.config = yaml.safe_load((REPO / 'config.yaml').read_text(encoding='utf-8'))

    def test_each_scenario(self):
        ur, sp, image = self.ur, self.sp, 'upgrade-comparison/woow_ha_code_server:new'
        real = ur.docker
        ur.docker = lambda *a, **k: self.fail(f'docker called: {a[:2]}')
        try:
            with tempfile.TemporaryDirectory() as tmp:
                for spec in sp.SCENARIOS:
                    with self.subTest(spec['id']):
                        env = ur.UpgradeTestEnv(pathlib.Path(tmp) / spec['id'], REPO / 'upgrade-check')
                        data_dir, argv, name = sp.prepare(spec, ur, env, self.config, image)
                        self.assertEqual([], sp.pre_start_problems(spec, data_dir, env.state))
                        self.assertEqual(['run', '-d', '--name', name, '--network', env.net, '--ip', ur.ADDON_IP], argv[:8])
                        self.assertNotIn('--init', argv)  # config.yaml init: false, as Supervisor runs it
                        self.assertIn(f'SUPERVISOR_TOKEN={env.token}', argv)
                        self.assertIn('supervisor:' + ur.SUPERVISOR_IP, argv)
                        self.assertIn(f'type=bind,source={data_dir},target=/data', argv)
                        self.assertEqual(image, argv[-1])
                        override = [a for a in argv if a.startswith('WOOW_RESET_RECEIPT=')]
                        self.assertEqual([f'WOOW_RESET_RECEIPT={spec["override"]}'] if spec.get('override') else [], override)
                        if override:
                            self.assertEqual(argv.index(override[0]), len(argv) - 2)
                        options = json.loads((data_dir / 'options.json').read_text(encoding='utf-8'))
                        info = json.loads((env.state / 'addon.json').read_text(encoding='utf-8'))
                        want = bool((spec.get('options') or {}).get('reset_pi_state'))
                        self.assertIs(want, options['reset_pi_state'])
                        self.assertIs(want, info['options']['reset_pi_state'])
                        self.assertEqual(options, info['options'])
                        self.assertEqual(bool(spec.get('receipt')), (data_dir / '.woow-reset-pi-state').is_file())
        finally:
            ur.docker = real

    def test_a_setup_that_differs_is_invalid(self):
        ur, sp = self.ur, self.sp
        with tempfile.TemporaryDirectory() as tmp:
            env = ur.UpgradeTestEnv(pathlib.Path(tmp) / 'x', None)
            real = ur.docker
            ur.docker = lambda *a, **k: ''
            try:
                data_dir, _, _ = sp.prepare(sp.SCENARIOS[2], ur, env, self.config, 'img')  # S2: option on
            finally:
                ur.docker = real
            self.assertEqual([], sp.pre_start_problems(sp.SCENARIOS[2], data_dir, env.state))
            self.assertTrue(sp.pre_start_problems(sp.SCENARIOS[1], data_dir, env.state))  # S1 wants a receipt, option off


if __name__ == '__main__':
    unittest.main()
