"""Tests of the stop-path verdicts on synthetic logs, of the pre-seeded data manifests on real files, of the driver's
summary and per-call timeouts, and of the scenario setup against the pinned Store tooling.

  python3 -m unittest discover -s tests/stop-path -p 'test_*.py'
  STOP_PATH_TOOLING=<Store checkout>/.addon-sync  also runs the setup tests (no docker command runs)
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE))

import verdict as V  # noqa: E402
import stop_path as SP  # noqa: E402  (stdlib and verdict only; the Store's modules are imported by cmd_run)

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
S1B = {'id': 'S1b', 'trigger': V.RECEIPT_MESSAGE.format(receipt=V.DEFAULT_RECEIPT), 'preseed': True}
S2B = {'id': 'S2b', 'trigger': V.OPTION_MESSAGE, 'preseed': True}


def mentry(kind, ino, **over):
    e = {'type': kind, 'ino': ino, 'mode': '0o700' if kind == 'dir' else '0o600', 'uid': 1001, 'gid': 1001,
         'size': 4096 if kind == 'dir' else 60, 'mtime_ns': 1_700_000_000_000_000_000}
    if kind == 'file':
        e['sha256'] = f'{ino:064x}'
    e.update(over)
    return e


SEEDED = {'entries': {'data/pi-agent': mentry('dir', 10), 'data/pi-agent/auth.json': mentry('file', 11),
                      'data/pi-agent/sessions': mentry('dir', 12), 'data/pi-agent/sessions/s.jsonl': mentry('file', 13),
                      'data/claude': mentry('dir', 20), 'data/claude/settings.json': mentry('file', 21)},
          'errors': [], 'truncated': False, 'trees': list(V.PRESEED_ROOTS)}


def seeded(before=None, after=None, running=False):
    """An observation's 'preseed' (manifests as stop_path.py records them); unchanged unless given."""
    return {'roots': list(V.PRESEED_ROOTS), 'before': copy.deepcopy(SEEDED) if before is None else before,
            'after': copy.deepcopy(SEEDED) if after is None else after, 'after_while_running': running}


def edited(changes, **top):
    """SEEDED with `changes` ({path: entry, or None to remove it}) applied, and top-level keys (errors, truncated)."""
    m = copy.deepcopy(SEEDED)
    for path, e in changes.items():
        if e is None:
            m['entries'].pop(path, None)
        else:
            m['entries'][path] = e
    m.update(top)
    return m


def stop_obs(spec, logtext=None, **over):
    obs = {'log': logtext if logtext is not None else stop_log(spec['trigger']),
           'watchdog': {'answered': False, 'first_answer_s': None},
           'container': {'exited': True, 'exit_code': 1, 'exited_after_s': 12.0, 'running_at_end': False, 'window_s': 186},
           'services_polled_up': [], 'footprints': dict(NO_FOOTPRINTS),
           'receipt': ({'before': dict(RECEIPT), 'after': dict(RECEIPT)} if spec['id'] in ('S1', 'S1b')
                       else {'before': None, 'after': None})}
    if spec.get('preseed'):
        # The pre-seeded roots exist before the start, so the data listing finds them after the stop too.
        obs['footprints'].update({p: True for p in V.PRESEED_ROOTS})
        obs['preseed'] = seeded()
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
            # Only 'starting' for woow-connectors: S0 needs every dependent 'successfully started', or the
            # dependents check of the stop scenarios would rest on a dependent the control never brought up.
            'dependent not started': control_obs(log=CONTROL_LOG.replace(
                's6-rc: info: service woow-connectors successfully started\n', '')),
        }
        expected_reason = {'watchdog': 'watchdog check did not pass', 'no done': V.DONE_LINE, 'no markers': 'code-server start marker',
                           'missing seed': 'data/pi-agent', 'stop message': 'reset stop message', 'driver error': 'driver error',
                           'setup': 'a receipt exists',
                           'dependent not started': 's6-rc does not report these dependents started in the control log: woow-connectors'}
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
        for spec in (S1, S2, S3, S1B, S2B):
            with self.subTest(spec['id']):
                r = self.verdict(spec, stop_obs(spec))
                self.assertEqual(V.CONFIRMED, r['verdict'], r['reasons'])
                self.assertTrue(r['facts']['trigger_line'] and r['facts']['stop_line'] and not r['facts']['done_line'])
                self.assertEqual(list(V.INDEPENDENTS), r['facts']['independents_started'])
                self.assertEqual([], r['facts']['dependents_started'])
                # The pre-seeded roots exist after the stop, but they were there before: not later paths.
                self.assertEqual([], r['facts']['footprints_present'])
                if spec.get('preseed'):
                    self.assertTrue(r['facts']['preseed']['compared'])
                    self.assertEqual(len(SEEDED['entries']), r['facts']['preseed']['entries_before'])
                else:
                    self.assertIsNone(r['facts']['preseed'])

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

    def test_preseeded_data_deleted_or_changed_is_refuted(self):
        auth, pi = 'data/pi-agent/auth.json', 'data/pi-agent'
        gone = {p: None for p in SEEDED['entries'] if V.under(p, ('data/pi-agent',))}
        samples = {  # name: (after manifest, expected reason)
            'a file deleted': (edited({auth: None, pi: mentry('dir', 10, mtime_ns=2)}), f'pre-seeded data deleted: {auth}'),
            'a tree deleted (0.1.21 reset)': (edited(gone), 'pre-seeded data deleted: data/pi-agent, data/pi-agent/auth.json'),
            'content changed': (edited({auth: mentry('file', 11, sha256='f' * 64)}), f'{auth} (sha256)'),
            'file rewritten, same content': (edited({auth: mentry('file', 11, mtime_ns=2)}), f'{auth} (mtime_ns)'),
            'file replaced (new inode)': (edited({auth: mentry('file', 99)}), f'{auth} (ino, sha256)'),
            'directory replaced': (edited({pi: mentry('dir', 98)}), f'{pi} (ino)'),
            'directory re-moded': (edited({pi: mentry('dir', 10, mode='0o755')}), f'{pi} (mode)'),
            're-owned': (edited({auth: mentry('file', 11, uid=0, gid=0)}), f'{auth} (uid, gid)'),
            'file replaced by a symlink': (edited({auth: mentry('symlink', 11, target='/tmp/x')}), f'{auth} (type'),
        }
        for name, (after, reason) in samples.items():
            for spec in (S1B, S2B):
                with self.subTest(name, spec=spec['id']):
                    r = self.verdict(spec, stop_obs(spec, preseed=seeded(after=after)))
                    self.assertEqual(V.REFUTED, r['verdict'], r['reasons'])
                    self.assertTrue(any(reason in x for x in r['reasons']), r['reasons'])
                    self.assertEqual(1, V.overall(CONTROL, [r])[0])

    RUNNING = {'exited': False, 'exit_code': None, 'exited_after_s': None, 'running_at_end': True, 'window_s': 186}

    def test_partial_samples(self):
        samples = {  # name: (spec, observation)
            'kept running': (S1, stop_obs(S1, container=self.RUNNING)),
            'no stop line': (S1, stop_obs(S1, log(*BASE, S1['trigger'], V.RC_INIT_FATAL))),
            'no reset message': (S2, stop_obs(S2, log(*BASE, ('ERROR', V.STOP_LINE), V.RC_INIT_FATAL))),
            'pre-seeded, kept running': (S2B, stop_obs(S2B, container=self.RUNNING, preseed=seeded(running=True))),
        }
        for name, (spec, obs) in samples.items():
            with self.subTest(name):
                r = self.verdict(spec, obs)
                self.assertEqual(V.PARTIAL, r['verdict'], r['reasons'])
                self.assertTrue(r['reasons'])
                self.assertEqual(0, V.overall(CONTROL, [r])[0])
        r = self.verdict(S2B, samples['pre-seeded, kept running'][1])
        self.assertIn('the pre-seeded data was compared while the container still ran', r['reasons'])

    def test_contradicted_samples(self):
        # Code-server stayed down, but what the documented stop rules out happened: the job fails (exit 1).
        pi, added = 'data/pi-agent', 'data/pi-agent/skills'
        samples = {  # name: (spec, observation, expected dependents, expected reason)
            'dependent started (log)': (S1, stop_obs(S1, stop_log(S1['trigger'], 's6-rc: info: service init-user successfully started')),
                                        ['init-user'], 'dependents of init-woow started: init-user'),
            # Only s6's 'starting' line: a dependent that s6 began to start counts as started.
            'dependent only starting (log)': (S1, stop_obs(S1, stop_log(S1['trigger'], 's6-rc: info: service init-user: starting')),
                                              ['init-user'], 'dependents of init-woow started: init-user'),
            'dependent up (polled)': (S2, stop_obs(S2, services_polled_up=['init-user', 'nginx-direct']),
                                      ['init-user'], 'dependents of init-woow started: init-user'),
            'later path written': (S1, stop_obs(S1, footprints={**NO_FOOTPRINTS, 'data/claude': True}),
                                   [], 'written after the stop point: data/claude'),
            'later path next to pre-seeded data': (S2B, stop_obs(S2B, footprints={**NO_FOOTPRINTS, 'data/pi-agent': True,
                                                                                  'data/claude': True, 'data/git': True}),
                                                   [], 'written after the stop point: data/git'),
            'written inside pre-seeded data': (S2B, stop_obs(S2B, preseed=seeded(after=edited(
                {added: mentry('dir', 50), pi: mentry('dir', 10, mtime_ns=2)}))), [], f'written inside the pre-seeded data: {added}'),
            'pre-seeded directory written': (S1B, stop_obs(S1B, preseed=seeded(after=edited({pi: mentry('dir', 10, mtime_ns=2)}))),
                                             [], 'entries of pre-seeded directories changed (created and removed again): data/pi-agent'),
        }
        for name, (spec, obs, dependents, reason) in samples.items():
            with self.subTest(name):
                r = self.verdict(spec, obs)
                self.assertEqual(V.CONTRADICTED, r['verdict'], r['reasons'])
                self.assertEqual(dependents, r['facts']['dependents_started'])
                self.assertIn(reason, r['reasons'])
                self.assertEqual(1, V.overall(CONTROL, [r])[0])
        # A contradiction still shows the warnings: kept running as well.
        r = self.verdict(S1, stop_obs(S1, services_polled_up=['init-user'], container=self.RUNNING))
        self.assertEqual(V.CONTRADICTED, r['verdict'])
        self.assertTrue(any('kept running' in x for x in r['reasons']), r['reasons'])
        # A refutation also lists the contradictions.
        r = self.verdict(S2B, stop_obs(S2B, services_polled_up=['init-user'], preseed=seeded(after=edited({'data/claude/settings.json': None}))))
        self.assertEqual(V.REFUTED, r['verdict'])
        self.assertIn('dependents of init-woow started: init-user', r['reasons'])

    def test_preseeded_harness_verdicts(self):
        incomplete = {
            'no manifest after': None,
            'listing error': edited({}, errors=['data/claude: cannot list (errno 13)']),
            'unreadable file': edited({'data/claude/settings.json': mentry('file', 21, sha256=None)}),
            'cut short': edited({}, truncated=True),
            'lstat error': edited({'data/claude': {'type': 'error', 'errno': 5}}),
        }
        for name, after in incomplete.items():
            with self.subTest(name):
                obs = stop_obs(S2B)
                obs['preseed']['after'] = after
                r = self.verdict(S2B, obs)
                self.assertEqual(V.INCONCLUSIVE, r['verdict'], r['reasons'])
                self.assertFalse(r['facts']['preseed']['compared'])
                self.assertEqual(2, V.overall(CONTROL, [r])[0])
        # Without a manifest from before the start the scenario did not test what it claims.
        for before in (None, edited({}, errors=['data/pi-agent: cannot list (errno 13)'])):
            obs = stop_obs(S1B)
            obs['preseed']['before'] = before
            self.assertEqual(V.INVALID, self.verdict(S1B, obs)['verdict'])
        obs = stop_obs(S1B)
        del obs['preseed']
        self.assertEqual(V.INVALID, self.verdict(S1B, obs)['verdict'])
        # Other evidence that refutes the stop still decides when the after manifest is missing.
        obs = stop_obs(S2B, watchdog={'answered': True, 'first_answer_s': 9.0})
        obs['preseed']['after'] = None
        self.assertEqual(V.REFUTED, self.verdict(S2B, obs)['verdict'])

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
        contradicted = {'verdict': V.CONTRADICTED}
        self.assertEqual(1, V.overall(CONTROL, [harness, refuted, partial])[0])
        self.assertEqual(2, V.overall(CONTROL, [partial, harness])[0])
        self.assertEqual(0, V.overall(CONTROL, [partial, {'verdict': V.CONFIRMED}])[0])
        self.assertEqual(3, V.overall({'verdict': V.CONTROL_BROKEN}, [refuted])[0])
        self.assertEqual((1, 'CONTRADICTED'), (lambda o: (o[0], o[1].split(':')[0]))(V.overall(CONTROL, [harness, contradicted, partial])))
        self.assertEqual((1, 'REFUTED'), (lambda o: (o[0], o[1].split(':')[0]))(V.overall(CONTROL, [contradicted, refuted])))
        self.assertEqual(3, V.overall({'verdict': V.CONTROL_BROKEN}, [contradicted])[0])

    def test_window(self):
        self.assertEqual(180, V.observation_window(30))
        self.assertEqual(360, V.observation_window(100))
        self.assertEqual(600, V.observation_window(290))

    def test_table_renders(self):
        deleted = seeded(after=edited({'data/claude/settings.json': None}))
        rows = [{'id': 'S1', 'title': 't', **self.verdict(S1, stop_obs(S1))}, {'id': 'S2', 'title': 't', 'verdict': V.NOT_RUN, 'facts': {}},
                {'id': 'S2b', 'title': 't', **self.verdict(S2B, stop_obs(S2B))},
                {'id': 'S1b', 'title': 't', **self.verdict(S1B, stop_obs(S1B, preseed=deleted))}]
        lines = V.summary_table(CONTROL, rows, 186)
        text = '\n'.join(lines)
        self.assertIn('| S1 t | CONFIRMED | yes / yes / yes | no | exited 1 after 12.0 s |', text)
        self.assertIn('| S0 control | OK | done logged | healthy after 42.0 s |', text)
        self.assertIn('| none / unchanged | none seeded |', text)
        self.assertIn(f'| S2b t | CONFIRMED |', text)
        self.assertIn(f'| none / unchanged | unchanged ({len(SEEDED["entries"])} entries) |', text)
        self.assertIn('| S1b t | REFUTED |', text)
        self.assertIn('| none / unchanged | 1 deleted |', text)
        self.assertEqual({lines[0].count('|')}, {line.count('|') for line in lines if line.startswith('| S')})


class Manifests(unittest.TestCase):
    """MANIFEST_SCRIPT run here on real files (in CI it runs in the mock's container), compared by manifest_diff."""
    OLD_NS = 1_600_000_000_000_000_000  # every seeded entry gets this mtime, so any later write shows

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        SP.seed(self.root)
        for rel in list(SP.SEED_DIRS) + list(SP.SEED_FILES):
            os.utime(self.root / rel, ns=(self.OLD_NS, self.OLD_NS))
        self.before = self.manifest()

    def tearDown(self):
        self.tmp.cleanup()

    def manifest(self, script=SP.MANIFEST_SCRIPT):
        r = subprocess.run([sys.executable, '-I', '-', str(self.root), *V.PRESEED_ROOTS], input=script,
                           capture_output=True, text=True, check=True)
        return json.loads(r.stdout)

    def diff(self):
        after = self.manifest()
        self.assertTrue(V.manifest_complete(after), after)
        return V.manifest_diff(self.before['entries'], after['entries'])

    def test_the_seed_is_listed_exactly(self):
        self.assertTrue(V.manifest_complete(self.before))
        self.assertEqual(set(SP.SEED_DIRS) | set(SP.SEED_FILES), set(self.before['entries']))
        self.assertEqual([], SP.seed_manifest_problems(self.before))
        self.assertEqual([], SP.seed_problems_on_host(self.root))
        self.assertEqual({'removed': [], 'changed': {}, 'added': [], 'dirs_written': []}, self.diff())

    def test_a_seed_that_differs_is_reported(self):
        (self.root / 'data/claude/extra.txt').write_text('x', encoding='utf-8')
        (self.root / 'data/pi-agent/auth.json').write_text('{}', encoding='utf-8')
        problems = SP.seed_manifest_problems(self.manifest())
        self.assertTrue(any('data/claude/extra.txt' in p and 'not pre-seeded' in p for p in problems), problems)
        self.assertTrue(any(p.startswith('data/pi-agent/auth.json in the manifest') for p in problems), problems)
        self.assertTrue(SP.seed_problems_on_host(self.root))
        self.assertTrue(SP.seed_manifest_problems(None))

    def test_a_deleted_file(self):
        (self.root / 'data/pi-agent/auth.json').unlink()
        d = self.diff()
        self.assertEqual(['data/pi-agent/auth.json'], d['removed'])
        self.assertEqual(['data/pi-agent'], d['dirs_written'])

    def test_a_deleted_tree(self):
        shutil.rmtree(self.root / 'data/claude')
        d = self.diff()
        self.assertEqual(sorted(p for p in self.before['entries'] if V.under(p, ('data/claude',))), d['removed'])

    def test_a_changed_file(self):
        p = self.root / 'data/claude/projects/notes.md'
        p.write_text(p.read_text(encoding='utf-8').upper(), encoding='utf-8')  # same size, new content
        self.assertIn('sha256', self.diff()['changed']['data/claude/projects/notes.md'])

    def test_a_file_rewritten_with_the_same_content(self):
        p = self.root / 'data/pi-agent/settings.json'
        content = p.read_bytes()
        p.unlink()
        p.write_bytes(content)
        os.chmod(p, SP.SEED_FILES['data/pi-agent/settings.json'][0])
        self.assertIn('mtime_ns', self.diff()['changed']['data/pi-agent/settings.json'])

    def test_a_re_moded_directory_and_a_symlink(self):
        os.chmod(self.root / 'data/pi-agent', 0o755)
        target = self.root / 'data/pi-agent/sessions/stop-path-check.jsonl'
        target.unlink()
        target.symlink_to('/nonexistent')
        d = self.diff()
        self.assertEqual(['mode'], d['changed']['data/pi-agent'])
        self.assertIn('type', d['changed']['data/pi-agent/sessions/stop-path-check.jsonl'])

    def test_an_added_entry_and_a_directory_written_to(self):
        (self.root / 'data/pi-agent/skills').mkdir()
        (self.root / 'data/claude/todos/tmp').write_text('x', encoding='utf-8')
        (self.root / 'data/claude/todos/tmp').unlink()
        d = self.diff()
        self.assertEqual(['data/pi-agent/skills'], d['added'])
        self.assertEqual(['data/claude/todos', 'data/pi-agent'], d['dirs_written'])
        self.assertEqual([], d['removed'])
        self.assertEqual({}, d['changed'])

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root reads a mode 000 file')
    def test_an_unreadable_file_makes_it_incomplete(self):
        os.chmod(self.root / 'data/pi-agent/auth.json', 0)
        try:
            after = self.manifest()
        finally:
            os.chmod(self.root / 'data/pi-agent/auth.json', 0o600)
        self.assertFalse(V.manifest_complete(after))
        self.assertTrue(after['errors'])

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root lists a mode 000 directory')
    def test_an_unlistable_directory_makes_it_incomplete(self):
        # Its entries would otherwise look deleted: the listing reports the error instead of skipping it.
        os.chmod(self.root / 'data/claude/projects', 0)
        try:
            after = self.manifest()
        finally:
            os.chmod(self.root / 'data/claude/projects', 0o755)
        self.assertNotIn('data/claude/projects/notes.md', after['entries'])
        self.assertTrue(any(e.startswith('data/claude/projects: cannot list') for e in after['errors']), after['errors'])
        self.assertFalse(V.manifest_complete(after))

    def test_a_cut_off_listing_is_incomplete(self):
        after = self.manifest(SP.MANIFEST_SCRIPT.replace('LIMIT = 20000', 'LIMIT = 3'))
        self.assertTrue(after['truncated'])
        self.assertEqual(3, len(after['entries']))
        self.assertFalse(V.manifest_complete(after))


class Driver(unittest.TestCase):
    """finish() (the summary and the annotations) and run() (per-call timeouts) of stop_path.py."""

    def finish(self, control, rows, outcome=None):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ):
            os.environ.pop('GITHUB_STEP_SUMMARY', None)  # never write to a real job summary from a test
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = SP.finish(pathlib.Path(tmp), {'image': None}, control, rows, None if outcome else 186, outcome)
            summary = json.loads((pathlib.Path(tmp) / 'summary.json').read_text(encoding='utf-8'))
        return code, out.getvalue(), summary

    def test_a_failed_image_check_is_not_reported_as_a_broken_environment(self):
        control = {'verdict': V.NOT_RUN, 'reasons': ['the image or the markers cannot be used: revision mismatch']}
        code, out, summary = self.finish(control, [], (2, 'harness problem: no scenario ran'))
        self.assertEqual(2, code)
        self.assertNotIn('environment broken', out)
        self.assertIn('::error title=Reset stop path::harness problem: no scenario ran', out)
        self.assertEqual(2, summary['exit_code'])

    def test_a_broken_control_is_reported_as_such(self):
        control = V.control_verdict(control_obs(started=False, detail='no answer', time_to_healthy_s=None))
        rows = [{'id': 'S1', 'title': 't', 'verdict': V.NOT_RUN, 'reasons': ['S0 failed: environment broken'], 'facts': {}}]
        code, out, _ = self.finish(control, rows)
        self.assertEqual(3, code)
        self.assertIn('::error title=Reset stop path::environment broken: S0 (control) did not pass', out)
        self.assertNotIn('::error title=Reset stop path::S1', out)

    def test_annotations_per_verdict(self):
        rows = [{'id': 'S1', 'title': 't', **V.scenario_verdict(S1, stop_obs(S1, container=Scenarios.RUNNING), CONTROL)},
                {'id': 'S2b', 'title': 't', **V.scenario_verdict(S2B, stop_obs(S2B, services_polled_up=['init-user']), CONTROL)},
                {'id': 'S3', 'title': 't', **V.scenario_verdict(S3, stop_obs(S3), CONTROL)}]
        self.assertEqual([V.PARTIAL, V.CONTRADICTED, V.CONFIRMED], [r['verdict'] for r in rows])
        code, out, summary = self.finish(CONTROL, rows)
        self.assertEqual(1, code)
        self.assertIn('::warning title=Reset stop path::S1 PARTIAL', out)
        self.assertIn('::error title=Reset stop path::S2b CONTRADICTED', out)
        self.assertNotIn('::error title=Reset stop path::S3', out)
        self.assertNotIn('environment broken', out)
        self.assertTrue(summary['label'].startswith('CONTRADICTED:'))
        # The summary itself (which can quote the add-on's log) is printed between stop-commands markers.
        lines = out.splitlines()
        token = lines[0].split('::stop-commands::')[1]
        self.assertIn(f'::{token}::', lines)

    def test_a_hung_call_is_cut_off(self):
        cmd = [sys.executable, '-c', 'import time; time.sleep(30)']
        with self.assertRaises(SP.Harness) as caught:
            SP.run(cmd, timeout=0.5)
        self.assertIn('did not end within 0.5 s', str(caught.exception))
        r = SP.run(cmd, check=False, timeout=0.5)
        self.assertEqual(124, r.returncode)
        self.assertEqual('', r.stdout)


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
                        # S1b, S2b: the seed is in place, and S0-S3 start on data roots without it.
                        self.assertEqual(bool(spec.get('preseed')), (data_dir / 'pi-agent/auth.json').is_file())
                        self.assertEqual(bool(spec.get('preseed')), (data_dir / 'claude/projects/notes.md').is_file())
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
            s2b = next(spec for spec in sp.SCENARIOS if spec['id'] == 'S2b')
            problems = sp.pre_start_problems(s2b, data_dir, env.state)  # S2's data root has no pre-seeded data
            self.assertTrue(problems and all('pre-seeded' in p for p in problems), problems)


if __name__ == '__main__':
    unittest.main()
