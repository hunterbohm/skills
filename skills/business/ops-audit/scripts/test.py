#!/usr/bin/env python3
"""Executable contract tests (stdlib only).

Seam under test: `workspace.py plan <workspace> [--full]` prints the plan as chat text or exits non-zero on any
contract violation; `workspace.py step <workspace> <card> <status> --note ...` is the only writer of step status.
"""
import copy, http.server, json, os, shutil, socket, subprocess, sys, tempfile, threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / 'fixtures/roadmap.json').read_text())
STATE = json.loads((ROOT / 'fixtures/state.json').read_text())


def ws(*args): return subprocess.run([sys.executable, str(ROOT / 'scripts/workspace.py'), *map(str, args)], text=True, capture_output=True)
def workspace(directory, roadmap, state, name='w'):
    w = directory / name; w.mkdir(exist_ok=True)
    (w / 'roadmap.json').write_text(json.dumps(roadmap)); (w / 'state.json').write_text(json.dumps(state)); return w
def plan(directory, roadmap, state=STATE, *flags): return ws('plan', workspace(directory, roadmap, state), *flags)
REJECTED = []
def rejected(roadmap, why, reason, state=STATE): REJECTED.append((copy.deepcopy(roadmap), copy.deepcopy(state), why, reason))
def check_rejected(directory):
    """Run every rejected() case side by side, each in its own workspace: refused for the stated reason, not by a crash or another rule."""
    def check(numbered):
        number, (roadmap, state, why, reason) = numbered
        result = ws('plan', workspace(directory, roadmap, state, f'rejected-{number}'))
        assert result.returncode == 1 and result.stdout == '' and result.stderr.startswith('ERROR: ') and reason in result.stderr, (why, reason, result.stderr)
    with ThreadPoolExecutor(8) as pool: list(pool.map(check, enumerate(REJECTED)))


def changed(document, *path, value):
    """A copy of `document` with the value at `path` replaced."""
    result = node = copy.deepcopy(document)
    for key in path[:-1]: node = node[key]
    node[path[-1]] = value; return result
def refused(reason, *step):
    result = ws('step', *step)
    assert result.returncode == 1 and result.stdout == '' and result.stderr.startswith('ERROR: ') and reason in result.stderr, (step, reason, result.stderr)


def stub(directory, name, body):
    path = directory / name; path.write_text('#!/bin/sh\n' + body + '\n'); path.chmod(0o755); return path
def quiet_bin(directory):
    """The whole PATH for a probe, so it sees and starts only what a test plants, never the host's own CLIs."""
    directory.mkdir(exist_ok=True)
    stub(directory, 'systemctl', 'exit 3'); stub(directory, 'launchctl', 'exit 0'); stub(directory, 'docker', 'exit 0')
    for tool in ('touch', 'sleep'): (directory / tool).symlink_to(shutil.which(tool))
    return directory
def closed_port():
    s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close(); return port
def connections(home, bindir, json_out=True, **env):
    base = {k: v for k, v in os.environ.items() if k not in ('EXECUTOR_URL', 'EXECUTOR_MCP_URL')}
    base.update({'PATH': str(bindir), 'HOME': str(home), 'EXECUTOR_URL': f'http://127.0.0.1:{closed_port()}', **env})
    out = subprocess.run([sys.executable, str(ROOT / 'scripts/connections.py'), 'inventory', '--home', str(home), *(['--json'] if json_out else [])], text=True, capture_output=True, env=base, timeout=60)
    assert out.returncode == 0, out.stderr
    return out
def by_name(out): return {r['name']: r for r in json.loads(out.stdout) if r['kind'] != 'mcp'}
def health_server(code, location=None):
    """A loopback server answering every GET with `code`; records each path and whether credentials arrived."""
    seen = []
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get('Authorization'), self.headers.get('Cookie')))
            self.send_response(code)
            if location: self.send_header('Location', location)
            self.end_headers(); self.wfile.write(b'ok')
        def log_message(self, *a): pass
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
    return srv, seen


def main():
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)

        # The plan prints as chat text: main lane numbered and in order, then any-time steps, then holds.
        good = plan(d, FIXTURE); assert good.returncode == 0, good.stderr
        text = good.stdout
        first, second = FIXTURE['plan']['steps'][0], FIXTURE['plan']['steps'][1]
        assert text.index('1. ' + first['title']) < text.index('2. ' + second['title']) < text.index('Any time') < text.index('On hold')
        assert 'Next: needs your go' in text and 'Later' in text and text.index('Next: needs your go') < text.index('Later')
        for card in FIXTURE['cards']: assert card['id'] not in text, card['id']
        for word in ('WP-', 'UNKNOWN', 'verdict', 'causal', 'register'): assert word not in text, word
        assert first['do'][0] not in text and first['you_decide'] in text, 'the short plan is the title and the one decision per step'
        full = plan(d, FIXTURE, STATE, '--full'); assert full.returncode == 0, full.stderr
        for line in first['do'] + [first['you_decide'], first['done_when'], second['never']]: assert line in full.stdout, line
        assert '4 hours a month today, about $2,400 a year' in full.stdout
        assert 'not yet approved' in text
        # A focus names the audit's scope in the head line; extensions print as what the owner could add.
        assert 'If you add:' in text and 'a browser tool the agent can drive' in text, text
        focused = copy.deepcopy(FIXTURE); focused['focus'] = 'email triage'
        assert 'focused on email triage' in plan(d, focused).stdout
        bad = copy.deepcopy(FIXTURE); bad['extensions'] = [{'add': 'x'}]; rejected(bad, 'an extension names what it unlocks', 'extensions[0] missing unlocks')
        bad = copy.deepcopy(FIXTURE); bad['focus'] = 7; rejected(bad, 'focus is a string or null', 'focus must be')

        # Plan invariants are rejected before anything prints.
        bad = copy.deepcopy(FIXTURE); bad.pop('plan'); rejected(bad, 'missing plan', 'roadmap missing plan')
        bad = copy.deepcopy(FIXTURE); bad['plan'] = None; rejected(bad, 'complete roadmap needs a plan', 'complete roadmap needs a plan')
        bad = copy.deepcopy(FIXTURE); bad['plan']['steps'].pop(); rejected(bad, 'every card must be in a step', 'every card must appear')
        bad = copy.deepcopy(FIXTURE); bad['plan']['steps'].append(copy.deepcopy(bad['plan']['steps'][0])); rejected(bad, 'a card may appear once', 'appears more than once')
        bad = copy.deepcopy(FIXTURE); bad['plan']['steps'][0]['card'] = 'ghost'; rejected(bad, 'a step must name a card', 'does not name a card')
        bad = copy.deepcopy(FIXTURE); bad['plan']['steps'][0], bad['plan']['steps'][1] = bad['plan']['steps'][1], bad['plan']['steps'][0]; rejected(bad, 'first main step must be first_move', 'must be first_move')
        bad = copy.deepcopy(FIXTURE); bad['first_automation'] = None; bad['first_automation_reason'] = 'none'; rejected(bad, 'an automation step needs first_automation', 'first_automation must be the first automation step')
        bad = copy.deepcopy(FIXTURE); bad['plan']['steps'][0]['lane'] = 'side'; rejected(bad, 'lane is main or parallel', 'lane must be main or parallel')
        bad = copy.deepcopy(FIXTURE); bad['plan']['steps'][0]['do'] = []; rejected(bad, 'a step needs one to three do lines', 'do needs one to three lines')
        bad = copy.deepcopy(FIXTURE); bad['plan']['steps'][0]['do'] = ['a', 'b', 'c', 'd']; rejected(bad, 'a step needs one to three do lines', 'do needs one to three lines')
        bad = copy.deepcopy(FIXTURE); bad['plan']['steps'][0]['title'] = ''; rejected(bad, 'a step needs a title', 'title must be')
        bad = copy.deepcopy(FIXTURE); bad['plan']['steps'][0]['lane'] = 'parallel'; rejected(bad, 'first_move must sit in the main lane', 'must be first_move')
        bad = copy.deepcopy(FIXTURE)
        for step in bad['plan']['steps']: step['lane'] = 'parallel'
        rejected(bad, 'a plan needs a main lane', 'at least one main-lane step')
        # Everything may stay by hand: a plan of holds alone has no order and no first move.
        kept = copy.deepcopy(FIXTURE); kept.update(first_move=None, first_automation=None, first_automation_reason='The owner keeps all of it.')
        for card in kept['cards']: card['verdict'] = 'keep human'
        for step in kept['plan']['steps']: step['lane'] = 'parallel'
        result = plan(d, kept); assert result.returncode == 0 and 'In order' not in result.stdout and result.stdout.count('[On hold]') == len(kept['cards']), result
        rejected(changed(kept, 'first_move', value=kept['cards'][0]['id']), 'a hold is not a first move', 'a plan of holds has no first_move')
        for key, base, reason in (('first_move', kept, 'a plan of holds has no first_move'), ('first_move', FIXTURE, 'must be first_move'), ('first_automation', FIXTURE, 'must be the first automation step'), ('first_automation', kept, 'names a card that is not an automation step')):
            rejected(changed(changed(base, key, value='ghost'), 'first_automation_reason', value=None if key == 'first_automation' else base['first_automation_reason']), f'{key} names a real step', reason)
        rejected(changed(FIXTURE, 'first_move', value=None), 'a plan in order starts with first_move', 'the first main-lane step must be first_move')
        manual = copy.deepcopy(FIXTURE); manual['cards'][1]['verdict'] = 'leverage move'; manual['cards'][1]['intervention'] = 'leverage move'
        manual['first_automation'] = None; manual['first_automation_reason'] = 'No safe automation has evidence yet.'
        result = plan(d, manual); assert result.returncode == 0 and 'No safe automation has evidence yet.' in result.stdout

        # Card and roadmap contracts hold.
        for key in ('roadmap_id', 'business', 'date', 'revision', 'incomplete', 'stopping_point', 'consent', 'exclusions', 'cards', 'first_move', 'first_automation', 'first_automation_reason', 'owner_approval'):
            bad = copy.deepcopy(FIXTURE); bad.pop(key); rejected(bad, f'missing {key}', f'roadmap missing {key}')
        for key in ('id', 'version', 'action', 'hours_per_month', 'hourly_value', 'annual_labor_value', 'causal_path', 'evidence', 'existing_coverage', 'gaps', 'approval', 'intervention', 'diagnosis', 'proof', 'verdict'):
            bad = copy.deepcopy(FIXTURE); bad['cards'][0].pop(key); rejected(bad, f'missing card {key}', f'card missing {key}')
        bad = copy.deepcopy(FIXTURE); bad['cards'][0]['annual_labor_value'] = 1; rejected(bad, 'derived cost must agree', 'derived cost inconsistent')
        bad = copy.deepcopy(FIXTURE); bad['cards'][0]['hours_per_month'] = None; rejected(bad, 'annual must be null when hours unknown', 'annual_labor_value must be null')
        bad = copy.deepcopy(FIXTURE); bad['cards'][0]['evidence'][0]['label'] = 'guess'; rejected(bad, 'evidence label', 'evidence[0].label is invalid')
        bad = copy.deepcopy(FIXTURE); bad['cards'][0]['approval'] = {'required': True, 'approver': None, 'gate': None}; rejected(bad, 'required approval names approver and gate', 'approval.approver must be')
        bad = copy.deepcopy(FIXTURE); bad['roadmap_id'] = 'id with spaces'; rejected(bad, 'identifier', 'roadmap_id must contain only')

        # An incomplete audit prints the stopping point and carries no plan.
        partial = copy.deepcopy(FIXTURE); partial.update({'business': 'unknown', 'incomplete': True, 'stopping_point': 'consent interview', 'cards': [], 'plan': None, 'first_move': None, 'first_automation': None, 'first_automation_reason': None})
        pstate = copy.deepcopy(STATE); pstate.update({'incomplete': True, 'stopped_at': 'consent interview'})
        result = plan(d, partial, pstate); assert result.returncode == 0 and 'consent interview' in result.stdout and '1. ' not in result.stdout
        partial['plan'] = FIXTURE['plan']; rejected(partial, 'incomplete roadmap cannot carry a plan', 'incomplete roadmap cannot carry a plan', pstate)

        # State must match the roadmap and keep its own contract.
        stale = copy.deepcopy(STATE); stale['revision'] = 2; stale['changes'] = [{'revision': 2, 'date': 'x', 'summary': 'y'}]; rejected(FIXTURE, 'revision mismatch', 'identity or revision differ', stale)
        wrong = copy.deepcopy(STATE); wrong['steps'] = {'meeting-actions': {'status': 'live', 'note': 'x', 'date': 'y'}}; rejected(FIXTURE, 'unknown status', 'is not a step status', wrong)
        wrong = copy.deepcopy(STATE); wrong['steps'] = {'report-format': {'status': 'done', 'note': 'x', 'date': 'y'}}; rejected(FIXTURE, 'a hold cannot be done', 'is not a hold status', wrong)
        malformed = copy.deepcopy(STATE); malformed['changes'] = [{'revision': 1, 'date': 'x', 'summary': 'y'}]; rejected(FIXTURE, 'change revision', 'changes[0].revision must be', malformed)
        for key in ('changes', 'steps'):
            malformed = copy.deepcopy(STATE); malformed.pop(key); rejected(FIXTURE, key, f'state missing {key}', malformed)

        # A revision with no change entry, or a malformed evidence entry, is rejected.
        rev = copy.deepcopy(FIXTURE); rev['revision'] = 3; rstate = copy.deepcopy(STATE); rstate['revision'] = 3; rstate['changes'] = [{'revision': 2, 'date': 'x', 'summary': 'y'}]
        rejected(rev, 'one change entry per revision', 'exactly one entry per revision', rstate)
        rstate['changes'].append({'revision': 3, 'date': 'x', 'summary': 'z'}); assert plan(d, rev, rstate).returncode == 0
        bad_ev = copy.deepcopy(STATE); bad_ev['evidence'] = [1, 'x']; rejected(FIXTURE, 'evidence items', 'evidence[0] must be an object', bad_ev)
        # Every other rule in the contract, one broken value each.
        for path, value, reason in (
            (('cards', 0, 'hours_per_month'), -1, 'hours_per_month must be a non-negative number'),
            (('cards', 0, 'evidence'), {}, 'card.evidence must be an array'),
            (('cards', 0, 'existing_coverage', 'outputs'), 'none', 'existing_coverage.outputs must be an array'),
            (('cards', 0, 'gaps'), 'none', 'card.gaps must be an array'),
            (('cards', 0, 'approval', 'required'), 'yes', 'approval.required must be boolean'),
            (('cards', 0, 'approval'), {'required': False, 'approver': 'Owner', 'gate': None}, 'must have null approver and gate'),
            (('cards', 0, 'intervention'), 'magic', 'card.intervention is invalid'),
            (('cards', 0, 'verdict'), 'magic', 'card.verdict is invalid'),
            (('cards', 1), FIXTURE['cards'][0], 'duplicate card id'),
            (('cards',), {}, 'cards must be an array'),
            (('cards',), [], 'complete roadmap needs cards'),
            (('plan', 'steps'), [], 'plan.steps must be a non-empty array'),
            (('consent',), {}, 'consent and exclusions must be arrays'),
            (('extensions',), {'add': 'x', 'unlocks': 'y'}, 'extensions must be an array'),
            (('incomplete',), 'no', 'incomplete must be boolean'),
            (('stopping_point',), 'the interview', 'stopping_point must be null'),
            (('first_automation_reason',), 'none needed', 'first_automation_reason must be empty'),
        ): rejected(changed(FIXTURE, *path, value=value), reason, reason)
        hold = next(i for i, s in enumerate(FIXTURE['plan']['steps']) if s['card'] == 'report-format')
        rejected(changed(FIXTURE, 'plan', 'steps', hold, 'lane', value='main'), 'a hold never waits in the main lane', 'is a hold and must sit in the parallel lane')
        partial['plan'] = None
        for key, value, reason in (('stopping_point', None, 'incomplete roadmap needs stopping_point'), ('first_move', 'meeting-actions', 'cannot claim a first move'), ('first_automation_reason', 'none', 'cannot claim an automation reason')):
            rejected(changed(partial, key, value=value), reason, reason, pstate)
        for path, value, reason in ((('consent',), {}, 'state.consent must be an array'), (('incomplete',), 'no', 'state.incomplete must be boolean'), (('steps', 'ghost'), {'status': 'done', 'note': 'x', 'date': 'y'}, 'state.steps.ghost names no card')):
            rejected(FIXTURE, reason, reason, changed(STATE, *path, value=value))
        old = copy.deepcopy(rev); old['owner_approval'] = {'roadmap_id': FIXTURE['roadmap_id'], 'roadmap_revision': 1, 'approved_by': 'Owner', 'approved_at': '2026-08-31'}
        rejected(old, 'an approval binds one revision', 'must bind current roadmap identity and revision', rstate)
        # The two files may not tell different stories.
        rejected(FIXTURE, 'one file incomplete', 'disagree on whether the audit is incomplete', changed(STATE, 'incomplete', value=True))
        signed = {'roadmap_id': FIXTURE['roadmap_id'], 'roadmap_revision': FIXTURE['revision'], 'approved_by': 'Owner', 'approved_at': '2026-08-31'}
        rejected(changed(FIXTURE, 'owner_approval', value=signed), 'one file approved', 'carry different approvals')
        rejected(rev, 'one change entry per revision', 'exactly one entry per revision', changed(rstate, 'changes', value=rstate['changes'] * 2))
        check_rejected(d)

        # No step moves on an unapproved plan; steps move forward only, in plan order, on the owner's recorded words.
        refused('the plan is not approved', workspace(d, FIXTURE, STATE, 'unapproved'), 'meeting-actions', 'approved', '--note', 'no approval yet')
        refused('the audit is incomplete', workspace(d, partial, pstate, 'partial'), 'meeting-actions', 'approved', '--note', 'no plan yet')
        APPROVAL = {'roadmap_id': FIXTURE['roadmap_id'], 'roadmap_revision': FIXTURE['revision'], 'approved_by': 'Owner', 'approved_at': '2026-08-31'}
        approved = copy.deepcopy(FIXTURE); approved['owner_approval'] = APPROVAL
        astate = copy.deepcopy(STATE); astate['owner_approval'] = APPROVAL
        w = workspace(d, approved, astate, 'steps')
        assert 'approved by Owner on 2026-08-31' in ws('plan', w).stdout, 'the head line names the approval'
        refused('pass --note', w, 'meeting-actions', 'approved')
        refused('card is not a step', w, 'ghost', 'approved', '--note', 'x')
        refused('earlier main-lane steps', w, 'lead-follow-up', 'approved', '--note', 'too early')
        refused('one status forward', w, 'meeting-actions', 'done', '--note', 'skipping approval')
        out = ws('step', w, 'meeting-actions', 'approved', '--note', 'Owner said go in chat, 2026-09-02'); assert out.returncode == 0, out.stderr
        assert 'Approved, in progress' in out.stdout, 'a step change prints the plan'
        assert json.loads((w / 'state.json').read_text())['steps']['meeting-actions']['note'] == 'Owner said go in chat, 2026-09-02'
        assert ws('step', w, 'meeting-actions', 'done', '--note', 'Page made; seven actions moved; page reopened and read.').returncode == 0
        refused('one status forward', w, 'meeting-actions', 'approved', '--note', 'backwards')
        after = ws('plan', w).stdout; assert f"1. {first['title']}  [Done]" in after and f"2. {second['title']}  [Next: needs your go]" in after
        assert ws('step', w, 'lead-follow-up', 'approved', '--note', 'Owner approved the draft job, 2026-09-03').returncode == 0
        assert 'Running' in ws('step', w, 'lead-follow-up', 'done', '--note', 'Draft job runs on the owner cron; switch off with the cron toggle.').stdout
        refused('pass --note', w, 'report-format', 'ended')
        assert ws('step', w, 'report-format', 'ended', '--note', 'Owner: two cycles done, decide now').returncode == 0
        refused('is not a move status', w, 'calendar-prep-check', 'live', '--note', 'x')
        # An ended hold that the owner now hands over: the old status has no meaning for a move, and the refusal says what to do.
        moved = changed(approved, 'cards', 3, 'verdict', value='leverage move'); ended = json.loads((w / 'state.json').read_text())
        out = ws('plan', workspace(d, moved, ended, 'moved')); assert out.returncode == 1 and 'into or out of a hold, delete its entry' in out.stderr, out
        ended['steps'].pop('report-format'); assert ws('plan', workspace(d, moved, ended, 'moved')).returncode == 0
        # Recording a step leaves the file's permissions, and a link to it, as they were.
        linked = workspace(d, approved, astate, 'linked'); real = d / 'real-state.json'; (linked / 'state.json').rename(real); real.chmod(0o664); (linked / 'state.json').symlink_to(real)
        assert ws('step', linked, 'meeting-actions', 'approved', '--note', 'go').returncode == 0
        assert (linked / 'state.json').is_symlink() and real.stat().st_mode & 0o777 == 0o664 and '"go"' in real.read_text()
        assert json.loads((w / 'state.json').read_text())['revision'] == 1, 'status changes do not touch the plan revision'

        # Harness discovery finds known stores by convention and unknown session folders by shape; metadata only.
        home = d / 'home'; (home / '.claude/projects/-p').mkdir(parents=True); (home / '.codex/sessions/2026/09/01').mkdir(parents=True); (home / '.mystery/sessions').mkdir(parents=True); (home / '.mutagen/sessions').mkdir(parents=True)
        shutil.copy(ROOT / 'fixtures/sessions/claude-projects/-Users-owner-proj/11111111-aaaa-bbbb-cccc-000000000001.jsonl', home / '.claude/projects/-p/a.jsonl')
        shutil.copy(ROOT / 'fixtures/sessions/codex-sessions/2026/09/01/rollout-2026-09-01T10-00-00-0000.jsonl', home / '.codex/sessions/2026/09/01/r.jsonl')
        for i in range(3): (home / f'.mystery/sessions/s{i}.jsonl').write_text('{"role":"user","content":"OWNER-WORDS"}\n'); (home / f'.mutagen/sessions/m{i}.json').write_text('{}')
        inv = subprocess.run([sys.executable, str(ROOT / 'scripts/harnesses.py'), 'inventory', '--home', str(home), '--json'], text=True, capture_output=True)
        assert inv.returncode == 0, inv.stderr
        rows = {r['harness']: r for r in json.loads(inv.stdout)}
        assert rows['claude-code']['files'] == 1 and rows['codex']['files'] == 1 and rows['unknown']['root'].endswith('.mystery/sessions'), rows
        assert '.mutagen' not in inv.stdout, 'sync tooling is not an agent'
        assert all(k in rows['codex'] for k in ('bytes', 'oldest', 'newest')), rows['codex']
        assert 'OWNER-WORDS' not in inv.stdout, 'inventory reads no content'
        # A store rooted at the home directory (aider) must not silence unknown-harness discovery; brackets in home are fine.
        (home / '.aider.chat.history.md').write_text('#### hi\n')
        inv2 = json.loads(subprocess.run([sys.executable, str(ROOT / 'scripts/harnesses.py'), 'inventory', '--home', str(home), '--json'], text=True, capture_output=True).stdout)
        assert {r['harness'] for r in inv2} >= {'aider', 'unknown', 'claude-code'}, inv2
        bhome = d / 'H[x]'; shutil.copytree(home, bhome)
        inv3 = json.loads(subprocess.run([sys.executable, str(ROOT / 'scripts/harnesses.py'), 'inventory', '--home', str(bhome), '--json'], text=True, capture_output=True).stdout)
        assert any(r['harness'] == 'claude-code' for r in inv3), 'bracketed home must still be scanned'
        # Depth 3 under a dot directory is the last level reported, whatever the folder name's case; depth 4 is not opened.
        deep = d / 'deep'
        for rel in ('.tool/a/b/Sessions', '.tool/a/b/c/sessions'):
            (deep / rel).mkdir(parents=True)
            for i in range(3): (deep / rel / f'{i}.jsonl').write_text('{}')
        inv4 = json.loads(subprocess.run([sys.executable, str(ROOT / 'scripts/harnesses.py'), 'inventory', '--home', str(deep), '--json'], text=True, capture_output=True).stdout)
        assert [Path(r['root']).relative_to(deep).as_posix() for r in inv4] == ['.tool/a/b/Sessions'], inv4
        # An unknown agent that files sessions by day is found; an editor's file history and macOS's ._ files are not sessions.
        odd = d / 'odd'
        for rel in ('.dayagent/sessions/2026/09/01', '.dashes/sessions/2026-09-01', '.editor/history/h1', '.keeper/history/2026/backups', '.mac/sessions'):
            (odd / rel).mkdir(parents=True)
            for i in range(3): (odd / rel / f"{'._' if 'mac' in rel else ''}{i}.json").write_text('{}')
        for i in range(3): (odd / f'.folders/sessions/2026/09/{i}.json').mkdir(parents=True); (odd / '.links/sessions').mkdir(parents=True, exist_ok=True); (odd / f'.links/sessions/{i}.json').symlink_to(odd / 'gone')
        inv5 = subprocess.run([sys.executable, str(ROOT / 'scripts/harnesses.py'), 'inventory', '--home', str(odd), '--json'], text=True, capture_output=True)
        assert inv5.returncode == 0 and [(Path(r['root']).relative_to(odd).as_posix(), r['files']) for r in json.loads(inv5.stdout)] == [('.dashes/sessions', 3), ('.dayagent/sessions', 3)], inv5
        # A remote login banner before the JSON must not break the remote inventory.
        fake = d / 'bin'; fake.mkdir(); (fake / 'ssh').write_text('#!/bin/sh\necho "[2026-09-02 09:00] Welcome to acme-build-01"\ncat >/dev/null\necho \'[{"harness":"codex","root":"/r","format":"jsonl","files":1,"bytes":10,"oldest":"2026-01-01","newest":"2026-01-02"}]\'\n'); (fake / 'ssh').chmod(0o755)
        env = dict(os.environ, PATH=f"{fake}:{os.environ['PATH']}")
        rem = subprocess.run([sys.executable, str(ROOT / 'scripts/harnesses.py'), 'inventory', '--host', 'acme-build-01'], text=True, capture_output=True, env=env)
        assert rem.returncode == 0 and 'codex' in rem.stdout and ' jsonl ' in rem.stdout, 'the table marks each format: mining.md reads it there. ' + rem.stderr + rem.stdout

        # A dropped connection is silent: without a keepalive ssh waits until the inventory's whole time limit has passed.
        (fake / 'ssh').write_text('#!/bin/sh\ncat >/dev/null\ncase "$*" in *"ServerAliveInterval=5 -o ServerAliveCountMax=4 "*) echo "[]";; *) exit 255;; esac\n')
        for script in ('harnesses.py', 'connections.py'):
            rem = subprocess.run([sys.executable, str(ROOT / 'scripts' / script), 'inventory', '--host', 'acme-build-01'], text=True, capture_output=True, env=env)
            assert rem.returncode == 0, f'{script} --host gives ssh no keepalive'

        # sshd runs a command without a login: a CLI that only the profile puts on PATH must still be listed.
        away = d / 'away'; away.mkdir(); bare = quiet_bin(d / 'bare'); (bare / 'python3').symlink_to(sys.executable); brew = d / 'brew'; brew.mkdir(); stub(brew, 'composio', 'exit 0')
        (away / '.profile').write_text(f'PATH="{brew}:{bare}"\necho "[1] Welcome"\n')
        stub(fake, 'ssh', f'while [ "$1" = -o ]; do shift 2; done; shift\nexec env -i HOME="{away}" SHELL=/bin/sh PATH="{bare}" /bin/sh -c "$*"')
        rem = subprocess.run([sys.executable, str(ROOT / 'scripts/connections.py'), 'inventory', '--host', 'acme-build-01'], text=True, capture_output=True, env=env)
        assert 'composio     signed in' in rem.stdout, rem.stdout + rem.stderr

        # The connections inventory names connector CLIs, MCP servers per harness, and secret stores, by name and sign-in state only.
        chome = d / 'chome'; (chome / '.codex').mkdir(parents=True); (chome / '.config/opencode').mkdir(parents=True)
        (chome / '.claude.json').write_text(json.dumps({'mcpServers': {'gmail': {'command': 'x', 'env': {'TOKEN': 'sekrit-value-123'}}}}))
        (chome / '.codex/config.toml').write_text('[mcp_servers.linear]\ncommand = "x"\n[mcp_servers.notion]\ncommand = "y"\n')
        (chome / '.config/opencode/opencode.json').write_text(json.dumps({'mcp': {'exa': {'type': 'remote', 'url': 'https://example.com/mcp?key=sekrit-value-123'}}}))
        cbin = quiet_bin(d / 'cbin')
        stub(cbin, 'composio', 'echo "{\\"email\\":\\"owner@example.com\\"}"')
        stub(cbin, 'gog', 'echo "no token" >&2; exit 1')
        con = connections(chome, cbin)
        rows = json.loads(con.stdout); by = {(r['kind'], r['name']): r for r in rows}
        assert by[('cli', 'composio')]['status'] == 'signed in' and by[('cli', 'gog')]['status'] == 'present, not signed in', rows
        assert by[('mcp', 'gmail')]['harness'] == 'claude-code' and by[('mcp', 'linear')]['harness'] == 'codex' and by[('mcp', 'exa')]['harness'] == 'opencode', rows
        assert 'sekrit-value-123' not in con.stdout and 'owner@example.com' not in con.stdout, 'inventory prints names and states, never values'
        assert not any(r['name'] == 'xurl' for r in rows), 'absent CLIs are not listed'
        assert not any(r['kind'] == 'service' for r in rows), 'no Executor or Agent Vault planted, none listed'
        stub(cbin, 'composio', 'exit 1')
        assert by_name(connections(chome, cbin))['composio']['status'] == 'present, not signed in', 'a legacy Composio install that lost its sign-in still shows'

        # A state is only as good as the question. gcloud and op exit 0 with no account at all, gh may answer on stderr, Bitwarden's
        # `status` exits 0 either way, no known stripe, himalaya or xurl command tells signed in from signed out, Infisical's status
        # command starts a sign-in, and `slack` may be the desktop app.
        sbin = quiet_bin(d / 'sbin')
        for name, body in (('gcloud', ''), ('op', 'echo owner@example.com'), ('gh', 'echo "Logged in" >&2'), ('bw', '[ "$1 $2" != "login --check" ]'), ('stripe', 'touch "$0.ran"'), ('himalaya', 'touch "$0.ran"'), ('xurl', 'touch "$0.ran"'), ('infisical', 'touch "$0.ran"'), ('slack', 'touch "$0.ran"')): stub(sbin, name, body)
        states = {n: r['status'] for n, r in by_name(connections(chome, sbin)).items()}
        assert states == {'gcloud': 'present, not signed in', 'op': 'signed in', 'gh': 'signed in', 'bw': 'present, not signed in', 'stripe': 'present, state unknown', 'himalaya': 'present, state unknown', 'xurl': 'present, state unknown', 'infisical': 'present, state unknown', 'slack': 'present, state unknown'}, states
        stub(sbin, 'gcloud', 'echo owner@example.com'); stub(sbin, 'op', '')
        assert [r['status'] for n, r in sorted(by_name(connections(chome, sbin)).items()) if n in ('gcloud', 'op')] == ['signed in', 'present, not signed in']
        assert not list(sbin.glob('*.ran')), 'a CLI whose state cannot be told is not started'
        # These two say that nobody is signed in and still exit 0.
        wbin = quiet_bin(d / 'wbin')
        for name, signed_out, signed_in in (('gog', 'echo "No tokens stored" >&2', 'echo owner@example.com'),
                                            ('wrangler', 'echo "You are not authenticated. Please run wrangler login."', 'echo "You are logged in with an OAuth Token"')):
            for body, status in ((signed_out, 'present, not signed in'), (signed_in, 'signed in')):
                stub(wbin, name, body); assert by_name(connections(chome, wbin))[name]['status'] == status, (name, body)
        for bad in ('http://127.0.0.1:port', 'http://[::1'): assert 'executor' not in by_name(connections(chome, sbin, EXECUTOR_URL=bad)), 'an address that cannot be read is no service, not a crash'

        # MCP servers: Claude Code also keeps them per project, and a server's own settings are not servers.
        mhome = d / 'mhome'; (mhome / '.hermes').mkdir(parents=True); mbin = quiet_bin(d / 'mbin')
        mail = {'mcpServers': {'mail': {'command': 'x'}, 'crm': {'command': 'x'}}}
        (mhome / '.claude.json').write_text(json.dumps({'mcpServers': {'mail': {'command': 'x'}}, 'projects': {'/a': mail, '/b': mail, '/c': {'mcpServers': {'shop': {}}}, '/d': {}}}))
        (mhome / '.claude').mkdir(); (mhome / '.claude/settings.json').write_text(json.dumps({'mcpServers': {'ghost': {}}}))  # Claude Code loads no servers from this file
        (mhome / '.hermes/config.yaml').write_text('model: x\nmcp_servers:  # tools\n  notion:\n    env:\n      TOKEN: sekrit\n\n  # paused\n  "linear": {command: x}\nother:\n  thing:\n')
        found = [(r['harness'], r['name'], r['status']) for r in json.loads(connections(mhome, mbin).stdout)]
        assert found == [('claude-code', 'mail', 'configured'), ('claude-code', 'crm', 'configured in 2 projects'), ('claude-code', 'shop', 'configured in 1 project'),
                         ('hermes', 'linear', 'configured'), ('hermes', 'notion', 'configured')], found
        toml = d / 'old.toml'; toml.write_text('[mcp_servers.notion]\ncommand = "x"\n[mcp_servers.notion.env]\nTOKEN = "sekrit"\n[mcp_servers."my crm"]\ncommand = "x"\n')
        old = subprocess.run([sys.executable, '-c', 'import sys; sys.modules["tomllib"] = None; import connections; print(connections.mcp_names(sys.argv[1], "toml:mcp_servers"))', str(toml)], cwd=ROOT / 'scripts', text=True, capture_output=True)
        assert old.stdout == "['my crm', 'notion']\n", ('Python before 3.11 has no TOML reader', old)

        # Status checks run side by side: each of these two CLIs answers only once the other has started.
        pbin = quiet_bin(d / 'pbin')
        for one, other in (('gh', 'glab'), ('glab', 'gh')): stub(pbin, one, f'touch "{pbin}/{one}.up"; while [ ! -e "{pbin}/{other}.up" ]; do sleep 0.05; done')
        both = by_name(connections(chome, pbin))
        assert both['gh']['status'] == both['glab']['status'] == 'signed in', both

        # A self-hosted Executor shows as a service from its health endpoint, its Docker container, or its CLI.
        ebin = quiet_bin(d / 'ebin')
        srv, seen = health_server(200)
        try:
            row = by_name(connections(chome, ebin, EXECUTOR_URL=f'http://127.0.0.1:{srv.server_port}'))['executor']
            assert row['kind'] == 'service' and row['status'] == 'running' and row['where'] == '$EXECUTOR_URL', row
            assert seen == [('/health', None, None)], seen
            seen.clear()
            leaky = f'http://owner:sekrit-pass@127.0.0.1:{srv.server_port}/org/acme/mcp?key=sekrit-value-123'
            out = connections(chome, ebin, EXECUTOR_MCP_URL=leaky)
            row = by_name(out)['executor']
            assert row['status'] == 'running' and row['where'] == '$EXECUTOR_MCP_URL', row
            assert seen == [('/health', None, None)], 'the probe drops path, query and user info and sends no credentials'
            for word in ('sekrit', 'owner', '/org/acme'): assert word not in out.stdout, word
        finally: srv.shutdown(); srv.server_close()
        srv, seen = health_server(503)
        try: assert by_name(connections(chome, ebin, EXECUTOR_URL=f'http://127.0.0.1:{srv.server_port}'))['executor']['status'] == 'reachable, health unknown'
        finally: srv.shutdown(); srv.server_close()
        login, login_seen = health_server(200)
        redir, _ = health_server(302, location=f'http://127.0.0.1:{login.server_port}/signin')
        try:
            row = by_name(connections(chome, ebin, EXECUTOR_URL=f'http://127.0.0.1:{redir.server_port}'))['executor']
            assert row['status'] == 'reachable, health unknown', row
            assert login_seen == [], 'redirects must not be followed off-origin'
        finally:
            redir.shutdown(); redir.server_close()
            login.shutdown(); login.server_close()
        stub(ebin, 'docker', '[ "$1" = ps ] && echo executor')
        row = by_name(connections(chome, ebin))['executor']
        assert row['status'] == 'container up, not reachable' and row['where'] == 'docker container', row
        stub(ebin, 'docker', 'exit 1'); stub(ebin, 'executor', 'touch "$0.ran"')
        row = by_name(connections(chome, ebin))['executor']
        assert row['status'] == 'installed, not running' and row['where'] == 'cli on PATH', row
        assert not (ebin / 'executor.ran').exists(), 'the Executor CLI is detected, never run'
        assert 'service executor' in connections(chome, ebin, json_out=False).stdout, 'the chat table lists services'

        # An Agent Vault broker shows from its CLI sign-in and its systemd or launchd service; the secret wrapper is never run.
        vbin = quiet_bin(d / 'vbin')
        stub(vbin, 'agent-vault', 'echo "$@" >> "$0.calls"; echo owner@example.com')
        stub(vbin, 'systemctl', '[ "$1" = --user ] && [ "$4" = agent-vault.service ] && exit 0; exit 3')
        stub(vbin, 'secrets', 'touch "$0.ran"')
        out = connections(chome, vbin); rows = by_name(out)
        assert rows['agent-vault']['status'] == 'running, signed in' and rows['agent-vault']['where'].startswith('systemd service'), rows['agent-vault']
        assert (vbin / 'agent-vault.calls').read_text() == 'account whoami\n', 'only the read-only whoami runs'
        assert 'owner@example.com' not in out.stdout, 'sign-in identity is never printed'
        assert rows['secrets']['status'] == 'present' and not (vbin / 'secrets.ran').exists(), 'the secret wrapper is detected, never run'
        stub(vbin, 'agent-vault', 'exit 1'); stub(vbin, 'systemctl', 'exit 3')
        assert by_name(connections(chome, vbin))['agent-vault']['status'] == 'not running, not signed in'
        lbin = quiet_bin(d / 'lbin'); stub(lbin, 'launchctl', 'printf "PID\\tStatus\\tLabel\\n412\\t0\\tcom.example.agent-vault\\n"')
        row = by_name(connections(chome, lbin))['agent-vault']
        assert row['status'] == 'running' and row['where'] == 'launchd service', row
        stub(lbin, 'launchctl', 'printf "PID\\tStatus\\tLabel\\n-\\t0\\tcom.example.agent-vault\\n"')
        assert 'agent-vault' not in by_name(connections(chome, lbin)), 'a loaded but stopped launchd job with no CLI is not a broker'

        # Digests are bounded and redacted; the self-test covers every parser.
        assert subprocess.run([sys.executable, str(ROOT / 'scripts/digest.py'), '--self-test'], text=True, capture_output=True).returncode == 0

        # The example plan avoids audit vocabulary; agents copy the example.
        banned = ('register', 'migration', 'consented', 'read-back', 'read back', 'waypoint', 'canonical', 'causal', 'verdict', 'intervention', 'idempotency', 'truncated', 'leverage move', 'keep human')
        plan_text = ' '.join(' '.join([s['title'], *s['do'], s['you_decide'], s['done_when'], s['never'] or '']) for s in FIXTURE['plan']['steps']).lower()
        for word in banned: assert word not in plan_text, word
    print('ops-audit tests passed')


if __name__ == '__main__':
    main()
