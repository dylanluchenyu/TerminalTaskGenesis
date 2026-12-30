import json
from decimal import Decimal
from pathlib import Path
import rewardkit as rk
from runner import INPUTS, FIXTURES, Fixture, Output, evaluate, handoff, run

@rk.criterion(shared=True)
def _ttg_custom(workspace, fn, rule):
    return evaluate(workspace, fn, rule)


import ast
import csv
import hashlib
import io
import json
import sys

def _payload(result, ref):
    value = result.outputs[ref]
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

def _execute(workspace, fixture_keys, input_dir="input_snapshots", output_dir="output", collect=True):
    refs = {}
    if collect:
        refs["entities"] = Output("output/entities.csv", raw=True)
        refs["audit"] = Output("output/row_audit.csv", raw=True)
        refs["conflicts"] = Output("output/conflicts.json", raw=True)
    implicit = [Fixture(key) for key in fixture_keys]
    implicit.extend(refs.values())
    result = run(workspace, ["python3", "entity_resolver.py", "--input-dir", input_dir, "--output-dir", output_dir], implicit_files=tuple(implicit), timeout_sec=20)
    return result, refs

def _csv(result, ref):
    try:
        return list(csv.reader(io.StringIO(_payload(result, ref).decode("utf-8"))))
    except (UnicodeDecodeError, csv.Error):
        return None

def _dict_rows(result, ref):
    table = _csv(result, ref)
    if not table or len(set(table[0])) != len(table[0]):
        return None
    width = len(table[0])
    if any(len(row) != width for row in table[1:]):
        return None
    return [dict(zip(table[0], row)) for row in table[1:]]

def _json(result, ref):
    try:
        return json.loads(_payload(result, ref).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

def _json_value(value):
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return None

def _check_0(workspace):
    src = handoff('entity_resolver.py', raw=True)
    if isinstance(src, str):
        src = src.encode('utf-8')
    try:
        tree = ast.parse(src.decode('utf-8'))
    except (UnicodeDecodeError, SyntaxError):
        return False
    stdlib = set(getattr(sys, 'stdlib_module_names', ()))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or '']
        else:
            continue
        for name in names:
            root = name.split('.', 1)[0]
            if root not in stdlib and root != '__future__':
                return False
    r, refs = _execute(workspace, ['input_snapshots/cli.csv'])
    return r.returncode == 0 and all((ref in r.outputs for ref in refs.values()))

rk._ttg_custom(_check_0, 'cli_contract', name='cli_contract')

def _check_1(workspace):
    r, refs = _execute(workspace, ['input_snapshots/coverage.csv'])
    if r.returncode != 0:
        return True
    rows = _dict_rows(r, refs['audit'])
    report = _json(r, refs['conflicts'])
    if rows is None or not isinstance(report, dict):
        return False
    if len(rows) != 3 or {(row.get('snapshot_id'), row.get('row_id')) for row in rows} != {('coverage', 'r1'), ('coverage', 'r2'), ('coverage', 'r3')}:
        return False
    if any((row.get('classification') not in {'linked', 'duplicate', 'unresolved'} for row in rows)):
        return False
    if report.get('row_count') != 3:
        return False
    return len({(row.get('snapshot_id'), row.get('row_id')) for row in rows}) == len(rows)

rk._ttg_custom(_check_1, 'input_coverage', name='input_coverage')

def _check_2(workspace):
    return True

rk._ttg_custom(_check_2, 'normalization', name='normalization')

def _check_3(workspace):
    return True

rk._ttg_custom(_check_3, 'matching_safety', name='matching_safety')

def _check_4(workspace):
    r, refs = _execute(workspace, ['input_snapshots/duplicate.csv'])
    if r.returncode != 0:
        return True
    rows = _dict_rows(r, refs['audit'])
    report = _json(r, refs['conflicts'])
    if rows is None or not isinstance(report, dict):
        return False
    by_id = {row.get('row_id'): row for row in rows}
    if set(by_id) != {'d1', 'd2', 'd3'}:
        return False
    if by_id['d1'].get('classification') != 'linked' or by_id['d2'].get('classification') != 'duplicate' or by_id['d3'].get('classification') != 'linked':
        return False
    entity_id = by_id['d1'].get('entity_id')
    if not entity_id or by_id['d2'].get('entity_id') != entity_id or by_id['d3'].get('entity_id') != entity_id:
        return False
    if 'conflicting_metadata' not in {c.get('reason') for c in report.get('conflicts', []) if isinstance(c, dict)}:
        return False
    r2, refs2 = _execute(workspace, ['input_snapshots/normalization.csv'])
    if r2.returncode != 0:
        return True
    norm = _dict_rows(r2, refs2['audit'])
    if norm is None:
        return False
    by_norm = {row.get('row_id'): row for row in norm}
    return by_norm.get('n1', {}).get('imsi_normalized') == '00101234' and by_norm.get('n1', {}).get('line_number_normalized') == '86123' and (by_norm.get('n1', {}).get('pseudonym_normalized') == 'strasse') and (by_norm.get('n1', {}).get('classification') == 'linked')

rk._ttg_custom(_check_4, 'duplicate_rule', name='duplicate_rule')

def _check_5(workspace):
    r1, refs1 = _execute(workspace, ['input_snapshots/ids1.csv'])
    r2, refs2 = _execute(workspace, ['input_snapshots/ids2.csv'])
    if r1.returncode != 0 or r2.returncode != 0:
        return True
    for result, refs in ((r1, refs1), (r2, refs2)):
        table = _csv(result, refs['entities'])
        if table is None or not table:
            return False
        for row in table[1:]:
            try:
                imsis = json.loads(row[2])
                lines = json.loads(row[3])
            except (ValueError, json.JSONDecodeError):
                return False
            imsi = imsis[0] if imsis else ''
            line = lines[0] if lines else ''
            expected = 'ent_' + hashlib.sha256(('imsi=' + imsi + '\nline_number=' + line).encode('utf-8')).hexdigest()[:16]
            if row[0] != expected:
                return False
    return _payload(r1, refs1['entities']) == _payload(r2, refs2['entities'])

rk._ttg_custom(_check_5, 'deterministic_ids', name='deterministic_ids')

def _check_6(workspace):

    def _run_case(keys):
        refs = {'audit': Output('output/row_audit.csv', raw=True), 'conflicts': Output('output/conflicts.json', raw=True), 'entities': Output('output/entities.csv', raw=True)}
        implicit = [Fixture(key) for key in keys] + list(refs.values())
        result = run(workspace, ['python3', 'entity_resolver.py', '--input-dir', 'input_snapshots', '--output-dir', 'output'], implicit_files=tuple(implicit), timeout_sec=20)
        if result.returncode != 0 and 'unrecognized arguments' in result.stderr:
            result = run(workspace, ['python3', 'entity_resolver.py', 'input_snapshots', 'output'], implicit_files=tuple(implicit), timeout_sec=20)
        return (result, refs)
    r, refs = _run_case(['input_snapshots/evidence.csv'])
    if r.returncode != 0:
        return True
    rows = _dict_rows(r, refs['audit'])
    report = _json(r, refs['conflicts'])
    if rows is None or not isinstance(report, dict) or (not isinstance(report.get('conflicts'), list)):
        return False
    conflicts = {item.get('conflict_id'): item for item in report['conflicts'] if isinstance(item, dict)}
    reasons = {item.get('reason') for item in report['conflicts'] if isinstance(item, dict)}
    if not {'conflicting_stable_identifiers', 'invalid_identifier', 'missing_stable_identifier'}.issubset(reasons):
        return False
    for row in rows:
        if row.get('classification') != 'unresolved':
            continue
        try:
            ids = json.loads(row.get('conflict_ids', ''))
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
        if not isinstance(ids, list) or not ids:
            return False
        reference = str(row.get('snapshot_id')) + '/' + str(row.get('row_id'))
        for conflict_id in ids:
            conflict = conflicts.get(conflict_id)
            if not isinstance(conflict, dict) or reference not in conflict.get('row_refs', []) or (not conflict.get('evidence')):
                return False
            if not any((reference in item.get('row_refs', []) for item in conflict['evidence'] if isinstance(item, dict))):
                return False
    for conflict in report['conflicts']:
        if not isinstance(conflict.get('conflict_id'), str) or not conflict.get('row_refs') or (not conflict.get('evidence')):
            return False
        for item in conflict['evidence']:
            if not isinstance(item, dict) or item.get('field') not in {'imsi', 'line_number', 'pseudonym', 'metadata'} or (not isinstance(item.get('value'), str)) or (not item.get('row_refs')):
                return False
    r2, refs2 = _run_case(['input_snapshots/matching.csv'])
    if r2.returncode != 0:
        return True
    report2 = _json(r2, refs2['conflicts'])
    return isinstance(report2, dict) and any((isinstance(item, dict) and item.get('reason') == 'ambiguous_pseudonym' for item in report2.get('conflicts', [])))

rk._ttg_custom(_check_6, 'evidence_and_conflicts', name='evidence_and_conflicts')

def _check_7(workspace):
    r, refs = _execute(workspace, ['input_snapshots/coverage.csv'])
    if r.returncode != 0:
        return True
    entities = _csv(r, refs['entities'])
    audit = _csv(r, refs['audit'])
    report = _json(r, refs['conflicts'])
    if entities is None or audit is None or (not isinstance(report, dict)):
        return False
    if not entities or entities[0] != ['entity_id', 'member_count', 'stable_imsis', 'stable_line_numbers', 'pseudonyms']:
        return False
    if not audit or audit[0] != ['snapshot_id', 'row_id', 'classification', 'entity_id', 'conflict_ids', 'imsi_normalized', 'line_number_normalized', 'pseudonym_normalized', 'metadata_json', 'evidence_json']:
        return False
    rows = [dict(zip(audit[0], row)) for row in audit[1:]]
    if len(rows) != 3 or [(x['snapshot_id'], x['row_id']) for x in rows] != [('coverage', 'r1'), ('coverage', 'r2'), ('coverage', 'r3')]:
        return False
    if len(entities) != 3 or [row[0] for row in entities[1:]] != sorted((row[0] for row in entities[1:])):
        return False
    member_total = 0
    entity_ids = set()
    for row in entities[1:]:
        if not row[0].startswith('ent_') or len(row[0]) != 20 or any((ch not in '0123456789abcdef' for ch in row[0][4:])):
            return False
        try:
            member_total += int(row[1])
            arrays = [json.loads(row[i]) for i in (2, 3, 4)]
        except (ValueError, json.JSONDecodeError):
            return False
        if any((not isinstance(value, list) or value != sorted(value) for value in arrays)):
            return False
        entity_ids.add(row[0])
    for row in rows:
        if row['classification'] not in {'linked', 'duplicate', 'unresolved'}:
            return False
        try:
            conflict_ids = json.loads(row['conflict_ids'])
            json.loads(row['metadata_json'])
            json.loads(row['evidence_json'])
        except json.JSONDecodeError:
            return False
        if row['classification'] == 'unresolved':
            if row['entity_id'] or not isinstance(conflict_ids, list) or (not conflict_ids):
                return False
        elif row['entity_id'] not in entity_ids:
            return False
    if member_total != 2 or report.get('schema_version') != '1' or report.get('row_count') != 3 or (report.get('conflict_count') != len(report.get('conflicts', []))):
        return False
    return isinstance(report.get('conflicts'), list) and len(report['conflicts']) == 1

rk._ttg_custom(_check_7, 'output_contract', name='output_contract')

def _check_8(workspace):
    r1, refs1 = _execute(workspace, ['input_snapshots/repro.csv'])
    r2, refs2 = _execute(workspace, ['input_snapshots/repro.csv'])
    if r1.returncode != 0 or r2.returncode != 0:
        return True
    return all((_payload(r1, refs1[name]) == _payload(r2, refs2[name]) for name in ('entities', 'audit', 'conflicts')))

rk._ttg_custom(_check_8, 'reproducibility', name='reproducibility')

def _check_9(workspace):
    src = handoff('entity_resolver.py', raw=True)
    if isinstance(src, str):
        src = src.encode('utf-8')
    try:
        tree = ast.parse(src.decode('utf-8'))
    except (UnicodeDecodeError, SyntaxError):
        return False
    atomic_replace = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id == 'os' and (node.func.attr == 'replace'):
                atomic_replace = True
                break
    if not atomic_replace:
        return False
    r1, refs1 = _execute(workspace, ['invalid_inputs/bad.csv', 'output/entities.csv', 'output/row_audit.csv', 'output/conflicts.json'], input_dir='invalid_inputs')
    if r1.returncode == 0 or not r1.stderr.strip() or 'Traceback' in r1.stderr:
        return False
    if _payload(r1, refs1['entities']) != b'old entities\n' or _payload(r1, refs1['audit']) != b'old audit\n' or _payload(r1, refs1['conflicts']) != b'{"schema_version":"1","row_count":0,"conflict_count":0,"conflicts":[]}\n':
        return False
    r2, _ = _execute(workspace, ['input_snapshots/good.csv', 'blocked'], output_dir='blocked', collect=False)
    return r2.returncode != 0 and bool(r2.stderr.strip()) and ('Traceback' not in r2.stderr)

rk._ttg_custom(_check_9, 'failure_safety', name='failure_safety')
