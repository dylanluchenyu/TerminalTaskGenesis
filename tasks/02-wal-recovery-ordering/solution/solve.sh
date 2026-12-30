#!/bin/sh
set -eu
cd "${APP_DIR:-/app}"
set -eu
mkdir -p /app
cat > /app/check_undo.py <<'PY'
#!/usr/bin/env python3
import json
import os
import sys


class CheckError(Exception):
    pass


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def require(condition, message):
    if not condition:
        raise CheckError(message)


def main(argv):
    require(len(argv) == 3, "usage: check_undo.py INPUT OUTPUT")
    input_path, output_path = argv[1], argv[2]

    try:
        with open(input_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CheckError(f"cannot read input: {exc}") from exc

    require(isinstance(data, dict), "input must be a JSON object")
    for key in ("losers", "records", "replay_lsn_trace", "candidate_schedule"):
        require(key in data, f"missing top-level field: {key}")

    losers = data["losers"]
    records_data = data["records"]
    trace = data["replay_lsn_trace"]
    schedule = data["candidate_schedule"]
    require(isinstance(losers, list), "losers must be an array")
    require(isinstance(records_data, list), "records must be an array")
    require(isinstance(trace, list), "replay_lsn_trace must be an array")
    require(isinstance(schedule, list), "candidate_schedule must be an array")
    require(losers, "losers must not be empty")

    records = {}
    for index, record in enumerate(records_data):
        require(isinstance(record, dict), f"record {index} must be an object")
        for key in ("lsn", "tx", "kind", "page_id", "prev_lsn"):
            require(key in record, f"record {index} missing field: {key}")
        lsn = record["lsn"]
        require(is_int(lsn), f"record {index} lsn must be an integer")
        require(lsn not in records, f"duplicate record lsn: {lsn}")
        require(isinstance(record["tx"], str), f"record {index} tx must be a string")
        require(record["kind"] in ("update", "clr"), f"record {index} has invalid kind")
        require(isinstance(record["page_id"], str), f"record {index} page_id must be a string")
        prev = record["prev_lsn"]
        require(prev is None or is_int(prev), f"record {index} prev_lsn must be null or integer")
        if record["kind"] == "clr":
            require("undo_next" in record, f"CLR record {lsn} missing undo_next")
            undo_next = record["undo_next"]
            require(undo_next is None or is_int(undo_next),
                    f"record {index} undo_next must be null or integer")
        else:
            require("undo_next" not in record, f"update record {lsn} has undo_next")
        records[lsn] = record

    loser_by_tx = {}
    for index, loser in enumerate(losers):
        require(isinstance(loser, dict), f"loser {index} must be an object")
        require("tx" in loser and "last_lsn" in loser,
                f"loser {index} missing tx or last_lsn")
        tx = loser["tx"]
        last_lsn = loser["last_lsn"]
        require(isinstance(tx, str), f"loser {index} tx must be a string")
        require(is_int(last_lsn), f"loser {index} last_lsn must be an integer")
        require(tx not in loser_by_tx, f"duplicate loser transaction: {tx}")
        loser_by_tx[tx] = last_lsn

    for index, value in enumerate(trace):
        require(is_int(value), f"replay_lsn_trace entry {index} must be an integer")
        if index and value < trace[index - 1]:
            raise CheckError("replay_lsn_trace must be nondecreasing")

    nodes = []
    node_set = set()
    traversed_by_tx = {}
    for tx, last_lsn in loser_by_tx.items():
        require(last_lsn in records, f"loser {tx} last_lsn {last_lsn} is unknown")
        current = last_lsn
        local = set()
        chain = []
        while current is not None:
            require(current in records, f"loser {tx} links to unknown lsn {current}")
            require(current not in local, f"cycle in loser {tx} prev_lsn chain at {current}")
            require(current not in node_set, f"record {current} is traversed more than once")
            record = records[current]
            require(record["tx"] == tx,
                    f"record {current} does not belong to loser {tx}")
            local.add(current)
            node_set.add(current)
            nodes.append(current)
            chain.append(current)
            current = record["prev_lsn"]
        traversed_by_tx[tx] = local

    require(nodes, "loser chains must contain at least one record")

    incoming = {lsn: [] for lsn in node_set}
    outgoing = {lsn: [] for lsn in node_set}
    for lsn in nodes:
        record = records[lsn]
        prev = record["prev_lsn"]
        if prev is not None:
            require(prev in node_set, f"prev_lsn target {prev} is not a traversed record")
            relation = "prev_lsn"
            outgoing[lsn].append((prev, relation))
            incoming[prev].append((lsn, relation))
        if record["kind"] == "clr" and record["undo_next"] is not None:
            target = record["undo_next"]
            require(target in records, f"CLR {lsn} undo_next {target} is unknown")
            require(records[target]["tx"] == record["tx"],
                    f"CLR {lsn} undo_next {target} belongs to another transaction")
            require(target in traversed_by_tx[record["tx"]],
                    f"CLR {lsn} undo_next {target} is outside its loser chain")
            relation = "undo_next"
            outgoing[lsn].append((target, relation))
            incoming[target].append((lsn, relation))

    undo_events = []
    schedule_nodes = set()
    trace_index = 0
    for schedule_index, event in enumerate(schedule):
        require(isinstance(event, dict), f"schedule event {schedule_index} must be an object")
        event_type = event.get("type")
        if event_type == "observe":
            require("replay_lsn" in event,
                    f"observe event {schedule_index} missing replay_lsn")
            value = event["replay_lsn"]
            require(is_int(value),
                    f"observe event {schedule_index} replay_lsn must be an integer")
            require(trace_index < len(trace),
                    f"observe event {schedule_index} has no remaining trace entry")
            require(value == trace[trace_index],
                    f"observe event {schedule_index} does not match replay_lsn_trace")
            trace_index += 1
        elif event_type == "undo":
            require("lsn" in event, f"undo event {schedule_index} missing lsn")
            lsn = event["lsn"]
            require(is_int(lsn), f"undo event {schedule_index} lsn must be an integer")
            require(lsn in node_set, f"undo event {schedule_index} names unknown lsn {lsn}")
            require(lsn not in schedule_nodes, f"duplicate undo schedule lsn: {lsn}")
            schedule_nodes.add(lsn)
            undo_events.append((schedule_index, lsn))
        else:
            raise CheckError(f"schedule event {schedule_index} has invalid type")

    require(trace_index == len(trace), "candidate schedule did not consume replay_lsn_trace exactly")
    require(schedule_nodes == node_set, "candidate schedule is missing loser-chain undo nodes")

    appeared = set()
    first_violation = None
    for schedule_index, lsn in undo_events:
        unmet = sorted(
            ((source, relation) for source, relation in incoming[lsn] if source not in appeared),
            key=lambda item: (item[0], item[1]),
        )
        if unmet and first_violation is None:
            source, relation = unmet[0]
            first_violation = {
                "schedule_index": schedule_index,
                "relation": relation,
                "from_lsn": source,
                "to_lsn": lsn,
                "message": f"LSN {source} ({relation}) must be undone before LSN {lsn}",
            }
        appeared.add(lsn)

    indegree = {lsn: len(incoming[lsn]) for lsn in node_set}
    ready = sorted(lsn for lsn in node_set if indegree[lsn] == 0)
    corrected_order = []
    batches = []
    processed = set()
    while ready:
        batch = ready
        batches.append(batch)
        corrected_order.extend(batch)
        next_ready = set()
        for source in batch:
            processed.add(source)
            for target, _relation in outgoing[source]:
                indegree[target] -= 1
                if indegree[target] == 0:
                    next_ready.add(target)
        ready = sorted(next_ready)

    require(len(processed) == len(node_set), "dependency graph contains a cycle")

    result = {
        "verdict": "valid" if first_violation is None else "invalid",
        "first_violation": first_violation,
        "corrected_order": corrected_order,
        "batches": batches,
        "observation_count": trace_index,
    }
    try:
        parent = os.path.dirname(output_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except OSError as exc:
        raise CheckError(f"cannot write output: {exc}") from exc


if __name__ == "__main__":
    try:
        main(sys.argv)
    except CheckError as exc:
        print(f"check_undo.py: {exc}", file=sys.stderr)
        sys.exit(1)
PY
chmod 755 /app/check_undo.py
python3 /app/check_undo.py /app/input/recovery_case.json /app/output/result.json
