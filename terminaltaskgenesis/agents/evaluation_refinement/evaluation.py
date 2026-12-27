"""Grade a frozen handoff and project only task evidence into the refinement context."""

from concurrent.futures import ThreadPoolExecutor
import json

from ...harness.core import EVENT_CONTEXT, FAIL, PASS, UNKNOWN, Problem, require, save, verdict
from ..initial_verifier import CheckerError, grade
from ..sol_agent.evidence import artifact_inventory


def published(ctx):
    """Keep provenance in the audit trail. Reuse the same neutral IDs across versions."""
    require(ctx.collection and ctx.collection_path and ctx.collection_path.is_file(), "solutions",
            "Missing finalized solution collection")
    try:
        rows = json.loads(ctx.collection_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise Problem("solutions", "Invalid solution collection JSON") from exc
    require(isinstance(rows, list) and len(rows) == len(ctx.collection)
            and len({c.name for c in ctx.collection}) == len(rows), "solutions", "Incomplete or duplicate collection")
    cases = {}
    for i, (case, row) in enumerate(zip(ctx.collection, rows), 1):
        require(case.artifacts.is_dir() and case.unchanged(), "solutions", f"Missing or changed handoff for {case.name}")
        require(case.expected.keys() == ctx.criteria.keys() and case.status != UNKNOWN
                and all(v in (PASS, FAIL, UNKNOWN) for v in case.expected.values()) and row == case.evidence(),
                "solutions", f"Incomplete labels or inconsistent evidence for {case.name}")
        cases[f"solution-{i:03d}"] = case
    mapping = {key: c.name for key, c in cases.items()}
    save(ctx.folder / "solution-map.json", mapping)
    ctx.event("solution_map", mapping=mapping)
    return cases


def discrepancy(kind, solution, rule, expected, actual, evidence, **details):
    return dict(error_type=kind, solution_id=solution, criterion_id=rule,
                expected=expected, actual=actual, evidence_ids=[evidence], **details)


def evaluate(ctx, suite, version, cases, labels):
    scope = f"attempt-{ctx.attempt}/v{version}" if ctx.attempt else f"v{version}"
    checks = suite.files["checks"]
    gaps = checks.keys() ^ ctx.criteria.keys()
    errors = [
        discrepancy("contract_error", None, key, "required" if key in ctx.criteria else "absent",
                    "present" if key in checks else "missing", f"{scope}/checks/{key}")
        for key in sorted(gaps)
    ]
    if gaps:
        return dict(version=version, cases=[], errors=errors)

    def score(name):
        expected = labels[name]
        label = verdict(expected)
        ref = f"{scope}/{name}"
        token = EVENT_CONTEXT.set(dict(version=version, solution_id=name, evidence_id=ref))
        issues, failures = [], {}
        try:
            actual = grade(ctx, suite, cases[name].artifacts, name, "refinement", observations=failures)
        except CheckerError as exc:
            actual = {}
            issues.append(discrepancy(exc.kind, name, exc.rule, expected.get(exc.rule), None,
                                      ref, detail=str(exc)))
        finally:
            EVENT_CONTEXT.reset(token)
        for key, value in actual.items():
            if expected[key] != UNKNOWN and (expected[key] == PASS) != value:
                kind = "false_positive" if value else "false_negative"
                issues.append(discrepancy(kind, name, key, expected[key], PASS if value else FAIL, ref))
        overall = (PASS if all(actual.values()) else FAIL) if actual else None
        row = dict(solution_id=name, expected=expected, label=label, actual=actual, actual_label=overall,
                   match=not issues and overall == label, evidence_id=ref, failures=failures)
        return row, issues

    # Docker enforces the same three-container limit across all stages.
    with ThreadPoolExecutor(max_workers=3) as pool:
        rows = []
        retained = [name for name in cases if verdict(labels[name]) != UNKNOWN]
        for row, issues in pool.map(score, retained):
            rows.append(row)
            errors.extend(issues)
    return dict(version=version, cases=rows, errors=errors)


def panel(name, case):
    """Qualify local evidence by seat, never by the private replay directory or scope."""
    judges = []
    for judge in case.judge_results:
        seat = judge["judge_id"]
        prefix = f"{name}/judge-{seat}"
        refs = {"execution": f"{name}/execution", "replay": f"{prefix}/replay"}
        probes = []
        for probe in judge["experiments"]:
            refs[probe["id"]] = f"{prefix}/{probe['id']}"
            probes.append(dict(probe, id=refs[probe["id"]]))
        results = [dict(item, evidence_ids=[refs[key] for key in item["evidence_ids"]])
                   for item in judge["results"]]
        judges.append(dict(judge_id=seat, results=results, experiments=probes,
                           replay=dict(id=refs["replay"], **judge["replay"])))
    return judges


def submissions(cases, labels, errors):
    """Send detailed evidence on demand, with the full score matrix supplied separately."""
    names = {item["solution_id"] for item in errors}
    result = []
    for name, case in cases.items():
        if name not in names:
            continue
        judges = panel(name, case)
        execution = dict(id=f"{name}/execution", exit_code=case.exit_code, output=case.output)
        result.append(dict(solution_id=name, solution=case.script, artifacts=artifact_inventory(case),
                           criterion_labels=labels[name], overall_label=verdict(labels[name]),
                           judge_results=judges, execution_evidence=execution))
        for error in errors:
            if error["solution_id"] == name:
                refs = [execution["id"]]
                for judge in judges:
                    refs.append(judge["replay"]["id"])
                    refs.extend(p["id"] for p in judge["experiments"] if p["rule"] == error["criterion_id"])
                error["evidence_ids"].extend(refs)
    return result
