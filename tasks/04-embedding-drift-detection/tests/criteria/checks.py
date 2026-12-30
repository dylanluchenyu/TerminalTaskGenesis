import json
from decimal import Decimal
from pathlib import Path
import rewardkit as rk
from runner import INPUTS, evaluate, fixture, handoff

@rk.criterion(shared=True)
def _ttg_custom(workspace, fn, rule):
    return evaluate(workspace, fn, rule)


def _check_0(results):
    r = results['valid_workspace_invocation']
    out = r.outputs.get('report.json')
    return r.returncode == 0 and isinstance(out, dict) and (set(out) == {'reference_window', 'alert_threshold', 'selected_reference_snapshots', 'topics'}) and (out['reference_window'] == 2) and (out['alert_threshold'] == 0.2) and isinstance(out['topics'], list)

rk._ttg_custom(_check_0, 'invocation', name='invocation')

def _check_1(results):
    r = results['select_greatest_distinct_snapshots']
    out = r.outputs.get('report.json')
    if r.returncode != 0 or not isinstance(out, dict):
        return False
    rows = {x['topic']: x for x in out['topics']}
    return out['selected_reference_snapshots'] == [5, 7] and rows.get('keep', {}).get('reference_count') == 2 and (rows.get('new', {}).get('reference_count') == 1)

rk._ttg_custom(_check_1, 'window', name='window')

def _check_2(results):
    r = results['exact_sorted_topic_union']
    out = r.outputs.get('report.json')
    if r.returncode != 0 or not isinstance(out, dict):
        return False
    items = out['topics']
    if out['selected_reference_snapshots'] != [2, 3]:
        return False
    if [x['topic'] for x in items] != ['a', 'delta', 'gamma']:
        return False
    rows = {x['topic']: x for x in items}
    return rows['a']['reference_count'] == 1 and rows['a']['current_count'] == 1 and (rows['delta']['reference_count'] == 0) and (rows['delta']['current_count'] == 1) and (rows['gamma']['reference_count'] == 1) and (rows['gamma']['current_count'] == 0)

rk._ttg_custom(_check_2, 'coverage', name='coverage')

def _check_3(results):
    r = results['ordered_pair_gaussian_mmd']
    out = r.outputs.get('report.json')
    if r.returncode != 0 or not isinstance(out, dict) or len(out['topics']) != 1:
        return False
    row = out['topics'][0]
    if row['topic'] != 'calc' or row['reference_count'] != 2 or row['current_count'] != 2:
        return False
    e = __import__('math').exp
    rr = (1 + 1 + 2 * e(-1)) / 4
    cc = (1 + 1 + 2 * e(-4)) / 4
    cross = (1 + e(-4) + 2 * e(-1)) / 4
    expected = rr + cc - 2 * cross
    return isinstance(row['mmd_squared'], (int, float)) and row['mmd_squared'] >= 0 and (abs(row['mmd_squared'] - expected) < 1e-12)

rk._ttg_custom(_check_3, 'calculation', name='calculation')

def _check_4(results):
    r = results['drift_and_stable_threshold']
    if r.returncode != 0 or not isinstance(r.outputs.get('report.json'), dict):
        return False
    rows = {x['topic']: x for x in r.outputs['report.json']['topics']}
    if rows.get('stable', {}).get('status') != 'stable' or rows.get('stable', {}).get('threshold_breached') is not False:
        return False
    if rows.get('drift', {}).get('status') != 'drift' or rows.get('drift', {}).get('threshold_breached') is not True:
        return False
    r2 = results['equality_at_threshold']
    if r2.returncode != 0 or not isinstance(r2.outputs.get('report.json'), dict):
        return False
    row = r2.outputs['report.json']['topics'][0]
    return row['topic'] == 'boundary' and row['mmd_squared'] == 0 and (row['status'] == 'drift') and (row['threshold_breached'] is True)

rk._ttg_custom(_check_4, 'decisions', name='decisions')

def _check_5(results):
    r = results['missing_side_is_insufficient']
    out = r.outputs.get('report.json')
    if r.returncode != 0 or not isinstance(out, dict):
        return False
    if out['selected_reference_snapshots'] != [2]:
        return False
    rows = {x['topic']: x for x in out['topics']}
    if set(rows) != {'gamma', 'currentonly'}:
        return False
    for name, rc, cc in [('gamma', 1, 0), ('currentonly', 0, 1)]:
        row = rows[name]
        if row['reference_count'] != rc or row['current_count'] != cc or row['mmd_squared'] is not None or (row['threshold_breached'] is not None) or (row['status'] != 'insufficient_data'):
            return False
    return True

rk._ttg_custom(_check_5, 'insufficient', name='insufficient')

def _check_6(results):
    for key in ['malformed_json_rejected', 'invalid_config_rejected', 'empty_topic_rejected']:
        r = results[key]
        if r.returncode == 0 or not r.stderr or 'report.json' in r.outputs:
            return False
    r = results['existing_report_unchanged']
    expected = {'reference_window': 1, 'alert_threshold': 0, 'selected_reference_snapshots': [1], 'topics': [{'topic': 'sentinel', 'reference_count': 0, 'current_count': 0, 'mmd_squared': None, 'threshold_breached': None, 'status': 'insufficient_data'}]}
    return r.returncode != 0 and bool(r.stderr) and (r.outputs.get('report.json') == expected)

rk._ttg_custom(_check_6, 'validation', name='validation')
