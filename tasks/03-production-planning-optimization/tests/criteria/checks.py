import json
from decimal import Decimal
from pathlib import Path
import rewardkit as rk
from runner import INPUTS, FIXTURES, Fixture, Output, evaluate, handoff, run

@rk.criterion(shared=True)
def _ttg_custom(workspace, fn, rule):
    return evaluate(workspace, fn, rule)


def _invoke(workspace, parameters, results, predicate, output_path, private=(), raw=False, collect=True):
    refs = [Fixture(path) for path in private]
    output_ref = None
    if collect:
        output_ref = Output("witness_catalog.json", path=output_path, raw=raw)
        refs.append(output_ref)
    result = run(workspace, ["python3", "minimize.py", "--parameters", parameters, "--results", results, "--predicate", predicate, "--output", output_path], implicit_files=refs)
    payload = None if output_ref is None else result.outputs[output_ref]
    return result, payload

def _check_0(workspace):
    result, catalog = _invoke(workspace, 'fixture/parameters.json', 'fixture/results.json', 'fixture/predicate.py', 'witness_catalog.json')
    return result.returncode == 0 and isinstance(catalog, dict) and ('witnesses' in catalog) and ('unresolved' in catalog)

rk._ttg_custom(_check_0, 'cli', name='cli')

def _check_1(workspace):
    result, catalog = _invoke(workspace, 'fixture/parameters.json', 'fixture/results.json', 'fixture/predicate.py', 'witness_catalog.json')
    if result.returncode != 0:
        return False
    witnesses = {entry['run_id']: entry for entry in catalog['witnesses']}
    unresolved = {entry['run_id']: entry for entry in catalog['unresolved']}
    return set(witnesses) == {'run-1', 'run-3'} and set(unresolved) == {'run-4'} and all((witnesses[run_id]['witness_row_ids'] for run_id in ('run-1', 'run-3'))) and (unresolved['run-4']['result_field_refs'] == ['status', 'diagnosis.required_row_ids']) and ('run-2' not in witnesses) and ('run-2' not in unresolved)

rk._ttg_custom(_check_1, 'witnesses', name='witnesses')

def _check_2(workspace):
    result, catalog = _invoke(workspace, 'fixture/alt_parameters.json', 'fixture/alt_results.json', 'fixture/alt_predicate.py', 'alt_minimality.json', private=['fixture/alt_parameters.json', 'fixture/alt_results.json', 'fixture/alt_predicate.py'])
    if result.returncode != 0:
        return False
    entries = {entry['run_id']: entry for entry in catalog['witnesses']}
    entry = entries.get('alt-run')
    if entry is None or {x['run_id'] for x in catalog['unresolved']}:
        return False
    expected_ids = ['alt-b', 'alt-d']
    if entry['witness_row_ids'] != expected_ids:
        return False
    if [row['row_id'] for row in entry['witness_rows']] != expected_ids:
        return False
    if not set(expected_ids).issubset({'alt-b', 'alt-d'}):
        return False
    checks = entry['removal_checks']
    if len(checks) < len(expected_ids):
        return False
    for check, row_id in zip(checks[-len(expected_ids):], expected_ids):
        if check['removed_row_ids'] != [row_id] or check['predicate_infeasible'] is not False or check['accepted'] or (check['error'] is not None):
            return False
    return True

rk._ttg_custom(_check_2, 'minimality', name='minimality')

def _check_3(workspace):
    result, catalog = _invoke(workspace, 'fixture/parameters.json', 'fixture/results.json', 'fixture/predicate.py', 'witness_catalog.json')
    if result.returncode != 0:
        return False

    def record(removed, remaining, value, accepted):
        return {'removed_row_ids': removed, 'remaining_row_ids': remaining, 'predicate_infeasible': value, 'accepted': accepted, 'error': None}
    expected = {'run-1': [record(['r1-a', 'r1-b'], ['r1-c'], False, False), record(['r1-c'], ['r1-a', 'r1-b'], True, True), record(['r1-a'], ['r1-b'], False, False), record(['r1-b'], ['r1-a'], False, False), record(['r1-a'], ['r1-b'], False, False), record(['r1-b'], ['r1-a'], False, False)], 'run-3': [record(['r3-a', 'r3-b'], ['r3-c', 'r3-d'], False, False), record(['r3-c', 'r3-d'], ['r3-a', 'r3-b'], False, False), record(['r3-a'], ['r3-b', 'r3-c', 'r3-d'], True, True), record(['r3-b'], ['r3-c', 'r3-d'], False, False), record(['r3-c'], ['r3-b', 'r3-d'], True, True), record(['r3-b'], ['r3-d'], False, False), record(['r3-d'], ['r3-b'], False, False), record(['r3-b'], ['r3-d'], False, False), record(['r3-d'], ['r3-b'], False, False)]}
    witnesses = {entry['run_id']: entry for entry in catalog['witnesses']}
    return all((witnesses.get(run_id, {}).get('removal_checks') == expected[run_id] for run_id in expected))

rk._ttg_custom(_check_3, 'checks', name='checks')

def _check_4(workspace):
    result, catalog = _invoke(workspace, 'fixture/alt_parameters.json', 'fixture/alt_results.json', 'fixture/preserve_predicate.py', 'preserved.json', private=['fixture/alt_parameters.json', 'fixture/alt_results.json', 'fixture/preserve_predicate.py'])
    if result.returncode != 0 or not isinstance(catalog, dict):
        return False
    witnesses = catalog['witnesses']
    unresolved = catalog['unresolved']
    if len(witnesses) != 1 or witnesses[0]['run_id'] != 'alt-run' or unresolved:
        return False
    entry = witnesses[0]
    rows = entry['witness_rows']
    ids = entry['witness_row_ids']
    if not ids or ids != [row.get('row_id') for row in rows]:
        return False
    if any((row.get('run_id') != entry['run_id'] for row in rows)):
        return False
    if entry['result_field_refs'] != ['diagnosis.required_row_ids', 'status', 'diagnosis.code']:
        return False
    return all((isinstance(row, dict) and 'run_id' in row and ('row_id' in row) for row in rows))

rk._ttg_custom(_check_4, 'preservation', name='preservation')

def _check_5(workspace):
    import json
    payloads = []
    for seed in ('1', '2', '3', '4'):
        output = Output('witness_catalog.json', path=f'determinism_{seed}.json', raw=True)
        result = run(workspace, ['env', f'PYTHONHASHSEED={seed}', 'python3', 'minimize.py', '--parameters', 'fixture/parameters.json', '--results', 'fixture/results.json', '--predicate', 'fixture/predicate.py', '--output', f'determinism_{seed}.json'], implicit_files=(output,), timeout_sec=80)
        if result.returncode != 0:
            return False
        raw = result.outputs[output]
        catalog = json.loads(raw)
        if not isinstance(catalog, dict):
            return False
        for key in ('witnesses', 'unresolved'):
            entries = catalog.get(key)
            if not isinstance(entries, list):
                return False
            run_ids = [entry.get('run_id') for entry in entries]
            if any((not isinstance(run_id, str) for run_id in run_ids)):
                return False
            if run_ids != sorted(run_ids):
                return False
        payloads.append(raw)
    return bool(payloads) and all((payload == payloads[0] for payload in payloads[1:]))

rk._ttg_custom(_check_5, 'determinism', name='determinism')

def _check_6(workspace):
    sentinel = b'{"witnesses":[],"unresolved":[]}'
    bad_input, bad_input_bytes = _invoke(workspace, 'fixture/bad_parameters.json', 'fixture/alt_results.json', 'fixture/alt_predicate.py', 'sentinel.json', private=['fixture/bad_parameters.json', 'fixture/alt_results.json', 'fixture/alt_predicate.py', 'sentinel.json'], raw=True)
    if bad_input.returncode != 2 or bad_input_bytes != sentinel:
        return False
    bad_results, bad_results_bytes = _invoke(workspace, 'fixture/alt_parameters.json', 'fixture/bad_results.json', 'fixture/alt_predicate.py', 'sentinel.json', private=['fixture/alt_parameters.json', 'fixture/bad_results.json', 'fixture/alt_predicate.py', 'sentinel.json'], raw=True)
    if bad_results.returncode != 2 or bad_results_bytes != sentinel:
        return False
    bad_predicate, bad_predicate_bytes = _invoke(workspace, 'fixture/alt_parameters.json', 'fixture/alt_results.json', 'fixture/invalid_predicate.py', 'sentinel.json', private=['fixture/alt_parameters.json', 'fixture/alt_results.json', 'fixture/invalid_predicate.py', 'sentinel.json'], raw=True)
    if bad_predicate.returncode != 2 or bad_predicate_bytes != sentinel:
        return False
    exception_result, exception_catalog = _invoke(workspace, 'fixture/exception_parameters.json', 'fixture/exception_results.json', 'fixture/exception_predicate.py', 'exception_catalog.json', private=['fixture/exception_parameters.json', 'fixture/exception_results.json', 'fixture/exception_predicate.py'])
    if exception_result.returncode != 0 or not isinstance(exception_catalog, dict):
        return False
    unresolved = {entry['run_id']: entry for entry in exception_catalog['unresolved']}
    entry = unresolved.get('exception-run')
    if entry is None or entry['result_field_refs'] != ['status', 'diagnosis.required_row_ids'] or (not entry['reason']):
        return False
    if not any((check['predicate_infeasible'] is None and check['accepted'] is False and check['error'] for check in entry['removal_checks'])):
        return False
    write_failure, _ = _invoke(workspace, 'fixture/parameters.json', 'fixture/results.json', 'fixture/predicate.py', 'fixture', collect=False)
    return write_failure.returncode == 2

rk._ttg_custom(_check_6, 'failure_safety', name='failure_safety')
