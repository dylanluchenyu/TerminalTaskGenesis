#!/bin/sh
set -eu
cd "${APP_DIR:-/app}"
cat > minimize.py <<'PY'
#!/usr/bin/env python3
import argparse
import copy
import importlib.util
import json
import math
import os
import sys


class CommandError(Exception):
    pass


def _reject_constant(value):
    raise ValueError('non-finite JSON number: ' + value)


def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate object key: ' + key)
        result[key] = value
    return result


def _ensure_finite(value):
    if type(value) is float and not math.isfinite(value):
        raise ValueError('non-finite JSON number')
    if isinstance(value, list):
        for item in value:
            _ensure_finite(item)
    elif isinstance(value, dict):
        for item in value.values():
            _ensure_finite(item)


def _load_json(path):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            value = json.load(handle, object_pairs_hook=_object_pairs, parse_constant=_reject_constant)
        _ensure_finite(value)
        return value
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise CommandError('invalid input file ' + path + ': ' + str(exc))


def _validate_inputs(parameters, results):
    if type(parameters) is not list:
        raise CommandError('parameters must be a JSON array')
    groups = {}
    row_ids = {}
    for index, row in enumerate(parameters):
        if type(row) is not dict:
            raise CommandError('parameter row ' + str(index) + ' is not an object')
        run_id = row.get('run_id')
        row_id = row.get('row_id')
        if type(run_id) is not str or not run_id:
            raise CommandError('parameter row has an invalid run_id')
        if type(row_id) is not str or not row_id:
            raise CommandError('parameter row has an invalid row_id')
        if run_id not in groups:
            groups[run_id] = []
            row_ids[run_id] = set()
        if row_id in row_ids[run_id]:
            raise CommandError('duplicate row_id within run ' + run_id)
        row_ids[run_id].add(row_id)
        groups[run_id].append(row)

    if type(results) is not list:
        raise CommandError('results must be a JSON array')
    result_by_run = {}
    for index, result in enumerate(results):
        if type(result) is not dict:
            raise CommandError('result ' + str(index) + ' is not an object')
        run_id = result.get('run_id')
        if type(run_id) is not str or not run_id:
            raise CommandError('result has an invalid run_id')
        if run_id in result_by_run:
            raise CommandError('duplicate result run_id: ' + run_id)
        if result.get('status') not in ('feasible', 'infeasible'):
            raise CommandError('result has an invalid status for ' + run_id)
        if type(result.get('diagnosis')) is not dict:
            raise CommandError('result has an invalid diagnosis for ' + run_id)
        result_by_run[run_id] = result

    if set(groups) != set(result_by_run):
        raise CommandError('parameter and result run identifiers do not match')
    return groups, result_by_run


def _load_predicate(path):
    try:
        spec = importlib.util.spec_from_file_location('_minimize_local_predicate', path)
        if spec is None or spec.loader is None:
            raise ImportError('could not load predicate module')
        module = importlib.util.module_from_spec(spec)
        old_module = sys.modules.get(spec.name)
        sys.modules[spec.name] = module
        predicate_dir = os.path.dirname(os.path.abspath(path))
        sys.path.insert(0, predicate_dir)
        try:
            spec.loader.exec_module(module)
        finally:
            sys.path.pop(0)
            if old_module is None:
                sys.modules.pop(spec.name, None)
            else:
                sys.modules[spec.name] = old_module
        evaluate = getattr(module, 'evaluate', None)
        if not callable(evaluate):
            raise AttributeError('predicate module must expose callable evaluate')
        return evaluate
    except BaseException as exc:
        raise CommandError('could not load predicate: ' + _error_text(exc))


def _error_text(exc):
    try:
        detail = str(exc)
    except BaseException:
        detail = ''
    if detail:
        return type(exc).__name__ + ': ' + detail
    return type(exc).__name__


def _invoke(evaluate, rows, result):
    try:
        response = evaluate(copy.deepcopy(rows), copy.deepcopy(result))
    except BaseException as exc:
        return None, [], _error_text(exc)
    if type(response) is not dict:
        raise CommandError('predicate returned a non-object')
    if 'infeasible' not in response or type(response['infeasible']) is not bool:
        raise CommandError('predicate returned an invalid infeasible value')
    refs = response.get('result_field_refs')
    if type(refs) is not list or any(type(item) is not str for item in refs):
        raise CommandError('predicate returned invalid result_field_refs')
    return response['infeasible'], list(refs), None


def _partition(length, count):
    base, extra = divmod(length, count)
    start = 0
    for index in range(count):
        size = base + (1 if index < extra else 0)
        yield start, start + size
        start += size


def _deletion_check(evaluate, candidate, start, end, result, checks, allow_accept):
    removed = candidate[start:end]
    remaining = candidate[:start] + candidate[end:]
    predicate_value, unused_refs, error = _invoke(evaluate, remaining, result)
    check = {
        'removed_row_ids': [row['row_id'] for row in removed],
        'remaining_row_ids': [row['row_id'] for row in remaining],
        'predicate_infeasible': None if error is not None else predicate_value,
        'accepted': bool(allow_accept and error is None and predicate_value),
        'error': error
    }
    checks.append(check)
    return remaining, check


def _unresolved(run_id, refs, reason, checks):
    return {
        'run_id': run_id,
        'result_field_refs': list(refs),
        'reason': reason,
        'removal_checks': checks
    }


def _process_run(run_id, rows, result, evaluate):
    checks = []
    initial, refs, error = _invoke(evaluate, rows, result)
    if error is not None:
        return None, _unresolved(run_id, [], 'initial predicate evaluation raised an exception', checks)
    if not initial:
        return None, _unresolved(run_id, refs, 'full parameter set does not satisfy the predicate', checks)
    if not rows:
        return None, _unresolved(run_id, refs, 'predicate is satisfied but the run has no parameter rows', checks)

    candidate = list(rows)
    granularity = 2
    while candidate:
        chunk_count = min(granularity, len(candidate))
        accepted = False
        for start, end in _partition(len(candidate), chunk_count):
            remaining, check = _deletion_check(evaluate, candidate, start, end, result, checks, True)
            if check['error'] is not None:
                return None, _unresolved(run_id, refs, 'predicate raised an exception during minimization', checks)
            if check['accepted']:
                candidate = remaining
                granularity = max(2, granularity - 1)
                accepted = True
                break
        if accepted:
            if not candidate:
                return None, _unresolved(run_id, refs, 'minimization removed every parameter row', checks)
            continue
        if chunk_count == len(candidate):
            break
        granularity = min(len(candidate), chunk_count * 2)

    if not candidate:
        return None, _unresolved(run_id, refs, 'minimization produced an empty witness', checks)

    for index in range(len(candidate)):
        remaining, check = _deletion_check(evaluate, candidate, index, index + 1, result, checks, False)
        if check['error'] is not None:
            return None, _unresolved(run_id, refs, 'predicate raised an exception during necessity verification', checks)
        if check['predicate_infeasible']:
            return None, _unresolved(run_id, refs, 'retained witness is not 1-minimal', checks)

    return {
        'run_id': run_id,
        'result_field_refs': list(refs),
        'witness_row_ids': [row['row_id'] for row in candidate],
        'witness_rows': list(candidate),
        'removal_checks': checks
    }, None


def _atomic_write(path, data):
    parent = os.path.dirname(path) or '.'
    base = os.path.basename(path)
    temp_path = None
    fd = None
    try:
        for index in range(1000):
            suffix = '.tmp' if index == 0 else '.tmp.' + str(index)
            candidate = os.path.join(parent, '.' + base + suffix)
            try:
                fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                temp_path = candidate
                break
            except FileExistsError:
                continue
        if fd is None:
            raise OSError('could not allocate a temporary output file')
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as handle:
            fd = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--parameters', required=True)
    parser.add_argument('--results', required=True)
    parser.add_argument('--predicate', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args(argv)

    input_paths = [args.parameters, args.results, args.predicate]
    output_path = os.path.abspath(args.output)
    output_real = os.path.realpath(output_path)
    if any(output_real == os.path.realpath(os.path.abspath(path)) for path in input_paths):
        raise CommandError('output path must not replace an input file')

    parameters = _load_json(args.parameters)
    results = _load_json(args.results)
    groups, result_by_run = _validate_inputs(parameters, results)
    evaluate = _load_predicate(args.predicate)

    witnesses = []
    unresolved = []
    for run_id in sorted(groups):
        if result_by_run[run_id]['status'] != 'infeasible':
            continue
        witness, unresolved_entry = _process_run(run_id, groups[run_id], result_by_run[run_id], evaluate)
        if witness is not None:
            witnesses.append(witness)
        if unresolved_entry is not None:
            unresolved.append(unresolved_entry)

    catalog = {'witnesses': witnesses, 'unresolved': unresolved}
    data = json.dumps(catalog, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + chr(10)
    _atomic_write(output_path, data)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except CommandError as exc:
        print('error: ' + str(exc), file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        print('error: ' + _error_text(exc), file=sys.stderr)
        sys.exit(2)
PY
chmod 755 minimize.py
python3 minimize.py --parameters fixture/parameters.json --results fixture/results.json --predicate fixture/predicate.py --output witness_catalog.json
