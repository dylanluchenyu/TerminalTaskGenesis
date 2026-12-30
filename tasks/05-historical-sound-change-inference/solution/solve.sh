#!/bin/sh
set -eu
cd "${APP_DIR:-/app}"
cat > solve.py <<'PY'
#!/usr/bin/env python3
import itertools
import json
import re
import sys
from fractions import Fraction
from pathlib import Path


class InputError(Exception):
    pass


DECIMAL_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?\Z")


def ident(value, label):
    if not isinstance(value, str) or not value or any(c in value for c in "\t\r\n"):
        raise InputError(f"invalid {label}")
    return value


def read_text(path):
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InputError(f"{path}: invalid UTF-8") from exc
    except OSError as exc:
        raise InputError(f"cannot read {path}: {exc}") from exc


def tsv_lines(text):
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def read_tsv(path, header, width):
    lines = tsv_lines(read_text(path))
    if not lines or lines[0] != "\t".join(header):
        raise InputError(f"{path}: exact header required")
    rows = []
    for number, line in enumerate(lines[1:], 2):
        fields = line.split("\t")
        if len(fields) != width:
            raise InputError(f"{path}:{number}: expected {width} TSV fields")
        rows.append((number, fields))
    return rows


def parse_cost(text, label):
    if not DECIMAL_RE.fullmatch(text):
        raise InputError(f"{label}: invalid non-negative decimal")
    whole, dot, frac = text.partition(".")
    digits = whole + frac
    return Fraction(int(digits), 10 ** len(frac))


def canonical_decimal(value):
    if value == 0:
        return "0"
    if value < 0:
        raise ValueError("negative cost")
    numerator = value.numerator
    denominator = value.denominator
    twos = fives = 0
    temp = denominator
    while temp % 2 == 0:
        twos += 1
        temp //= 2
    while temp % 5 == 0:
        fives += 1
        temp //= 5
    if temp != 1:
        raise ValueError("cost denominator is not decimal")
    places = max(twos, fives)
    scaled = numerator * (2 ** (places - twos)) * (5 ** (places - fives))
    if places == 0:
        return str(scaled)
    base = 10 ** places
    whole = scaled // base
    fractional = str(scaled % base).zfill(places).rstrip("0")
    return str(whole) if not fractional else f"{whole}.{fractional}"


def json_object_no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InputError("constraints.json: duplicate object key")
        result[key] = value
    return result


def read_constraints(path):
    try:
        data = json.loads(read_text(path), object_pairs_hook=json_object_no_duplicates)
    except json.JSONDecodeError as exc:
        raise InputError(f"{path}: invalid JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise InputError("constraints.json: top-level object required")
    arrays = {}
    for name in ("allowed_inheritance", "required_present", "forbidden_spread", "required_absent"):
        if name not in data or not isinstance(data[name], list):
            raise InputError(f"constraints.json: {name} array required")
        arrays[name] = data[name]
    max_histories = data.get("max_histories")
    if max_histories is not None and (type(max_histories) is not int or max_histories < 1):
        raise InputError("constraints.json: max_histories must be an integer at least 1")

    inheritance = []
    seen = set()
    for item in arrays["allowed_inheritance"]:
        if not isinstance(item, dict) or "child" not in item or "parent" not in item:
            raise InputError("constraints.json: invalid allowed_inheritance item")
        child = ident(item["child"], "inheritance child")
        parent = ident(item["parent"], "inheritance parent")
        key = (child, parent)
        if key in seen:
            raise InputError("constraints.json: duplicate allowed_inheritance item")
        seen.add(key)
        inheritance.append((parent, child))

    def pair_items(name):
        result = []
        local_seen = set()
        for item in arrays[name]:
            if not isinstance(item, dict) or "language" not in item or "innovation" not in item:
                raise InputError(f"constraints.json: invalid {name} item")
            language = ident(item["language"], f"{name} language")
            innovation = ident(item["innovation"], f"{name} innovation")
            key = (language, innovation)
            if key in local_seen:
                raise InputError(f"constraints.json: duplicate {name} item")
            local_seen.add(key)
            result.append(key)
        return result

    required_present = pair_items("required_present")
    required_absent = pair_items("required_absent")

    forbidden = []
    forbidden_seen = set()
    for item in arrays["forbidden_spread"]:
        if not isinstance(item, dict) or not all(k in item for k in ("source", "target", "innovation")):
            raise InputError("constraints.json: invalid forbidden_spread item")
        source = ident(item["source"], "forbidden source")
        target = ident(item["target"], "forbidden target")
        innovation = ident(item["innovation"], "forbidden innovation")
        key = (source, target, innovation)
        if key in forbidden_seen:
            raise InputError("constraints.json: duplicate forbidden_spread item")
        forbidden_seen.add(key)
        forbidden.append(key)

    return inheritance, required_present, required_absent, set(forbidden), max_histories


def parse_input(input_dir):
    root = Path(input_dir)
    innovations_path = root / "innovations.tsv"
    contacts_path = root / "contacts.tsv"
    constraints_path = root / "constraints.json"
    for path in (innovations_path, contacts_path, constraints_path):
        if not path.is_file():
            raise InputError(f"missing required input file: {path}")

    obs = {}
    languages = set()
    innovations = set()
    for number, fields in read_tsv(innovations_path, ("language", "innovation", "presence"), 3):
        language = ident(fields[0], f"innovations.tsv:{number} language")
        innovation = ident(fields[1], f"innovations.tsv:{number} innovation")
        if fields[2] not in ("0", "1"):
            raise InputError(f"innovations.tsv:{number}: presence must be exactly 0 or 1")
        key = (language, innovation)
        if key in obs:
            raise InputError(f"innovations.tsv:{number}: duplicate observation")
        obs[key] = int(fields[2])
        languages.add(language)
        innovations.add(innovation)
    if len(languages) > 12 or len(innovations) > 8:
        raise InputError("input exceeds stated language or innovation limit")

    contacts = []
    contact_seen = set()
    for number, fields in read_tsv(contacts_path, ("source", "target", "cost"), 3):
        source = ident(fields[0], f"contacts.tsv:{number} source")
        target = ident(fields[1], f"contacts.tsv:{number} target")
        if source == target:
            raise InputError(f"contacts.tsv:{number}: self-edge is invalid")
        if source not in languages or target not in languages:
            raise InputError(f"contacts.tsv:{number}: contact language is not declared")
        pair = (source, target)
        if pair in contact_seen:
            raise InputError(f"contacts.tsv:{number}: duplicate directed contact edge")
        contact_seen.add(pair)
        contacts.append((source, target, parse_cost(fields[2], f"contacts.tsv:{number}")))
    if len(contacts) > 15:
        raise InputError("input exceeds stated contact-edge limit")
    contacts.sort(key=lambda edge: (edge[0], edge[1]))

    inheritance, required_present, required_absent, forbidden, max_histories = read_constraints(constraints_path)
    for parent, child in inheritance:
        if parent not in languages or child not in languages:
            raise InputError("constraints.json: inheritance language is not declared")
    for language, innovation in required_present + required_absent:
        if language not in languages or innovation not in innovations:
            raise InputError("constraints.json: required observation is not declared")
    for source, target, innovation in forbidden:
        if source not in languages or target not in languages or innovation not in innovations:
            raise InputError("constraints.json: forbidden spread reference is not declared")

    state = dict(obs)
    for key in required_present:
        if state.get(key) == 0:
            raise InputError(f"contradictory presence and absence for {key[0]}/{key[1]}")
        state[key] = 1
    for key in required_absent:
        if state.get(key) == 1:
            raise InputError(f"contradictory presence and absence for {key[0]}/{key[1]}")
        if key in state and state[key] == 0:
            pass
        state[key] = 0
    if set(required_present) & set(required_absent):
        raise InputError("required_present and required_absent contradict")

    fixed_origins = {}
    origins_path = root / "origins.tsv"
    if origins_path.exists():
        if not origins_path.is_file():
            raise InputError("origins.tsv is not a regular file")
        for number, fields in read_tsv(origins_path, ("innovation", "language"), 2):
            innovation = ident(fields[0], f"origins.tsv:{number} innovation")
            language = ident(fields[1], f"origins.tsv:{number} language")
            if innovation in fixed_origins:
                raise InputError(f"origins.tsv:{number}: duplicate innovation origin")
            if innovation not in innovations or language not in languages:
                raise InputError(f"origins.tsv:{number}: origin reference is not declared")
            if state.get((language, innovation)) != 1:
                raise InputError(f"origins.tsv:{number}: fixed origin must be present")
            fixed_origins[innovation] = language

    return {
        "languages": sorted(languages),
        "innovations": sorted(innovations),
        "state": state,
        "contacts": contacts,
        "inheritance": inheritance,
        "forbidden": forbidden,
        "fixed_origins": fixed_origins,
        "max_histories": max_histories,
    }


def contact_candidates(data, innovation):
    languages = data["languages"]
    contacts = data["contacts"]
    state = data["state"]
    present = {language for language in languages if state.get((language, innovation)) == 1}
    absent = {language for language in languages if state.get((language, innovation)) == 0}
    if not present:
        return [{"root": None, "indices": (), "cost": Fraction(0), "count": 0, "edgepairs": ()}]
    roots = [data["fixed_origins"][innovation]] if innovation in data["fixed_origins"] else sorted(present)
    edge_pairs = [(source, target) for source, target, _ in contacts]
    edge_costs = [cost for _, _, cost in contacts]
    forbidden = data["forbidden"]
    valid = []
    for root in roots:
        root_bit = 1 << languages.index(root)
        for mask in range(1 << len(contacts)):
            reach = root_bit
            changed = True
            while changed:
                changed = False
                for index, (source, target, _) in enumerate(contacts):
                    if not (mask & (1 << index)):
                        continue
                    if (source, target, innovation) in forbidden:
                        reach = -1
                        break
                    source_bit = 1 << languages.index(source)
                    target_bit = 1 << languages.index(target)
                    if reach & source_bit and not (reach & target_bit):
                        reach |= target_bit
                        changed = True
                if reach == -1:
                    break
            if reach == -1:
                continue
            if any((mask & (1 << index)) and not (reach & (1 << languages.index(source)))
                   for index, (source, _, _) in enumerate(contacts)):
                continue
            if any(reach & (1 << languages.index(language)) for language in absent):
                continue
            if any(not (reach & (1 << languages.index(language))) for language in present):
                continue
            indices = tuple(index for index in range(len(contacts)) if mask & (1 << index))
            valid.append({
                "root": root,
                "indices": indices,
                "cost": sum((edge_costs[index] for index in indices), Fraction(0)),
                "count": len(indices),
                "edgepairs": tuple(edge_pairs[index] for index in indices),
            })
    if not valid:
        return []
    best_cost = min(item["cost"] for item in valid)
    best_count = min(item["count"] for item in valid if item["cost"] == best_cost)
    valid = [item for item in valid if item["cost"] == best_cost and item["count"] == best_count]
    valid.sort(key=lambda item: (item["edgepairs"], item["root"] or ""))
    return valid


def descent_count(data, innovation):
    languages = data["languages"]
    state = data["state"]
    present = {language for language in languages if state.get((language, innovation)) == 1}
    absent = {language for language in languages if state.get((language, innovation)) == 0}
    if not present:
        return 0
    roots = [data["fixed_origins"][innovation]] if innovation in data["fixed_origins"] else sorted(present)
    index = {language: i for i, language in enumerate(languages)}
    absent_mask = sum(1 << index[language] for language in absent)
    required_mask = sum(1 << index[language] for language in present)
    links = [(index[parent], index[child]) for parent, child in data["inheritance"]]
    best = None
    for root in roots:
        root_bit = 1 << index[root]
        for mask in range(1 << len(languages)):
            if mask & required_mask != required_mask or not (mask & root_bit) or mask & absent_mask:
                continue
            reach = root_bit
            changed = True
            while changed:
                changed = False
                for parent, child in links:
                    if reach & (1 << parent) and mask & (1 << child) and not (reach & (1 << child)):
                        reach |= 1 << child
                        changed = True
            if reach & required_mask == required_mask:
                score = mask.bit_count() - 1
                best = score if best is None else min(best, score)
    return best


def make_result(data, candidates, reason=None):
    baseline = None
    if data is not None:
        counts = [descent_count(data, innovation) for innovation in data["innovations"]]
        if all(count is not None for count in counts):
            baseline = sum(counts)
    if reason is not None:
        return {
            "status": "infeasible",
            "objective": {"total_contact_cost": "0", "contact_edge_innovation_assignments": 0},
            "inheritance_only_link_count": baseline,
            "histories": [],
            "infeasibility_reason": reason,
        }

    innovations = data["innovations"]
    total_cost = sum((candidates[innovation][0]["cost"] for innovation in innovations), Fraction(0))
    total_count = sum(candidates[innovation][0]["count"] for innovation in innovations)
    histories = []
    option_lists = [candidates[innovation] for innovation in innovations]
    limit = data["max_histories"]
    for combination in itertools.product(*option_lists) if option_lists else [()]:
        by_edge = {}
        origins = []
        for innovation, option in zip(innovations, combination):
            if option["root"] is not None:
                origins.append({"innovation": innovation, "language": option["root"]})
            for index in option["indices"]:
                by_edge.setdefault(index, []).append(innovation)
        edges = []
        for index in sorted(by_edge):
            source, target, _ = data["contacts"][index]
            edges.append({"source": source, "target": target, "innovations": sorted(by_edge[index])})
        histories.append({
            "origins": origins,
            "edges": edges,
            "unexplained_observations": [],
            "total_contact_cost": canonical_decimal(total_cost),
            "contact_edge_innovation_assignments": total_count,
        })
        if limit is not None and len(histories) >= limit:
            break
    return {
        "status": "feasible",
        "objective": {
            "total_contact_cost": canonical_decimal(total_cost),
            "contact_edge_innovation_assignments": total_count,
        },
        "inheritance_only_link_count": baseline,
        "histories": histories,
        "infeasibility_reason": None,
    }


def report_text(data, result):
    lines = ["Input summary"]
    if data is None:
        lines.append("  unavailable because input validation failed")
    else:
        state = data["state"]
        present_count = sum(value == 1 for value in state.values())
        absent_count = sum(value == 0 for value in state.values())
        lines.extend([
            f"  languages: {len(data['languages'])}",
            f"  innovations: {len(data['innovations'])}",
            f"  present observations: {present_count}",
            f"  absent observations: {absent_count}",
            f"  contact edges: {len(data['contacts'])}",
            f"  fixed origins: {len(data['fixed_origins'])}",
        ])
    lines.append("")
    lines.append(f"Contact feasibility: {result['status']}")
    lines.append(f"Total contact cost: {result['objective']['total_contact_cost']}")
    lines.append(f"Contact edge-innovation assignments: {result['objective']['contact_edge_innovation_assignments']}")
    baseline = result["inheritance_only_link_count"]
    lines.append(f"Descent-only link count: {baseline if baseline is not None else 'null'}")
    if result["infeasibility_reason"] is not None:
        lines.append(f"Infeasibility reason: {result['infeasibility_reason']}")
    lines.append(f"Retained histories: {len(result['histories'])}")
    for number, history in enumerate(result["histories"], 1):
        lines.append("")
        lines.append(f"History {number}")
        lines.append("  Origins:")
        if history["origins"]:
            for origin in history["origins"]:
                lines.append(f"    {origin['innovation']}: {origin['language']}")
        else:
            lines.append("    none")
        lines.append("  Edges:")
        if history["edges"]:
            for edge in history["edges"]:
                lines.append(f"    {edge['source']} -> {edge['target']} [{', '.join(edge['innovations'])}]")
        else:
            lines.append("    none")
        lines.append("  Unexplained observations:")
        if history["unexplained_observations"]:
            for item in history["unexplained_observations"]:
                lines.append(f"    {item['language']} / {item['innovation']}")
        else:
            lines.append("    none")
        lines.append(f"  Total contact cost: {history['total_contact_cost']}")
        lines.append(f"  Contact edge-innovation assignments: {history['contact_edge_innovation_assignments']}")
    return "\n".join(lines) + "\n"


def write_outputs(output_dir, result, data):
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    result_bytes = (json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    (out / "result.json").write_bytes(result_bytes)
    (out / "report.txt").write_text(report_text(data, result), encoding="utf-8", newline="\n")


def main(argv):
    if len(argv) != 3:
        sys.stderr.write("usage: solve.py INPUT_DIR OUTPUT_DIR\n")
        return 2
    data = None
    try:
        data = parse_input(argv[1])
        candidates = {}
        for innovation in data["innovations"]:
            options = contact_candidates(data, innovation)
            if not options:
                result = make_result(data, candidates, f"no valid contact history for innovation '{innovation}'")
                write_outputs(argv[2], result, data)
                return 0
            candidates[innovation] = options
        result = make_result(data, candidates)
        write_outputs(argv[2], result, data)
        return 0
    except Exception as exc:
        message = str(exc) or exc.__class__.__name__
        sys.stderr.write(f"error: {message}\n")
        try:
            result = make_result(data, {}, message)
            write_outputs(argv[2], result, data)
        except Exception as output_exc:
            sys.stderr.write(f"error: could not emit diagnostic outputs: {output_exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
PY
chmod +x solve.py
python3 -m py_compile solve.py
