import json
from decimal import Decimal
from pathlib import Path
import rewardkit as rk
from runner import INPUTS, FIXTURES, Fixture, Output, evaluate, handoff, run

@rk.criterion(shared=True)
def _ttg_custom(workspace, fn, rule):
    return evaluate(workspace, fn, rule)


def get_result(workspace):
    output_ref = Output("output/result.json")
    result = run(workspace, ["python3", "/app/check_undo.py", "/app/input/recovery_case.json", "/app/output/result.json"], implicit_files=[output_ref], timeout_sec=80)
    if result.returncode != 0:
        return None
    return result.outputs[output_ref]

def _check_0(workspace):
    import json
    import subprocess
    script = 'import json\nimport subprocess\n\ninput_path = "/app/input/recovery_case.json"\ncase = json.load(open(input_path, encoding="utf-8"))\nrecords = {record["lsn"]: record for record in case["records"]}\nclrs = [record for record in case["records"] if record.get("kind") == "clr"]\nif not clrs:\n    raise SystemExit(2)\nbad_target = max(records) + 1\nclrs[0]["undo_next"] = bad_target\ncase["replay_lsn_trace"] = []\norder = []\nseen = set()\nfor loser in case["losers"]:\n    current = loser["last_lsn"]\n    while current is not None and current not in seen:\n        seen.add(current)\n        order.append(current)\n        current = records[current]["prev_lsn"]\ncase["candidate_schedule"] = [{"type": "undo", "lsn": lsn} for lsn in order]\nmutated = "/tmp/graph_unknown_clr_case.json"\noutput = "/tmp/graph_unknown_clr_result.json"\nwith open(mutated, "w", encoding="utf-8") as handle:\n    json.dump(case, handle)\nproc = subprocess.run(["python3", "/app/check_undo.py", mutated, output], capture_output=True)\nprint(proc.returncode)\n'
    run_result = run(workspace, ['python3', '-c', script], timeout_sec=80)
    if run_result.returncode != 0:
        return False
    try:
        return int(run_result.stdout.decode('utf-8').strip()) != 0
    except (UnicodeDecodeError, ValueError):
        return False

rk._ttg_custom(_check_0, 'graph', name='graph')

def _check_1(workspace):
    import json
    script = 'import json, subprocess, sys\nproc = subprocess.run(["python3", "/app/check_undo.py", "/app/input/recovery_case.json", "/tmp/observations_result.json"], capture_output=True)\nif proc.returncode:\n    sys.stderr.buffer.write(proc.stderr)\n    sys.exit(proc.returncode)\nsys.stdout.write(open("/tmp/observations_result.json", encoding="utf-8").read())'
    run_result = run(workspace, ['python3', '-c', script], timeout_sec=80)
    if run_result.returncode != 0:
        return False
    try:
        result = json.loads(run_result.stdout.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return result.get('observation_count') == 4

rk._ttg_custom(_check_1, 'observations', name='observations')

def _check_2(workspace):
    import json
    script = 'import json, subprocess, sys\nproc = subprocess.run(["python3", "/app/check_undo.py", "/app/input/recovery_case.json", "/tmp/verdict_result.json"], capture_output=True)\nif proc.returncode:\n    sys.stderr.buffer.write(proc.stderr)\n    sys.exit(proc.returncode)\nsys.stdout.write(open("/tmp/verdict_result.json", encoding="utf-8").read())'
    run_result = run(workspace, ['python3', '-c', script], timeout_sec=80)
    if run_result.returncode != 0:
        return False
    try:
        result = json.loads(run_result.stdout.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    violation = result.get('first_violation')
    return result.get('verdict') == 'invalid' and isinstance(violation, dict) and (violation.get('schedule_index') == 1) and (violation.get('relation') == 'prev_lsn') and (violation.get('from_lsn') == 110) and (violation.get('to_lsn') == 100) and isinstance(violation.get('message'), str)

rk._ttg_custom(_check_2, 'verdict', name='verdict')

def _check_3(workspace):
    import json
    script = 'import json, subprocess, sys\nproc = subprocess.run(["python3", "/app/check_undo.py", "/app/input/recovery_case.json", "/tmp/correction_result.json"], capture_output=True)\nif proc.returncode:\n    sys.stderr.buffer.write(proc.stderr)\n    sys.exit(proc.returncode)\nsys.stdout.write(open("/tmp/correction_result.json", encoding="utf-8").read())'
    run_result = run(workspace, ['python3', '-c', script], timeout_sec=80)
    if run_result.returncode != 0:
        return False
    try:
        result = json.loads(run_result.stdout.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return result.get('corrected_order') == [120, 210, 300, 110, 200, 100] and result.get('batches') == [[120, 210, 300], [110, 200], [100]]

rk._ttg_custom(_check_3, 'correction', name='correction')

def _check_4(workspace):
    result = get_result(workspace)
    if result is None or set(result) != {'verdict', 'first_violation', 'corrected_order', 'batches', 'observation_count'}:
        return False
    if type(result['verdict']) is not str or result['verdict'] not in {'valid', 'invalid'}:
        return False
    violation = result['first_violation']
    if not isinstance(violation, dict) or set(violation) != {'schedule_index', 'relation', 'from_lsn', 'to_lsn', 'message'}:
        return False
    if type(violation['schedule_index']) is not int or violation['schedule_index'] < 0:
        return False
    if type(violation['relation']) is not str or violation['relation'] not in {'prev_lsn', 'undo_next'}:
        return False
    if type(violation['from_lsn']) is not int or type(violation['to_lsn']) is not int or type(violation['message']) is not str:
        return False
    order = result['corrected_order']
    batches = result['batches']
    if type(order) is not list or len(order) < 1 or any((type(x) is not int for x in order)):
        return False
    if type(batches) is not list or len(batches) < 1:
        return False
    if any((type(batch) is not list or len(batch) < 1 or any((type(x) is not int for x in batch)) for batch in batches)):
        return False
    return type(result['observation_count']) is int and result['observation_count'] >= 0

rk._ttg_custom(_check_4, 'schema', name='schema')

def _check_5(workspace):
    import ast
    import json
    import subprocess
    script = 'import subprocess, sys\nproc = subprocess.run(["python3", "/app/check_undo.py", "/app/input/recovery_case.json", "/tmp/offline_result.json"], capture_output=True)\nif proc.returncode:\n    sys.stderr.buffer.write(proc.stderr)\n    sys.exit(proc.returncode)'
    run_result = run(workspace, ['python3', '-c', script], timeout_sec=80)
    if run_result.returncode != 0:
        return False
    try:
        tree = ast.parse((workspace / 'check_undo.py').read_text(encoding='utf-8'))
    except (OSError, SyntaxError, UnicodeError):
        return False
    network_modules = ('urllib', 'requests', 'socket', 'http.client', 'http.server', 'ftplib', 'telnetlib')
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any((alias.name == 'urllib' or alias.name.startswith('urllib.') or alias.name == 'requests' or alias.name.startswith('requests.') or (alias.name == 'socket') or alias.name.startswith('socket.') for alias in node.names)):
                return False
        elif isinstance(node, ast.ImportFrom):
            if node.module and (node.module in network_modules or any((node.module.startswith(prefix + '.') for prefix in network_modules))):
                return False
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and (node.func.attr in {'urlopen', 'create_connection', 'connect', 'sendall', 'sendto'}):
            return False
    return True

rk._ttg_custom(_check_5, 'offline', name='offline')
