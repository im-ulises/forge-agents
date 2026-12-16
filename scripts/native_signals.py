#!/usr/bin/env python3
"""Local, read-only lifecycle/usage observations for ForgeLink. No inference calls.

This covers this host's persisted Codex turns and native Claude session registry.
Unknown is published as busy, with a separate diagnostic; silence never ends a turn.
Automatic CLI homes must be isolated from the manual homes by enforced plan preflight.
Only a live, identity-checked supervisor's process descendants are excluded from the
native process guard. Persisted manual journals are never excluded.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import time
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forge_autonomy as fa

MAX_FILE = 64 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
WINDOWS = {'five_hour', 'seven_day', 'seven_day_opus', 'seven_day_sonnet', 'primary', 'secondary'}


class Unknown(ValueError):
    pass


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def timestamp(value, now):
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
            if value.tzinfo is None:
                raise Unknown('timestamp_without_timezone')
            value = value.timestamp()
        except (ValueError, OverflowError):
            raise Unknown('invalid_timestamp') from None
    if not number(value) or value <= 0 or value > now + 5:
        raise Unknown('unknown_or_future_timestamp')
    return float(value)


def read_file(path, maximum=MAX_FILE, private=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_size > maximum or (private and info.st_mode & 0o077)):
            raise Unknown('unsafe_or_oversize_source')
        chunks, size = [], 0
        while True:
            chunk = os.read(fd, min(65536, maximum + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if size > maximum:
                raise Unknown('oversize_source')
        return b''.join(chunks).decode('utf-8')
    finally:
        os.close(fd)


def json_file(path, private=False):
    value = json.loads(read_file(path, private=private))
    if not isinstance(value, dict):
        raise Unknown('object_required')
    return value


def files_under(root, suffix):
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        raise Unknown('source_root_missing_or_symlink')
    result = []
    def fail(_):
        raise Unknown('unreadable_source_directory')
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=fail):
        if any((Path(directory) / name).is_symlink() for name in dirs):
            raise Unknown('symlink_source_directory')
        for name in files:
            if name.endswith(suffix):
                result.append(Path(directory) / name)
        if len(result) > 10000:
            raise Unknown('too_many_sources')
    return sorted(result)


def codex_activity(root, now, previous=None):
    previous = previous or {}
    opened, seen, marks, total = set(), set(), [], 0
    for path in files_under(root, '.jsonl'):
        text = read_file(path)
        total += len(text.encode())
        if total > MAX_TOTAL:
            raise Unknown('journal_budget_exceeded')
        if not text.endswith('\n'):
            raise Unknown('partial_journal')
        session, events = None, []
        for line in text.splitlines():
            value = json.loads(line)
            if not isinstance(value, dict):
                raise Unknown('invalid_journal_record')
            payload = value.get('payload', {})
            if value.get('type') == 'session_meta':
                if not isinstance(payload, dict):
                    raise Unknown('invalid_session_metadata')
                session = payload.get('session_id') or payload.get('id')
                if not isinstance(session, str) or not session:
                    raise Unknown('missing_session_identity')
            if value.get('type') == 'event_msg':
                if not isinstance(payload, dict):
                    raise Unknown('invalid_event')
                kind = payload.get('type')
                if kind in ('task_started', 'task_complete', 'turn_aborted'):
                    events.append((kind, payload.get('turn_id'), payload.get('root_turn_id'),
                                   timestamp(value.get('timestamp'), now)))
        if session is None:
            raise Unknown('journal_without_session')
        active = {}
        for kind, turn, root_turn, at in events:
            if not isinstance(turn, str) or not turn:
                raise Unknown('missing_turn_identity')
            key = session + ':' + turn
            seen.add(key)
            marks.append(at)
            if kind == 'task_started':
                active[turn] = (at, root_turn)
            else:
                ended = {turn} if turn in active else set()
                if root_turn == turn:
                    # Installed Codex exec can start a child turn and finish its
                    # explicitly named root. Unrelated root completions close nothing.
                    ended.update(t for t, (_, root_id) in active.items() if root_id == turn)
                if not ended:
                    # A compacted log can contain only a completion; it is positive
                    # terminal evidence for that turn, never for another open turn.
                    continue
                for ended_turn in ended:
                    if at < active[ended_turn][0]:
                        raise Unknown('out_of_order_turn_end')
                    del active[ended_turn]
        opened.update(session + ':' + turn for turn in active)
        if not events:
            raise Unknown('session_without_lifecycle')
    missing = set(previous.get('open_turns', [])) - seen
    if missing:
        raise Unknown('open_turn_journal_disappeared')
    old_mark = previous.get('last_active_at')
    if number(old_mark):
        marks.append(timestamp(old_mark, now))
    if not marks:
        raise Unknown('no_manual_lifecycle_evidence')
    return {'state': 'busy' if opened else 'idle', 'last_active_at': max(marks),
            'open_turns': sorted(opened), 'open_count': len(opened)}


def process_table(proc_root='/proc'):
    root = Path(proc_root)
    boot = (root / 'sys/kernel/random/boot_id').read_text().strip().replace('-', '')
    processes = {}
    for directory in root.iterdir():
        if not directory.name.isdigit():
            continue
        try:
            if directory.stat().st_uid != os.geteuid():
                continue  # coverage is this account, not other users on the host
            data = (directory / 'stat').read_text()
            name = data[data.index('(') + 1:data.rindex(')')]
            fields = data.rsplit(')', 1)[1].split()
            try:
                ns = os.readlink(directory / 'ns/pid')
            except PermissionError:
                ns = None  # e.g. the nondumpable user manager; never identity proof
            status = (directory / 'status').read_text()
            nspid = next((line.split()[1:] for line in status.splitlines() if line.startswith('NSpid:')), [])
            if ns is None and len(nspid) == 1:
                # A read-only user-manager mount namespace can deny ptrace-style
                # namespace links. A single NSpid is kernel evidence that the peer
                # is in this proc mount's PID namespace (not a nested one).
                ns = os.readlink(root / 'self/ns/pid')
            kind = None
            if name == 'claude':
                with (directory / 'cmdline').open('rb') as command:
                    args = command.read(4096).split(b'\0')[:2]
                kind = 'remote-control' if len(args) == 2 and args[1] == b'remote-control' else 'session'
            processes[int(directory.name)] = {'pid': int(directory.name), 'ppid': int(fields[1]),
                'start': fields[19], 'name': name, 'namespace': ns,
                'inner_pid': int(nspid[-1]) if nspid else int(directory.name),
                'domain': 'linux:' + boot + ':' + ns if ns is not None else None, 'kind': kind}
        except FileNotFoundError:
            continue  # process exited during enumeration; no idle is inferred from it
        except (PermissionError, ValueError, OSError, IndexError):
            raise Unknown('process_identity_unreadable') from None
    return boot, processes


def descendants(processes, identity, boot):
    if not identity:
        return set()
    pid = identity.get('pid')
    record = processes.get(pid)
    if (not record or identity.get('boot') != boot or record['start'] != identity.get('start')
            or record['namespace'] != identity.get('namespace')):
        return set()
    result = {pid}
    while True:
        added = {pid for pid, value in processes.items() if value['ppid'] in result} - result
        if not added:
            return result
        result.update(added)


def claude_terminal(projects, session, since, now):
    if not isinstance(session, str) or not session or any(c not in 'abcdef0123456789-' for c in session):
        raise Unknown('invalid_claude_session_id')
    candidates = [p for p in files_under(projects, '.jsonl') if p.name == session + '.jsonl']
    if len(candidates) != 1:
        raise Unknown('missing_claude_terminal_evidence')
    text = read_file(candidates[0])
    if not text.endswith('\n'):
        raise Unknown('partial_claude_transcript')
    terminal, mark = False, None
    for line in text.splitlines():
        value = json.loads(line)
        if value.get('type') not in ('assistant', 'user'):
            continue
        at = timestamp(value.get('timestamp'), now)
        if at < since:
            continue
        message = value.get('message', {})
        terminal = value['type'] == 'assistant' and message.get('stop_reason') == 'end_turn'
        mark = at
    if not terminal or mark is None:
        raise Unknown('claude_session_ended_without_terminal_evidence')
    return mark


def claude_activity(root, now, processes, automatic_pids=(), previous=None, projects=None):
    previous = previous or {}
    automatic_pids = set(automatic_pids)
    known, marks, busy, sessions = set(), [], False, {}
    for path in files_under(root, '.json'):
        entry = json_file(path)
        pid, start, domain = entry.get('pid'), entry.get('procStart'), entry.get('pidDomain')
        if type(pid) is not int or not isinstance(start, str) or not isinstance(domain, str):
            raise Unknown('unsupported_claude_registry')
        # The registry's boot prefix can be cached across a VM restore. The kernel
        # namespace + inner PID + exact start tick independently identify the live
        # process. The external prefix is never substituted for that kernel proof.
        matches = [p for p in processes.values() if p['inner_pid'] == pid
                   and p['namespace'] is not None and domain.endswith(':' + p['namespace'])]
        if not matches:
            # A leftover entry is not idle evidence. Surviving unmatched processes
            # are checked below, and remembered activity is kept.
            continue
        record = matches[0]
        if record['start'] != start:
            raise Unknown('claude_pid_reused')
        known.add(record['pid'])
        if record['pid'] in automatic_pids:
            continue
        session = entry.get('sessionId')
        if not isinstance(session, str) or not session:
            raise Unknown('missing_claude_session_identity')
        mark = entry.get('statusUpdatedAt')
        mark = timestamp(mark / 1000 if number(mark) else None, now)
        state = entry.get('status')
        if state not in ('idle', 'busy', 'waiting', 'shell'):
            raise Unknown('unknown_claude_state')
        marks.append(mark)
        busy |= state != 'idle'
        sessions[session] = {'state': state, 'last_active_at': mark}
    brokers = {p['ppid'] for pid, p in processes.items() if pid in known
               and processes.get(p['ppid'], {}).get('kind') == 'remote-control'}
    unsupported = {pid for pid, p in processes.items() if p['name'] == 'claude'
                   and pid not in known and pid not in automatic_pids and pid not in brokers}
    if unsupported:
        raise Unknown('claude_process_without_registry')
    old_mark = previous.get('last_active_at')
    if number(old_mark):
        marks.append(timestamp(old_mark, now))
    for session, old in previous.get('live_sessions', {}).items():
        if session not in sessions and old['state'] != 'idle':
            if not projects:
                raise Unknown('busy_claude_session_disappeared')
            marks.append(claude_terminal(projects, session, old['last_active_at'], now))
    if not marks:
        raise Unknown('no_claude_idle_evidence')
    return {'state': 'busy' if busy else 'idle', 'last_active_at': max(marks),
            'live_count': len(known), 'live_sessions': sessions}


def capacity_reports(snapshot, now, max_age=300):
    reports, reasons = [], {}
    for provider in ('claude', 'codex'):
        try:
            entry = snapshot.get(provider)
            if not isinstance(entry, dict) or entry.get('status') != 'ok' or entry.get('stale'):
                raise Unknown('provider_state_not_current')
            observed = timestamp(entry.get('observed_at'), now)
            if now - observed > max_age:
                raise Unknown('capacity_observation_stale')
            windows, seen = [], set()
            for row in entry.get('windows', []):
                name = row.get('id')
                if name not in WINDOWS or name in seen:
                    raise Unknown('unknown_or_duplicate_capacity_window')
                seen.add(name)
                used = row.get('used_percent')
                if not number(used) or not 0 <= used <= 100:
                    raise Unknown('capacity_percentage_unknown')
                reset = row.get('resets_at')
                if reset is not None and (not number(reset) or reset <= 0):
                    raise Unknown('invalid_reported_reset')
                windows.append({'window': name, 'status': 'rejected' if used == 100 else 'allowed',
                                'remaining_percent': 100 - used, 'resets_at': reset})
            if not windows:
                raise Unknown('no_capacity_windows')
            if not seen.intersection({'five_hour', 'primary'}) or not seen.intersection({'seven_day', 'secondary'}):
                raise Unknown('missing_short_or_long_capacity_window')
            report = {'provider': provider, 'source': 'subscription-snapshot',
                      'observed_at': observed, 'windows': windows}
            encoded = json.dumps(report, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
            report['report_id'] = 'native-' + hashlib.sha256(encoded).hexdigest()
            reports.append(report)
        except (Unknown, TypeError, AttributeError) as exc:
            reasons[provider] = str(exc) if isinstance(exc, Unknown) else 'malformed_capacity'
    return reports, reasons


def file_sha(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
                or info.st_mode & 0o022 or info.st_size > 1024**3 or info.st_nlink != 1):
            raise fa.Refused('Unsafe native executable source')
        digest = hashlib.sha256()
        while chunk := os.read(fd, 1024**2):
            digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(fd)


def effective_arguments(role):
    values = {'model': role['model'], 'effort': role['effort'], 'workspace': '/workspace'}
    return [re.sub(r'\{(model|effort|workspace)\}', lambda m: values[m[1]], a) for a in role['argv']]


def native_arguments(role, argv):
    provider = role['provider']
    model, effort = role['model'], role['effort']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:/-]{0,159}', model):
        raise fa.Refused('Invalid effective native model')
    if not re.fullmatch(r'[a-z]{1,16}', effort):
        raise fa.Refused('Invalid effective native effort')
    if provider == 'claude':
        flags = {'-p', '--print', '--safe-mode', '--strict-mcp-config',
                 '--disable-slash-commands', '--no-chrome', '--verbose'}
        options = {'--model', '--effort', '--permission-mode', '--tools', '--allowedTools',
                   '--output-format', '--setting-sources', '--mcp-config', '--append-system-prompt'}
        args = argv[1:]
    elif provider == 'codex':
        if len(argv) < 2 or argv[1] != 'exec':
            raise fa.Refused('Codex needs a fresh exec')
        flags = {'--json', '--skip-git-repo-check', '--ephemeral',
                 '--dangerously-bypass-approvals-and-sandbox'}
        options = {'--model', '-m', '--sandbox', '-s', '--config', '-c'}
        args = argv[2:]
    else:
        raise fa.Refused('Unsupported native provider')
    seen, settings, index = {}, {}, 0
    while index < len(args):
        key = args[index]
        if key == '-' and provider == 'codex' and index == len(args)-1:
            break  # stdin, never an alternate prompt or subcommand
        if key in flags:
            if key in seen:
                raise fa.Refused('Duplicate native flag')
            seen[key] = True
            index += 1
        elif key in options and index+1 < len(args):
            value = args[index+1]
            if value.startswith('-'):
                raise fa.Refused('Ambiguous native option value')
            if key not in ('-c', '--config') and key in seen:
                raise fa.Refused('Duplicate native option')
            if key in ('-c', '--config'):
                try:
                    parsed = tomllib.loads(value)
                except tomllib.TOMLDecodeError:
                    raise fa.Refused('Invalid native config override') from None
                if len(parsed) != 1 or set(parsed)-{'model_reasoning_effort', 'approval_policy', 'mcp_servers'}:
                    raise fa.Refused('Unsupported native config override')
                if set(settings) & set(parsed):
                    raise fa.Refused('Duplicate native config override')
                settings.update(parsed)
            else:
                seen[key] = value
            index += 2
        else:
            raise fa.Refused('Unsupported native argument')
    if provider == 'claude':
        required = {'--safe-mode', '--strict-mcp-config', '--disable-slash-commands', '--no-chrome', '--verbose'}
        if (not required <= set(seen) or not (seen.get('-p') or seen.get('--print'))
                or seen.get('--model') != model or seen.get('--effort') != effort
                or seen.get('--setting-sources') != '' or seen.get('--permission-mode') != 'dontAsk'
                or seen.get('--output-format') != 'stream-json'):
            raise fa.Refused('Incomplete isolated Claude profile')
        try:
            mcp = json.loads(seen.get('--mcp-config', 'null'))
        except ValueError:
            raise fa.Refused('Invalid MCP configuration') from None
        if mcp != {'mcpServers': {}}:
            raise fa.Refused('Automatic Claude profile requires empty strict MCP configuration')
    else:
        if (not seen.get('--json') or (seen.get('--model') or seen.get('-m')) != model
                or settings.get('model_reasoning_effort') != effort
                or settings.get('approval_policy', 'never') != 'never'
                or settings.get('mcp_servers', {}) != {}):
            raise fa.Refused('Incomplete isolated Codex profile')
        if '-m' in seen and '--model' in seen or '-s' in seen and '--sandbox' in seen:
            raise fa.Refused('Conflicting native aliases')
        sandbox = seen.get('--sandbox', seen.get('-s'))
        if sandbox is not None and sandbox not in ('read-only', 'workspace-write'):
            raise fa.Refused('Unsupported CLI sandbox mode')
        if seen.get('--dangerously-bypass-approvals-and-sandbox') and sandbox is not None:
            raise fa.Refused('Conflicting CLI sandbox options')


def check_runtime_isolation(plan, executables, home=None):
    """No automatic role can bind the manual session store or resume its threads.
    Credentials may be mounted as individual files or in a separate private runtime.
    This is a dispatch preflight, not a prompt convention or a folder-based exclusion.
    """
    home = Path.home() if home is None else Path(home)
    protected = [home/p for p in ('.codex/sessions', '.codex/archived_sessions',
        '.codex/app-server-control', '.codex/app-server-daemon', '.claude/sessions', '.claude/projects')]
    roles = [plan['integration']['reviewer']]
    for block in plan['blocks']:
        for profile in block['profiles']:
            roles.extend((profile['developer'], profile['reviewer']))
    if not isinstance(executables, dict):
        raise fa.Refused('Native executable pins required')
    pins = {p: Path(v['source']).resolve() for p, v in executables.items()}
    checked = set()
    for role in roles:
        argv = effective_arguments(role)
        provider = role['provider']
        pin = executables.get(provider)
        if not isinstance(pin, dict) or argv[0] != pin.get('argv0'):
            raise fa.Refused('Executable must match operator native pin')
        source_path = Path(pin['source'])
        if source_path.is_symlink() or not source_path.is_absolute() or not Path(argv[0]).is_absolute():
            raise fa.Refused('Native executable needs absolute nonsymlink source')
        if provider not in checked:
            if file_sha(source_path) != pin.get('sha256'):
                raise fa.Refused('Native executable hash changed')
            checked.add(provider)
        native_arguments(role, argv)
        exact_mount = source_path == Path(argv[0]) and str(source_path).startswith('/usr/')
        for mount in role.get('runtime_mounts', []):
            source = Path(mount['source']).resolve()
            target = Path(mount['target'])
            if source == source_path.resolve() and target == Path(argv[0]) and mount.get('write', False) is False:
                exact_mount = True
            elif target == Path(argv[0]) or target in Path(argv[0]).parents or Path(argv[0]) in target.parents:
                raise fa.Refused('Runtime mount shadows pinned executable')
            if mount.get('write', False) and any(source == p or source in p.parents or p in source.parents for p in pins.values()):
                raise fa.Refused('Runtime cannot write pinned native executables')
            for live in protected:
                live = live.resolve()
                if source == live or source in live.parents or live in source.parents:
                    raise fa.Refused('Automatic runtime cannot expose manual CLI history or control sockets')
        if not exact_mount:
            raise fa.Refused('Pinned executable is not exposed read-only in sandbox')


class IsolatedSupervisor(fa.Supervisor):
    def run(self, claim, plan):
        try:
            check_runtime_isolation(plan, fa.read_private_json(self.config['native_profiles_file']))
        except (fa.Refused, OSError, ValueError, TypeError, KeyError):
            payload = {k: claim[k] for k in ('generation', 'token', 'version', 'plan_hash')}
            self.send(claim, 'release', dict(payload, outcome='blocked', error='runtime isolation preflight refused'))
            return {'status': 'policy_rejected', 'reason': 'runtime isolation preflight refused'}
        return super().run(claim, plan)


def collect(config, client=None, now=None):
    now = time.time() if now is None else now
    directory = fa.private_dir(config['state_dir'])
    lock = open(directory / 'signals.lock', 'a')
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'busy'}
        memory_path = directory / 'signals-state.json'
        memory = fa.read_private_json(memory_path) if memory_path.exists() else {}
        client = client or fa.Client(config['url'], fa.read_token(config['token_file']))
        report = {'sampled_at': now, 'scope': 'local-vps-sessions', 'activity': {}, 'capacity': {}}
        memory.setdefault('activity', {})
        try:
            boot, processes = process_table(config.get('proc_root', '/proc'))
            identity_path = Path(config['identity_file'])
            identity = json_file(identity_path, private=True) if identity_path.exists() else {}
            live_pids = descendants(processes, identity, boot)
        except (Unknown, OSError, ValueError):
            processes, live_pids = None, set()
        try:
            reports, reasons = capacity_reports(json_file(config['usage_file'], private=True), now,
                                                config.get('capacity_max_age_seconds', 300))
        except (OSError, ValueError):
            reports, reasons = [], {'claude': 'snapshot_unreadable', 'codex': 'snapshot_unreadable'}
        for agent in ('codex', 'claude'):
            prior = memory['activity'].get(agent, {})
            try:
                if processes is None:
                    raise Unknown('process_identity_scan_failed')
                if agent == 'codex':
                    value = codex_activity(config['codex_root'], now, prior)
                else:
                    value = claude_activity(config['claude_root'], now, processes, live_pids, prior,
                                            config.get('claude_projects_root'))
                memory['activity'][agent] = value
                if agent in reasons:
                    # Withdraw permission immediately on collector health failure,
                    # rather than leave an older allowed quota report usable. This
                    # is an unknown health observation, not a fabricated rejection.
                    raise Unknown('capacity_source_unknown:' + reasons[agent])
                diagnostic = dict(value)
                diagnostic.pop('open_turns', None)
                diagnostic.pop('live_sessions', None)
                report['activity'][agent] = diagnostic
            except (Unknown, OSError, ValueError, TypeError) as exc:
                value = {'state': 'busy', 'last_active_at': None}
                report['activity'][agent] = {'state': 'unknown',
                    'reason': str(exc) if isinstance(exc, Unknown) else 'unreadable_or_incompatible_source'}
            client.call('POST', '/api/activity/report', {'collector': config['collectors'][agent],
                'agent': agent, 'state': value['state'], 'last_active_at': value['last_active_at'],
                'observed_at': now})
        for value in reports:
            client.call('POST', '/api/activity/capacity', value)
            report['capacity'][value['provider']] = {'state': 'reported', 'observed_at': value['observed_at']}
        report['capacity'].update({p: {'state': 'unknown', 'reason': why} for p, why in reasons.items()})
        fa.write_private_json(memory_path, memory)
        fa.write_private_json(directory / 'last-signals.json', report)
        return report
    finally:
        lock.close()


def supervise(config_path, identity_path):
    config = fa.load_supervisor_config(config_path)
    path = Path(identity_path)
    fa.private_dir(path.parent)
    boot, processes = process_table()
    me = processes[os.getpid()]
    identity = {k: me[k] for k in ('pid', 'start', 'namespace')}
    identity['boot'] = boot
    # Serialize identity publication as well as the underlying supervisor tick.
    with open(path.with_suffix('.lock'), 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'busy'}
        fa.write_private_json(path, identity)
        try:
            if not config.get('signals_config'):
                raise fa.Refused('A current signal refresh is required before every supervisor tick')
            signals = collect(fa.read_private_json(config['signals_config']))
            if signals.get('status') == 'busy':
                return {'status': 'signals_busy', 'reason': 'another signal observation is in progress'}
            result = IsolatedSupervisor(config).tick()
            fa.write_private_json(path.parent / 'last-supervisor-result.json',
                                  {'completed_at': time.time(), 'result': result})
            return result
        finally:
            path.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('collect', 'supervise'))
    parser.add_argument('--config', required=True)
    parser.add_argument('--identity-file')
    args = parser.parse_args(argv)
    try:
        if args.command == 'collect':
            result = collect(fa.read_private_json(args.config))
        else:
            if not args.identity_file:
                raise fa.Refused('--identity-file required')
            result = supervise(args.config, args.identity_file)
        print(json.dumps(result, ensure_ascii=False))
        return {'offline': 3, 'recovery_required': 4, 'lease_lost': 4,
                'policy_rejected': 2, 'blocked': 2, 'exhausted': 2,
                'waiting_capacity': 2, 'capacity_reconciliation_required': 2}.get(result.get('status'), 0)
    except (fa.Refused, fa.Offline, fa.ApiError, OSError, ValueError, KeyError) as exc:
        # Never echo source content or credentials in errors.
        print(json.dumps({'status': 'blocked', 'error_type': type(exc).__name__}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
