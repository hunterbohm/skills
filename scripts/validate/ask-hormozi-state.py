#!/usr/bin/env python3
"""Exercise package replacement and unsafe state paths using disposable data."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

SOURCE = Path(__file__).resolve().parents[2] / 'skills/business/ask-hormozi/scripts/ledger.py'

with tempfile.TemporaryDirectory(prefix='ask-hormozi-state-') as tmp:
    base = Path(tmp)
    package = base / 'installation/skills/ask-hormozi'
    def install():
        (package / 'scripts').mkdir(parents=True)
        (package / 'SKILL.md').write_text('# Disposable skill fixture\n')
        shutil.copy2(SOURCE, package / 'scripts/ledger.py')
    install()
    env = {**os.environ, 'XDG_CONFIG_HOME': str(base / 'config')}
    env.pop('ASK_HORMOZI_ADVISORY_ROOT', None)
    def run(*args, overrides=None, ok=True, stdin=None):
        result = subprocess.run(['python3', str(package / 'scripts/ledger.py'), *args], input=stdin,
                                env={**env, **(overrides or {})}, capture_output=True, text=True)
        assert (result.returncode == 0) == ok, (args, result.stdout, result.stderr)
        return result
    data = base / 'business-memory'
    run('root', '--set', str(data))
    run('init', 'fictional-roofing', '--business', 'Fictional Roofing')
    run('append', 'fictional-roofing', '--branch', 'advise', '--summary', 'First advice',
        '--model', 'offer=Roof replacements', '--action', 'Check margin')
    state = data / 'fictional-roofing/advisory.json'
    config = base / 'config/ask-hormozi/config.json'
    state_before, config_before = state.read_bytes(), config.read_bytes()
    # Model an installer replacing the package, not touching external user data.
    shutil.rmtree(package)
    install()
    opened = json.loads(run('open', 'fictional-roofing').stdout)
    assert opened['model']['offer'] == 'Roof replacements'
    assert opened['_open_prescriptions'][0]['action'] == 'Check margin'
    assert state.read_bytes() == state_before and config.read_bytes() == config_before
    # Neither a second start nor a moved folder may replace or hide saved history.
    run('init', 'fictional-roofing', ok=False)
    run('root', '--set', str(base / 'elsewhere'), ok=False)
    assert state.read_bytes() == state_before and config.read_bytes() == config_before
    run('validate', 'fictional-roofing')
    run('append', 'fictional-roofing', '--branch', 'advise', '--summary', 'New question', '--allow-unresolved')
    assert json.loads(state.read_text())['prescriptions'] == json.loads(state_before)['prescriptions']
    for unsafe in [package / 'data', package.parent / 'shared-data']:
        run('root', '--set', str(unsafe), '--force', ok=False)
        assert not unsafe.exists()
    # An old unsafe environment override must fail without replacing history.
    run('init', 'unsafe', overrides={'ASK_HORMOZI_ADVISORY_ROOT': str(package)}, ok=False)
    link = base / 'linked-install'
    link.symlink_to(package, target_is_directory=True)
    run('root', '--set', str(link / 'data'), '--force', ok=False)
    run('root', '--set', str(base / 'other-data'), '--force',
        overrides={'XDG_CONFIG_HOME': str(package / 'config')}, ok=False)
    assert not (package / 'config').exists()
    # A per-business symlink cannot redirect a safe root back into the package.
    (data / 'unsafe').symlink_to(package, target_is_directory=True)
    run('init', 'unsafe', ok=False)
    assert not (package / 'advisory.json').exists()
    # Protect the atomic-write temporary path too.
    victim = package / 'protected.txt'
    victim.write_text('unchanged')
    state.with_suffix('.json.tmp').symlink_to(victim)
    prior = state.read_bytes()
    run('append', 'fictional-roofing', '--branch', 'advise', '--summary', 'Rejected', '--allow-unresolved', ok=False)
    assert state.read_bytes() == prior and victim.read_text() == 'unchanged'
    assert config.read_bytes() == config_before
    # A price the shell cut off is refused; the same price through a heredoc is saved whole and printed back.
    run('init', 'prices')
    prices = data / 'prices/advisory.json'
    before = prices.read_bytes()
    for damaged in ['sell at ,500/month', 'charge .5k', '00/mo to start', 'from 0/2 people']:
        refused = run('append', 'prices', '--branch', 'advise', '--summary', damaged, ok=False)
        assert refused.returncode == 2 and 'nothing was saved' in refused.stderr, refused.stderr
        run('append', 'prices', '--branch', 'advise', '--summary', 'x', '--action', 'y', '--framework', damaged, ok=False)
    assert prices.read_bytes() == before
    prices.chmod(0o600)
    text = "summary: They can't sell at $4,500/month\naction: Start at $2,500,\n  note: then $4,500\nModel: price = $4,500/month\n"
    saved = run('append', 'prices', '--branch', 'advise', '--stdin', stdin=text)
    assert 'saved, read back and valid' in saved.stdout and "They can't sell at $4,500/month" in saved.stdout and 'price = $4,500/month' in saved.stdout, saved.stdout
    assert prices.stat().st_mode & 0o777 == 0o600, 'a save must not open a private ledger to other users'
    ledger = json.loads(prices.read_text())
    assert ledger['model']['price'] == '$4,500/month' and ledger['prescriptions'][0]['action'] == 'Start at $2,500, note: then $4,500'
    # Windows hands Python a pipe in its own code page; the text is UTF-8 all the same.
    said = 'The clinic said “yes” to €4.500'
    printed = run('append', 'prices', '--branch', 'advise', '--allow-unresolved', '--stdin', stdin=f'summary: {said}\n', overrides={'PYTHONIOENCODING': 'cp1252'}).stdout
    assert said in printed and json.loads(prices.read_text(encoding='utf-8'))['runs'][-1]['summary'] == said, printed
    for fine in ['takes .5 hours', 'sold to 1 000 leads', 'reply rate .8% to 2%', 'open at 09 00']:
        run('append', 'prices', '--branch', 'advise', '--summary', fine, '--allow-unresolved')
    run('append', 'prices', '--branch', 'advise', '--summary', ',500 meant $4,500', '--as-written', '--allow-unresolved')
    # "Saved" is printed only after the file was read back: when the write does nothing, the helper says so.
    lost = f"""import runpy, sys
sys.argv = ['ledger.py', 'append', 'prices', '--branch', 'advise', '--summary', 'x', '--allow-unresolved']
helper = runpy.run_path({str(package / 'scripts/ledger.py')!r})
helper['main'].__globals__['write_json'] = lambda path, payload: None
helper['main']()"""
    refused = subprocess.run(['python3', '-c', lost], env=env, capture_output=True, text=True)
    assert refused.returncode == 2 and 'saved' not in refused.stdout and 'does not hold' in refused.stderr, refused
    # Text that would be dropped, or land on another record, is refused.
    before = prices.read_bytes()
    run('append', 'prices', '--branch', 'advise', '--summary', 'x', '--evidence', 'y', '--allow-unresolved', ok=False)
    run('append', 'prices', '--branch', 'advise', '--summary', 'x', '--framework', 'y', '--allow-unresolved', ok=False)
    twice = run('append', 'prices', '--branch', 'advise', '--allow-unresolved', '--stdin', stdin='summary: x\ncorrection: no schools\ncorrection: no clinics\n', ok=False)
    assert "two 'correction:' lines" in twice.stderr, twice.stderr
    twice = run('append', 'prices', '--branch', 'advise', '--allow-unresolved', '--stdin', stdin='summary: x\nmodel: price=$97\nmodel: price = $197\n', ok=False)
    assert "two values for 'price'" in twice.stderr, twice.stderr
    run('resolve', 'prices', '--index', '-1', '--status', 'done', '--result', 'x', ok=False)
    assert prices.read_bytes() == before
    # A long history: corrections and open advice come first, old records are counted, --all prints everything.
    long = json.loads(prices.read_text())
    long['corrections'] = [{'date': '2026-01-01', 'rule': 'Do not propose schools as buyers.'}]
    long['constraint_history'] = [{'date': '2026-01-01', 'constraint': 'leads', 'evidence': f'week {n}'} for n in range(40)] + [{'constraint': ['leads']}]
    long['runs'] = [{'date': '2026-01-01', 'branch': 'advise', 'summary': f'run {n}'} for n in range(40)]
    prices.write_text(json.dumps(long))
    printed = run('open', 'prices').stdout
    view = json.loads(printed)
    assert 'schools' in ''.join(printed.splitlines()[:10]) and view['_constraint_counts'] == {'leads': 40}
    assert view['_open_prescriptions'][0]['index'] == 0 and view['runs'][-1]['summary'] == 'run 39' and '37 runs' in view['_older']
    everything = json.loads(run('open', 'prices', '--all').stdout)
    assert {key: everything[key] for key in long} == long
    # Bad records and config are refused with the documented code, not a traceback.
    prices.write_text(json.dumps({**long, 'prescriptions': ['x']}))
    assert run('validate', 'prices', ok=False).returncode == 2
    (base / 'odd/ask-hormozi').mkdir(parents=True)
    (base / 'odd/ask-hormozi/config.json').write_text('[]')
    assert run('root', overrides={'XDG_CONFIG_HOME': str(base / 'odd')}, ok=False).returncode == 2
    # A named folder that is missing may be an unmounted drive: say so, create nothing, leave the recorded root alone.
    for folder in ('drive', 'drive/ledgers'):  # with its parent there, and without
        missing = run('init', 'new', overrides={'ASK_HORMOZI_ADVISORY_ROOT': str(base / folder)}, ok=False)
        assert missing.returncode == 3 and 'root --set' not in missing.stderr and not (base / 'drive').exists(), missing.stderr
print('Ask Hormozi external-state tests passed: replacement, context/history preservation, unsafe roots, config, symlinks, prices and long histories')
