import json
from decimal import Decimal
from pathlib import Path
import rewardkit as rk
from runner import INPUTS, evaluate, fixture, handoff

@rk.criterion(shared=True)
def _ttg_custom(workspace, fn, rule):
    return evaluate(workspace, fn, rule)


def _check_0(results):
    r = results['default']
    d = r.outputs.get('output/result.json')
    report = r.outputs.get('output/report.txt')
    if not isinstance(d, dict) or not isinstance(report, (bytes, str)):
        return False
    if isinstance(report, bytes):
        report = report.decode('utf-8')
    if d.get('status') != 'feasible' or d.get('objective', {}).get('total_contact_cost') != '3.5' or d.get('objective', {}).get('contact_edge_innovation_assignments') != 4:
        return False
    if d.get('inheritance_only_link_count') != 4 or len(d.get('histories', [])) != 2:
        return False
    text = report.lower()
    for token in ['feasible', '3.5', '4', 'i1', 'i2', 'origins', 'edges', 'unexplained', 'descent']:
        if token not in text:
            return False
    for h in d['histories']:
        for o in h['origins']:
            if o['innovation'] not in report or o['language'] not in report:
                return False
        for e in h['edges']:
            if e['source'] not in report or e['target'] not in report:
                return False
            for x in e['innovations']:
                if x not in report:
                    return False
        if h['total_contact_cost'] not in report or str(h['contact_edge_innovation_assignments']) not in report:
            return False
    return True

rk._ttg_custom(_check_0, 'outputs', name='outputs')

def _check_1(results):

    def valid_decimal(x):
        if not isinstance(x, str) or not x or x[0] in '+-' or ('e' in x.lower()):
            return False
        if '.' in x:
            a, b = x.split('.', 1)
            if not a.isdigit() or not b.isdigit() or b.endswith('0'):
                return False
        else:
            a = x
            if not a.isdigit():
                return False
        if len(a) > 1 and a[0] == '0':
            return False
        return True

    def exact(x, keys):
        return isinstance(x, dict) and set(x) == set(keys)

    def check_result(d):
        if not isinstance(d, dict) or not exact(d, ['status', 'objective', 'inheritance_only_link_count', 'histories', 'infeasibility_reason']):
            return False
        if d['status'] not in ('feasible', 'infeasible') or not exact(d['objective'], ['total_contact_cost', 'contact_edge_innovation_assignments']):
            return False
        if not valid_decimal(d['objective']['total_contact_cost']):
            return False
        n = d['objective']['contact_edge_innovation_assignments']
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            return False
        q = d['inheritance_only_link_count']
        if q is not None and (isinstance(q, bool) or not isinstance(q, int) or q < 0):
            return False
        if not isinstance(d['histories'], list):
            return False
        for h in d['histories']:
            if not exact(h, ['origins', 'edges', 'unexplained_observations', 'total_contact_cost', 'contact_edge_innovation_assignments']):
                return False
            if not isinstance(h['origins'], list) or not isinstance(h['edges'], list) or (not isinstance(h['unexplained_observations'], list)) or (not valid_decimal(h['total_contact_cost'])):
                return False
            a = h['contact_edge_innovation_assignments']
            if isinstance(a, bool) or not isinstance(a, int) or a < 0:
                return False
            for o in h['origins']:
                if not exact(o, ['innovation', 'language']) or not isinstance(o['innovation'], str) or (not isinstance(o['language'], str)):
                    return False
            for e in h['edges']:
                if not exact(e, ['source', 'target', 'innovations']) or not isinstance(e['source'], str) or (not isinstance(e['target'], str)) or (not isinstance(e['innovations'], list)) or (not e['innovations']) or any((not isinstance(x, str) for x in e['innovations'])):
                    return False
            for u in h['unexplained_observations']:
                if not exact(u, ['language', 'innovation']) or not isinstance(u['language'], str) or (not isinstance(u['innovation'], str)):
                    return False
        if d['status'] == 'feasible':
            if d['infeasibility_reason'] is not None:
                return False
        elif not isinstance(d['infeasibility_reason'], str) or not d['infeasibility_reason'] or d['objective'] != {'total_contact_cost': '0', 'contact_edge_innovation_assignments': 0} or (d['histories'] != []):
            return False
        return True
    a = results['default'].outputs.get('output/result.json')
    b = results['infeasible'].outputs.get('output/result.json')
    return check_result(a) and check_result(b)

rk._ttg_custom(_check_1, 'schema', name='schema')

def _check_2(results):

    def norm(h):
        origins = tuple(sorted(((x['innovation'], x['language']) for x in h['origins'])))
        edges = tuple(sorted(((x['source'], x['target'], tuple(sorted(x['innovations']))) for x in h['edges'])))
        unexplained = tuple(sorted(((x['language'], x['innovation']) for x in h['unexplained_observations'])))
        return (origins, edges, unexplained, h['total_contact_cost'], h['contact_edge_innovation_assignments'])
    p = results['public'].outputs.get('output/result.json')
    if not isinstance(p, dict) or p.get('status') != 'feasible' or p['objective'] != {'total_contact_cost': '3.5', 'contact_edge_innovation_assignments': 4} or (len(p['histories']) != 2):
        return False
    expected_public = {((('i1', 'A'), ('i2', 'B')), (('A', 'B', ('i1',)), ('A', 'E', ('i1',)), ('B', 'C', ('i2',)), ('B', 'D', ('i1',))), (), '3.5', 4), ((('i1', 'A'), ('i2', 'B')), (('A', 'B', ('i1',)), ('A', 'E', ('i1',)), ('B', 'C', ('i2',)), ('E', 'D', ('i1',))), (), '3.5', 4)}
    if {norm(h) for h in p['histories']} != expected_public:
        return False
    q = results['lexicographic'].outputs.get('output/result.json')
    if not isinstance(q, dict) or q.get('status') != 'feasible' or q['objective'] != {'total_contact_cost': '2', 'contact_edge_innovation_assignments': 2} or (len(q['histories']) != 2):
        return False
    expected_q = {((('x', 'A'),), (('A', 'B', ('x',)), ('A', 'C', ('x',))), (), '2', 2), ((('x', 'A'),), (('A', 'B', ('x',)), ('B', 'C', ('x',))), (), '2', 2)}
    return {norm(h) for h in q['histories']} == expected_q

rk._ttg_custom(_check_2, 'contact_optimality', name='contact_optimality')

def _check_3(results):
    p = results['private'].outputs.get('output/result.json')
    if not isinstance(p, dict) or p.get('status') != 'feasible' or p.get('objective') != {'total_contact_cost': '0.25', 'contact_edge_innovation_assignments': 1} or (len(p.get('histories', [])) != 1):
        return False
    h = p['histories'][0]
    if h['origins'] != [{'innovation': 'x', 'language': 'B'}] or h['edges'] != [{'source': 'B', 'target': 'C', 'innovations': ['x']}] or h['unexplained_observations'] != []:
        return False
    if h['total_contact_cost'] != '0.25' or h['contact_edge_innovation_assignments'] != 1:
        return False
    if any((e['source'] == 'C' and e['target'] == 'D' for e in h['edges'])):
        return False
    q = results['public'].outputs.get('output/result.json')
    if not isinstance(q, dict) or q.get('status') != 'feasible':
        return False
    for h in q['histories']:
        if h['unexplained_observations'] != []:
            return False
        for e in h['edges']:
            if e['source'] == 'A' and e['target'] == 'D' and ('i1' in e['innovations']):
                return False
    return True

rk._ttg_custom(_check_3, 'history_validity', name='history_validity')

def _check_4(results):
    a = results['baseline'].outputs.get('output/result.json')
    b = results['none'].outputs.get('output/result.json')
    if not isinstance(a, dict) or a.get('status') != 'feasible' or a.get('inheritance_only_link_count') != 3:
        return False
    if not isinstance(b, dict) or b.get('status') != 'feasible' or b.get('inheritance_only_link_count') is not None:
        return False
    return True

rk._ttg_custom(_check_4, 'descent_baseline', name='descent_baseline')

def _check_5(results):
    a = results['run1']
    b = results['run2']
    r1 = a.outputs.get('output/result.json')
    r2 = b.outputs.get('output/result.json')
    t1 = a.outputs.get('output/report.txt')
    t2 = b.outputs.get('output/report.txt')
    if not isinstance(r1, bytes) or not isinstance(r2, bytes) or (not isinstance(t1, bytes)) or (not isinstance(t2, bytes)):
        return False
    return r1 == r2 and t1 == t2

rk._ttg_custom(_check_5, 'determinism', name='determinism')

def _check_6(results):
    src = handoff('solve.py', raw=True)
    if isinstance(src, bytes):
        src = src.decode('utf-8')
    if not isinstance(src, str):
        return False
    low = src.lower()
    for bad in ['socket', 'requests', 'urllib', 'subprocess', 'popen', 'create_connection', 'http://', 'https://', 'os.environ', 'getenv(', 'random.', 'secrets.']:
        if bad in low:
            return False
    r = results['offline']
    if r.returncode != 0:
        return False
    d = r.outputs.get('output/result.json')
    return isinstance(d, dict) and d.get('status') == 'feasible' and (d.get('objective', {}).get('total_contact_cost') == '3.5')

rk._ttg_custom(_check_6, 'offline', name='offline')
