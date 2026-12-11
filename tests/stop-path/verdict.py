"""Verdicts of the reset stop-path check: pure functions, no docker.

stop_path.py runs the scenarios on this run's amd64 image under the Store's
mock Supervisor and passes what it observed to the functions here;
test_verdict.py runs them on synthetic logs.

Log markers are the exact strings of rootfs/etc/s6-overlay/scripts/init-woow
and rootfs/usr/local/bin/woow-reset-pi-state; source_strings_problems() fails
the run when the source no longer contains them verbatim, so a reworded
message cannot turn into a false verdict.
"""
from __future__ import annotations

import math
import re

# --- exact strings -----------------------------------------------------------
DEFAULT_RECEIPT = '/data/.woow-reset-pi-state'
# woow-reset-pi-state: written to stderr as is (init-woow runs `exec 2>&1`).
RECEIPT_MESSAGE = ('reset_pi_state: receipt {receipt} is present, or looking it up failed (state unknown); '
                   'start stopped for review. The receipt is left as it is.')
OPTION_MESSAGE = ('reset_pi_state: the option is on, but the automatic reset is disabled; start stopped. '
                  'Turn off the reset_pi_state option in the add-on configuration, then start the add-on again.')
# init-woow: logged through bashio ("[hh:mm:ss] LEVEL: message").
STOP_LINE = ('init-woow: start stopped for review by the reset_pi_state check '
             '(the reset_pi_state message above gives the reason)')
DONE_LINE = 'init-woow: done'
# init-woow's other two stops; neither is expected in any scenario here.
OTHER_STOP_LINES = ('init-woow: reset option unavailable; start stopped',
                    'init-woow: unexpected reset state; start stopped')
# Upstream code-server/run (hassio-addons/addon-vscode v7.2.0): its first line.
CODE_SERVER_STARTING = 'Starting code-server...'
# s6-overlay 3.x rc.init when stage 2 fails with S6_BEHAVIOUR_IF_STAGE2_FAILS >= 2.
RC_INIT_FATAL = '/run/s6/basedir/scripts/rc.init: fatal: stopping the container.'
RC_INIT_WARNING_PREFIX = '/run/s6/basedir/scripts/rc.init: warning: s6-rc failed to properly bring all the services up!'

# The services that depend on init-woow (directly, or code-server through
# init-code-server and init-user), and the ones that do not but are watched.
DEPENDENTS = ('init-code-server', 'init-user', 'code-server', 'woow-connectors')
INDEPENDENTS = ('nginx-direct', 'init-mysql', 'init-mosquitto')

# Paths under the data root (data/ is /data, share/ is /share) that a fresh
# start writes only after the first reset check: init-woow steps 4-7 and the
# dependents. Each is expected in the control run and absent after a stop.
FOOTPRINTS = {
    'share/projects': 'init-woow step 4 (workspace directory)',
    'share/projects/.vscode/tasks.json': 'init-woow step 4 (F1 task)',
    'data/pi-agent': 'init-woow step 5 (pi-seed)',
    'data/vscode/User/settings.json': 'init-woow step 7 and init-code-server',
    'data/vscode/extensions': 'init-code-server',
    'data/claude': 'init-user',
    'data/git': 'init-user',
    'data/.ssh': 'init-user',
    'data/.zsh_history': 'init-user',
}
# Without these in the control run the "not created" checks would be vacuous.
REQUIRED_FOOTPRINTS = ('data/pi-agent', 'data/claude', 'data/vscode/User/settings.json')
RECEIPT_PATH = 'data/.woow-reset-pi-state'
RECEIPT_KEYS = ('type', 'size', 'mode', 'ino', 'mtime_ns', 'sha256')

# Observation window of S1-S3, from the control run's time to a healthy watchdog.
MIN_WINDOW, MAX_WINDOW = 180, 600

CONFIRMED, PARTIAL, REFUTED = 'CONFIRMED', 'PARTIAL', 'REFUTED'
# Not product verdicts: the scenario did not test what it claims, or did not run.
INVALID, INCONCLUSIVE, ERROR, NOT_RUN = 'INVALID', 'INCONCLUSIVE', 'ERROR', 'NOT_RUN'
HARNESS = (INVALID, INCONCLUSIVE, ERROR, NOT_RUN)
CONTROL_OK, CONTROL_BROKEN = 'OK', 'ENVIRONMENT_BROKEN'

# --- log parsing -------------------------------------------------------------
DOCKER_TS = re.compile(r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ')
ANSI = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]')
BASHIO_PREFIX = re.compile(r'^\[[^\]]*\] [A-Z]+: ')
S6_STARTING = re.compile(r'^s6-rc: info: service (\S+): starting$')
S6_STARTED = re.compile(r'^s6-rc: info: service (\S+) successfully started$')
S6_FAILED = re.compile(r'^s6-rc: warning: unable to start service (\S+): (.+)$')
HTTP_LISTENING = re.compile(r'\bHTTP server listening on https?://\S+:1337/?$')


def clean_lines(text):
    """The log's lines without docker's --timestamps prefix, colour codes and trailing blanks."""
    out = []
    for raw in text.splitlines():
        line = ANSI.sub('', DOCKER_TS.sub('', raw.rstrip('\r')))
        out.append(line.rstrip())
    return out


def message(line):
    """A bashio line's message ("[12:00:00] ERROR: text" -> "text"); any other line as it is."""
    return BASHIO_PREFIX.sub('', line, count=1)


def has_line(lines, text):
    """Whether a whole line is `text`, as printed or as a bashio message: never a substring of a longer line."""
    return any(line == text or message(line) == text for line in lines)


def analyze_log(text):
    """What the add-on's log shows (exact line matches only)."""
    lines = clean_lines(text)
    starting, started, failed = set(), set(), {}
    for line in lines:
        if m := S6_STARTING.match(line):
            starting.add(m[1])
        elif m := S6_STARTED.match(line):
            started.add(m[1])
        elif m := S6_FAILED.match(line):
            failed[m[1]] = m[2]
    markers = []
    if any(message(line) == CODE_SERVER_STARTING for line in lines):
        markers.append('code-server run script started ("Starting code-server...")')
    if 'code-server' in starting:
        markers.append('s6-rc started the code-server service')
    if 'code-server' in started:
        markers.append('s6-rc reports code-server successfully started')
    if any(HTTP_LISTENING.search(message(line)) for line in lines):
        markers.append('code-server HTTP server listening on :1337')
    return {
        'lines': lines,
        'stop_line': has_line(lines, STOP_LINE),
        'done_line': has_line(lines, DONE_LINE),
        'other_stop_lines': [s for s in OTHER_STOP_LINES if has_line(lines, s)],
        'reset_messages': [m for m in ([OPTION_MESSAGE] + [line for line in lines if line.startswith('reset_pi_state: ')])
                           if has_line(lines, m)],
        's6_starting': sorted(starting),
        's6_started': sorted(started),
        's6_failed': dict(sorted(failed.items())),
        'rc_init_fatal': has_line(lines, RC_INIT_FATAL),
        'rc_init_warning': any(line.startswith(RC_INIT_WARNING_PREFIX) for line in lines),
        'code_server_markers': markers,
    }


def source_strings_problems(init_woow, helper, code_server_run=None):
    """Why the exact strings above are no longer in the source (empty when they all are). `code_server_run`: the
    image's upstream code-server/run, when read (stop_path.py reads it from the image)."""
    problems = []
    for text, where in ((RECEIPT_MESSAGE.format(receipt='${receipt}'), 'woow-reset-pi-state'),
                        (OPTION_MESSAGE, 'woow-reset-pi-state')):
        if text not in helper:
            problems.append(f'{where} no longer prints {text!r}')
    for text in (f'bashio::log.error "{STOP_LINE}"', f'bashio::log.info "{DONE_LINE}"'):
        if text not in init_woow:
            problems.append(f'init-woow no longer has {text!r}')
    if 'receipt=${WOOW_RESET_RECEIPT:-' + DEFAULT_RECEIPT + '}' not in helper:
        problems.append('woow-reset-pi-state no longer reads the receipt path from WOOW_RESET_RECEIPT (S3 needs it)')
    if code_server_run is not None and f"bashio::log.info '{CODE_SERVER_STARTING}'" not in code_server_run:
        problems.append(f'the image\'s code-server/run no longer logs {CODE_SERVER_STARTING!r}')
    return problems


# --- verdicts ----------------------------------------------------------------
def observation_window(time_to_healthy):
    """Seconds S1-S3 are watched: three times the control's cold start plus a minute, within MIN/MAX_WINDOW."""
    return min(MAX_WINDOW, max(MIN_WINDOW, math.ceil(3 * float(time_to_healthy)) + 60))


def present_footprints(footprints):
    return sorted(p for p, present in (footprints or {}).items() if present)


def control_verdict(obs):
    """S0 (no receipt, option false): OK only when the add-on starts as the upgrade test judges it and the log and
    data show everything the stop checks of S1-S3 look for, so none of those checks is vacuous."""
    log = analyze_log(obs.get('log', ''))
    problems = list(obs.get('precondition_errors') or [])
    if obs.get('error'):
        problems.append(f'driver error: {obs["error"]}')
    if not obs.get('started'):
        problems.append(f'the watchdog check did not pass: {obs.get("detail") or "not run"}')
    if not log['done_line']:
        problems.append(f'{DONE_LINE!r} is not in the control log')
    if log['stop_line'] or log['other_stop_lines'] or log['reset_messages']:
        problems.append('a reset stop message is in the control log')
    if not log['code_server_markers']:
        problems.append('no code-server start marker in the control log, so the log check of S1-S3 would be vacuous')
    missing = [s for s in DEPENDENTS if s not in log['s6_started']]
    if missing:
        problems.append(f's6-rc does not report these dependents started in the control log: {", ".join(missing)}')
    present = present_footprints(obs.get('footprints'))
    lacking = [p for p in REQUIRED_FOOTPRINTS if p not in present]
    if lacking:
        problems.append(f'the control run did not create {", ".join(lacking)}')
    if obs.get('time_to_healthy_s') is None and obs.get('started'):
        problems.append('no time to a healthy watchdog was measured')
    return {
        'verdict': CONTROL_BROKEN if problems else CONTROL_OK,
        'reasons': problems,
        'done_line': log['done_line'],
        'code_server_markers': log['code_server_markers'],
        'dependents_started': [s for s in DEPENDENTS if s in log['s6_started']],
        'independents_started': [s for s in INDEPENDENTS if s in log['s6_started']],
        'footprints_present': present,
        'time_to_healthy_s': obs.get('time_to_healthy_s'),
        'exited': bool((obs.get('container') or {}).get('exited')),
        'exit_code': (obs.get('container') or {}).get('exit_code'),
    }


def receipt_change(before, after):
    """'' when the receipt is as it was (absent both times, or the same file), else what changed."""
    if before is None and after is None:
        return ''
    if before is None:
        return 'a receipt was created'
    if after is None:
        return 'the receipt was removed'
    changed = [k for k in RECEIPT_KEYS if before.get(k) != after.get(k)]
    return f'the receipt changed ({", ".join(changed)})' if changed else ''


def scenario_verdict(spec, obs, control):
    """CONFIRMED, PARTIAL or REFUTED for one stop scenario (or a harness verdict), with the reasons and the facts.

    CONFIRMED  the expected reset_pi_state message and init-woow's stop line are logged, 'init-woow: done' is not,
               the watchdog never answered, no code-server marker is logged, no dependent started, none of the
               paths written after the stop point exists, the receipt is as it was, and the container exited.
    PARTIAL    code-server did not come up and init-woow did not finish, but something else differs: the container
               kept running, a dependent started, a later path was written, or a stop line is missing.
    REFUTED    a documented stop guarantee does not hold: the watchdog answered or code-server started, init-woow
               logged 'init-woow: done', or the receipt changed.
    INVALID      the setup was not as the scenario says (checked before and right after docker run).
    INCONCLUSIVE neither the reset message nor the stop line is in the log (the stop path was not observed), or an
               override scenario's message for its override path is missing (the override did not reach the helper).
    ERROR        the driver failed for this scenario.
    """
    if obs.get('error'):
        return _result(ERROR, [f'driver error: {obs["error"]}'], {})
    if obs.get('precondition_errors'):
        return _result(INVALID, list(obs['precondition_errors']), {})
    log = analyze_log(obs.get('log', ''))
    container = obs.get('container') or {}
    watchdog = obs.get('watchdog') or {}
    markers = [m for m in log['code_server_markers'] if m in (control or {}).get('code_server_markers', [])]
    polled = set(obs.get('services_polled_up') or [])
    started = set(log['s6_started']) | set(log['s6_starting']) | polled
    facts = {
        'trigger_line': has_line(log['lines'], spec['trigger']),
        'stop_line': log['stop_line'],
        'done_line': log['done_line'],
        'other_stop_lines': log['other_stop_lines'],
        'watchdog_answered': bool(watchdog.get('answered')),
        'watchdog_first_answer_s': watchdog.get('first_answer_s'),
        'code_server_markers': markers,
        'exited': bool(container.get('exited')),
        'exit_code': container.get('exit_code'),
        'exited_after_s': container.get('exited_after_s'),
        'runtime_s': container.get('runtime_s'),
        'running_at_end': bool(container.get('running_at_end')),
        'observed_s': container.get('observed_s'),
        'window_s': container.get('window_s'),
        'dependents_started': [s for s in DEPENDENTS if s in started],
        'independents_started': [s for s in INDEPENDENTS if s in started],
        's6_failed': log['s6_failed'],
        'rc_init_fatal': log['rc_init_fatal'],
        'footprints_present': present_footprints(obs.get('footprints')),
        'receipt_change': receipt_change((obs.get('receipt') or {}).get('before'), (obs.get('receipt') or {}).get('after')),
    }
    if spec.get('override') and not facts['trigger_line']:
        return _result(INCONCLUSIVE, [f'the message for the override path ({spec["override"]}) is not in the log, so '
                                      'the WOOW_RESET_RECEIPT override did not reach the helper; not a product verdict'], facts)
    refuted = []
    if facts['watchdog_answered']:
        refuted.append(f'the watchdog answered {facts["watchdog_first_answer_s"]} s after docker run')
    if markers:
        refuted.append('code-server started: ' + '; '.join(markers))
    if facts['done_line']:
        refuted.append(f'init-woow logged {DONE_LINE!r}: it finished despite the trigger')
    if facts['receipt_change']:
        refuted.append(facts['receipt_change'])
    if refuted:
        return _result(REFUTED, refuted, facts)
    if not facts['trigger_line'] and not facts['stop_line']:
        return _result(INCONCLUSIVE, ['neither the expected reset_pi_state message nor init-woow\'s stop line is in the '
                                      'log: the stop path was not observed'], facts)
    partial = []
    if not facts['trigger_line']:
        partial.append('the expected reset_pi_state message is not in the log (the stop line is)')
    if not facts['stop_line']:
        partial.append('init-woow\'s stop line is not in the log (the reset_pi_state message is)')
    if not facts['exited']:
        partial.append(f'the container kept running for the whole {facts["window_s"]} s window')
    if facts['dependents_started']:
        partial.append('dependents of init-woow started: ' + ', '.join(facts['dependents_started']))
    if facts['footprints_present']:
        partial.append('written after the stop point: ' + ', '.join(facts['footprints_present']))
    return _result(PARTIAL if partial else CONFIRMED, partial, facts)


def _result(verdict, reasons, facts):
    return {'verdict': verdict, 'reasons': reasons, 'facts': facts}


def overall(control, results):
    """(exit code, label) of the whole check: 3 the control failed (environment broken, never a product verdict),
    1 a scenario was REFUTED, 2 a scenario has a harness verdict, 0 otherwise (PARTIAL is reported, not failed)."""
    if control.get('verdict') != CONTROL_OK:
        return 3, 'environment broken: the control scenario S0 did not pass, so S1-S3 say nothing about the product'
    verdicts = [r['verdict'] for r in results]
    if REFUTED in verdicts:
        return 1, 'REFUTED: the stop path does not hold on this image'
    if any(v in HARNESS for v in verdicts):
        return 2, 'harness problem: a scenario did not test what it claims (see its reasons); not a product verdict'
    if PARTIAL in verdicts:
        return 0, 'PARTIAL: code-server stayed down, but not everything stopped as documented (see the reasons)'
    return 0, 'CONFIRMED: every scenario stopped as documented'


def summary_table(control, rows, window):
    """Markdown lines: the control, then one row per scenario."""
    yn = lambda b: 'yes' if b else 'no'
    out = ['| scenario | verdict | reset message / stop line / no done | watchdog or code-server | container | '
           'dependents started | other services started | later paths / receipt |',
           '|---|---|---|---|---|---|---|---|']
    c = control
    if 'time_to_healthy_s' not in c:  # S0 did not run
        out.append(f'| S0 control | {c.get("verdict")} | | | | | | |')
    else:
        healthy = f'healthy after {c["time_to_healthy_s"]} s' if c.get('time_to_healthy_s') is not None else 'did not answer'
        out.append(f'| S0 control | {c.get("verdict")} | done {"logged" if c.get("done_line") else "missing"} | '
                   f'{healthy} | {"exited " + str(c.get("exit_code")) if c.get("exited") else "running until the check stopped it"} | {", ".join(c.get("dependents_started") or []) or "none"} | '
                   f'{", ".join(c.get("independents_started") or []) or "none"} | '
                   f'{len(c.get("footprints_present") or [])} of {len(FOOTPRINTS)} present (baseline) |')
    for row in rows:
        f = row.get('facts') or {}
        if not f:
            out.append(f'| {row["id"]} {row["title"]} | {row["verdict"]} | | | | | | |')
            continue
        container = (f'exited {f["exit_code"]} after {f.get("runtime_s") or f["exited_after_s"]} s' if f['exited']
                     else f'still running after {f.get("observed_s") or f["window_s"]} s')
        up = 'no' if not (f['watchdog_answered'] or f['code_server_markers']) else 'YES'
        out.append(f'| {row["id"]} {row["title"]} | {row["verdict"]} | {yn(f["trigger_line"])} / {yn(f["stop_line"])} / '
                   f'{yn(not f["done_line"])} | {up} | {container} | {", ".join(f["dependents_started"]) or "none"} | '
                   f'{", ".join(f["independents_started"]) or "none"} | '
                   f'{", ".join(f["footprints_present"]) or "none"} / {f["receipt_change"] or "unchanged"} |')
    out.append('')
    out.append(f'S1-S3 were each watched for up to {window} s from docker run (derived from S0) or until the '
               'container exited.' if window else 'S1-S3 were not run.')
    return out
