"""Grade a frozen handoff and project only task evidence into the refinement context."""

from concurrent.futures import ThreadPoolExecutor
import json

from ...harness.core import EVENT_CONTEXT, FAIL, PASS, UNKNOWN, InfrastructureError, Problem, require, save, verdict
from ..initial_verifier import CheckerError, check_boundaries, compile_suite, grade
from ..sol_agent.evidence import artifact_inventory


def complete_labels(case, criteria):
    """Only submissions rejected before judging can lack criterion labels."""
    if case.precheck:
        return case.expected == {} and not case.judge_results
    return case.expected.keys() == criteria.keys() and all(v in (PASS, FAIL, UNKNOWN) for v in case.expected.values())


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
        require(complete_labels(case, ctx.criteria) and case.status != UNKNOWN and row == case.evidence(),
                "solutions", f"Incomplete labels or inconsistent evidence for {case.name}")
        cases[f"solution-{i:03d}"] = case
    mapping = {key: c.name for key, c in cases.items()}
    save(ctx.folder / "solution-map.json", mapping)
    ctx.event("solution_map", mapping=mapping)
    return cases


def discrepancy(kind, solution, rule, expected, actual, evidence, **details):
    return dict(error_type=kind, solution_id=solution, criterion_id=rule,
                expected=expected, actual=actual, evidence_ids=[evidence], **details)


def overall(actual, criteria):
    """An incomplete row has no all-pass verdict."""
    if not actual or actual.keys() != criteria.keys() or any(type(v) is not bool for v in actual.values()):
        return None
    return PASS if all(actual.values()) else FAIL


def recompare(current, labels):
    """Recompute comparisons from the same execution after effective label changes."""
    errors = [e for e in current["errors"] if e["error_type"] in ("checker_error", "contract_error")]
    complete = not errors and len(current["cases"]) == len(labels)
    points, totals, rows = {}, dict(compared=0, matched=0), []
    for row in current["cases"]:
        name = row["solution_id"]
        expected = labels[name]
        label = FAIL if row.get("precheck") else verdict(expected)
        actual = row["actual"]
        overall_match = row["actual_label"] == label
        if row["actual_label"] is None:
            complete = False
        elif label != UNKNOWN:
            totals["compared"] += 1
            totals["matched"] += overall_match
        match = overall_match
        for key, status in expected.items():
            counts = points.setdefault(key, dict(compared=0, matched=0))
            if status == UNKNOWN or type(actual.get(key)) is not bool:
                continue
            value = actual[key]
            counts["compared"] += 1
            if (status == PASS) == value:
                counts["matched"] += 1
            else:
                match = False
                errors.append(discrepancy("false_positive" if value else "false_negative", name, key,
                                          status, PASS if value else FAIL, row["evidence_id"]))
        rows.append(dict(row, expected=expected.copy(), label=label, match=match))
    return dict(current, cases=rows, errors=errors, complete=complete,
                statistics=dict(criteria=points, overall=totals))


def evaluate(ctx, suite, version, cases, labels, *, candidate=None, criterion=None):
    scope = f"attempt-{ctx.attempt}/v{version}" if ctx.attempt else f"v{version}"
    criteria = ctx.criteria
    if candidate is not None:
        scope += f"/candidate-{candidate}"
    if criterion is not None:
        criteria = {criterion: ctx.criteria[criterion]}
        labels = {name: {criterion: row[criterion]} if row else {} for name, row in labels.items()}
    gaps = suite.files["checks"].keys() ^ criteria.keys()
    errors = [
        discrepancy("contract_error", None, key if key in ctx.criteria else None, None, None,
                    f"{scope}/checks/{key}", detail=f"Missing or undeclared check: {key}")
        for key in sorted(gaps)
    ]

    def score(name):
        ref = f"{scope}/{name}"
        if cases[name].precheck:
            return dict(solution_id=name, actual={}, actual_label=FAIL, precheck=cases[name].precheck,
                        evidence_id=ref), None
        token = EVENT_CONTEXT.set(dict(version=version, solution_id=name, evidence_id=ref))
        failures, observations = {}, {}
        issue = None
        try:
            actual = {} if gaps else grade(ctx, suite, cases[name].artifacts, name, "refinement",
                                           observations=failures, worker_evidence=observations)
        except CheckerError as exc:
            actual = exc.partial
            key = criterion if criterion is not None else exc.rule
            issue = discrepancy(exc.kind, name, key, labels[name].get(key), None, ref, detail=str(exc))
            if exc.diagnostic:
                issue["diagnostic"] = exc.diagnostic
        finally:
            EVENT_CONTEXT.reset(token)
        status = None if issue else overall(actual, criteria)
        if not gaps and issue is None and status is None:
            issue = discrepancy("contract_error", name, criterion, None, None, ref, detail="Incomplete criterion grades")
        row = dict(solution_id=name, actual=actual, actual_label=status,
                   evidence_id=ref, failures=failures, observations=observations)
        return row, issue

    # Docker enforces the same three-container limit across all stages.
    with ThreadPoolExecutor(max_workers=3) as pool:
        rows = []
        for row, issue in pool.map(score, cases):
            rows.append(row)
            if issue:
                errors.append(issue)
    if criterion is None and not gaps and any(e["criterion_id"] is None for e in errors):
        errors = isolate_faults(ctx, suite, version, rows, cases, labels, errors)
    return recompare(dict(version=version, cases=rows, errors=errors), labels)


def isolated(ctx, checks, key, folder):
    suite = compile_suite(ctx, {"checks": {key: checks[key]}}, folder, criterion_ids=[key])
    check_boundaries(ctx, suite, "refinement")
    return suite


def isolate_faults(ctx, suite, version, rows, cases, labels, errors):
    """RewardKit may abort before identifying a rule. Probe only unscored checks on those handoffs."""
    missing = {e["solution_id"] for e in errors if e["criterion_id"] is None}
    localized = set()
    for index, key in enumerate(ctx.criteria):
        selected = {r["solution_id"]: cases[r["solution_id"]] for r in rows
                    if r["solution_id"] in missing and key not in r["actual"]}
        if not selected:
            continue
        event = ctx.event("isolate", version=version, criterion_id=key, submissions=list(selected))
        probe = isolated(ctx, suite.files["checks"], key, f"diagnose-{event}")
        report = evaluate(ctx, probe, version, selected, {s: labels[s] for s in selected},
                          candidate=f"diagnose-{index}", criterion=key)
        for fault in report["errors"]:
            if fault["error_type"] in ("checker_error", "contract_error"):
                errors.append(fault)
                localized.add(fault["solution_id"])
    return [e for e in errors if e["criterion_id"] is not None or e["solution_id"] not in localized]


def apply_patch(ctx, version, cases, labels, current, checks, groups, log):
    """Each proposed criterion must run, fix its targets and preserve every reproduced violation."""
    folder = ctx.folder / f"v{version}"
    log.update(accepted=[], rejected={})
    base = ctx.grader.files["checks"]
    accepted, rejected = log["accepted"], log["rejected"]

    def conflicts(key, report):
        group = groups[key]
        required = {p["solution_id"] for p in group["problems"]
                    if p["error_type"] in ("false_positive", "false_negative")}
        required.update(c["solution_id"] for c in group["confirmed"] if c["expected"] == FAIL)
        failures = {r["solution_id"]: r["failures"][key]["reason"] for r in report["cases"]
                    if key in r.get("failures", {})}
        faults = []
        for error in report["errors"]:
            if error["criterion_id"] != key:
                continue
            if error["error_type"] in ("checker_error", "contract_error"):
                faults.append(error)
            elif error["solution_id"] in required:
                reason = failures.get(error["solution_id"])
                faults.append(dict(error, detail=reason) if reason else error)
        return faults

    for index, (key, check) in enumerate(checks.items(), 1):
        save(folder / f"candidate-{index}.json", {"checks": {key: check}})
        try:
            if base.get(key) == check:
                raise ValueError("The proposed criterion is unchanged")
            suite = isolated(ctx, checks, key, f"v{version}/candidate-{index}")
        except InfrastructureError:
            raise
        except (Problem, ValueError, RuntimeError) as exc:
            kind = exc.kind if isinstance(exc, CheckerError) else "contract_error"
            rejected[key] = [discrepancy(kind, None, key, None, None,
                                         f"v{version}/candidate-{index}", detail=str(exc))]
            continue

        result = evaluate(ctx, suite, version, cases, labels, candidate=index, criterion=key)
        save(folder / f"candidate-{index}-scores.json", result)
        faults = conflicts(key, result)
        if faults:
            rejected[key] = faults
        else:
            accepted.append(key)

    # A singleton candidate already has a full score matrix. Otherwise verify the
    # exact merged version, dropping only edits that regress on that execution.
    retry = None
    while accepted and len(base) > 1:
        merged = {**base, **{key: checks[key] for key in accepted}}
        suite = compile_suite(ctx, {"checks": merged}, f"v{version}/{retry or 'suite'}")
        check_boundaries(ctx, suite, "refinement")
        result = evaluate(ctx, suite, version, cases, labels, candidate=retry)
        failed = {key: errors for key in accepted if (errors := conflicts(key, result))}
        if not failed:
            break
        rejected.update(failed)
        accepted[:] = [key for key in accepted if key not in failed]
        retry = f"suite-{len(accepted)}"
    if accepted:
        ctx.grader, current = suite, result

    ctx.event("rescore", version=version, effective_version=current["version"], cases=len(current["cases"]),
              accepted=accepted, rejected=list(rejected), errors=current["errors"])
    return current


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
