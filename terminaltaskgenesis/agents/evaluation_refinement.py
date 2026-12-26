"""Use independently labeled submissions to refine grading, without changing the task."""

from difflib import unified_diff

from ..core import FAIL, PASS, UNKNOWN, Problem, nonempty, require, save, verdict
from ..task import freeze
from .initial_verifier import check_boundaries, compile_suite, grade
from .prompts import repair


def compare(ctx, suite, cases, target):
    rows = []
    for c in cases:
        require(
            c.unchanged(), "solutions", f"Submission {c.name} changed after measurement"
        )
        require(
            c.vote.get("status") in (PASS, FAIL)
            and c.vote["status"] == verdict(c.expected)
            and c.vote["rules"] == c.expected
            and UNKNOWN not in c.expected.values(),
            "solutions",
            f"{c.name} needs a confirmed vote before grading",
        )
        actual = grade(ctx, suite, c.artifacts, c.name, target)
        rows.append(
            dict(
                name=c.name,
                role=c.role,
                split=c.split,
                rule=c.rule,
                parent=c.parent,
                expected=c.expected,
                vote=c.vote.get("status"),
                actual=actual,
                evidence=str((c.artifacts.parent / "submission.json").relative_to(ctx.root)),
                match=actual.keys() == c.expected.keys()
                and all(v != UNKNOWN and (v == PASS) == actual[k] for k, v in c.expected.items()),
            )
        )
    return rows


def summarize(rows):
    positives, negatives, per_rule = [], [], {}
    counts = {PASS: 0, FAIL: 0, UNKNOWN: 0}
    pending, discrepancies = {}, []
    for row in rows:
        expected, actual = row["expected"], row["actual"]
        outcome = verdict(expected)
        counts[outcome] += 1
        passed = all(actual.values())
        if passed and outcome == FAIL:
            positives.append(row["name"])
        if outcome == PASS and not passed:
            negatives.append(row["name"])
        wrong = expected.keys() != actual.keys()
        for rule, status in expected.items():
            if status == UNKNOWN:
                pending.setdefault(row["name"], []).append(rule)
            elif rule in actual and (status == PASS) != actual[rule]:
                wrong = True
                errors = per_rule.setdefault(rule, {"false_positives": [], "false_negatives": []})
                errors["false_negatives" if status == PASS else "false_positives"].append(row["name"])
        if wrong:
            discrepancies.append(row["name"])
    return dict(
        valid=counts[PASS],
        invalid=counts[FAIL],
        unknown=counts[UNKNOWN],
        pending=pending,
        false_positives=positives,
        false_negatives=negatives,
        rule_errors=per_rule,
        discrepancies=discrepancies,
    )


PUBLIC_FIELDS = ("artifact", "operator", "reference", "tolerance", "justification")
PRIVATE_FIELDS = ("observable", "check", "violation")


def public_terms(rule):
    return {"criterion": rule["text"], **{k: rule[k] for k in PUBLIC_FIELDS if k in rule}}


def contract_gaps(ctx):
    """Detect omissions, additions and changed conditions even if all sampled grades agree."""
    public, draft = ctx.requirements, ctx.draft
    checks = ctx.initial.files["checks"]
    changed = {}
    for key in public.keys() & draft.keys():
        terms = public_terms(public[key])
        fields = [k for k in ("criterion", *PUBLIC_FIELDS) if terms.get(k) != draft[key].get(k)]
        if fields:
            changed[key] = fields
    return {
        k: v
        for k, v in {
            "missing_rules": sorted(public.keys() - draft.keys()),
            "extra_rules": sorted(draft.keys() - public.keys()),
            "changed_terms": changed,
            "missing_checks": sorted(public.keys() - checks.keys()),
            "extra_checks": sorted(checks.keys() - public.keys()),
        }.items()
        if v
    }


def revise_rubric(ctx, spec):
    updates = spec.get("rubric_updates", {})
    require(
        isinstance(updates, dict) and updates.keys() <= ctx.requirements.keys(),
        "refinement",
        "Rubric updates must reference public requirements",
    )
    revised = {}
    for key, rule in ctx.requirements.items():
        original = ctx.draft.get(key, {})
        patch = updates.get(key, {})
        require(
            isinstance(patch, dict) and patch.keys() <= set(PRIVATE_FIELDS),
            "refinement",
            f"Only private evaluation methods may change for {key}",
        )
        methods = {field: patch.get(field, original.get(field)) for field in PRIVATE_FIELDS}
        require(
            all(nonempty(value) for value in methods.values()),
            "refinement",
            f"Supply the missing evaluation methods for {key}",
        )
        revised[key] = {"from": original.get("from", []), **public_terms(rule), **methods}
    return revised


def record_revision(ctx, spec, diagnosis):
    revised = revise_rubric(ctx, spec)
    known = ctx.draft.keys() | ctx.requirements.keys()
    rubric_diff = {
        k: {"before": ctx.draft.get(k), "after": revised.get(k)}
        for k in sorted(known)
        if ctx.draft.get(k) != revised.get(k)
    }
    reasons = spec.get("reasons", {})
    require(
        isinstance(reasons, dict) and reasons.keys() <= known and all(nonempty(r) for r in reasons.values()),
        "refinement",
        "Invalid revision reasons",
    )
    diff = {}
    for group in ("checks", "comparisons", "fixtures"):
        old, new = ctx.initial.files.get(group, {}), spec.get(group, {})
        for key in sorted(old.keys() | new.keys()):
            if old.get(key) != new.get(key):
                path = f"{group}/{key}"
                diff[path] = list(
                    unified_diff(
                        old.get(key, "").splitlines(True),
                        new.get(key, "").splitlines(True),
                        fromfile="initial/" + path,
                        tofile="revision/" + path,
                    )
                )
    changed = {k for k in known if f"checks/{k}" in diff or f"comparisons/{k}" in diff} | rubric_diff.keys()
    require(
        changed <= reasons.keys() and (not diff or reasons),
        "refinement",
        "Explain every changed rubric item, check or fixture. Missing reasons for "
        + (", ".join(sorted(changed - reasons.keys())) or "changed fixtures"),
    )
    change = dict(
        diff=diff,
        rubric_diff=rubric_diff,
        reasons=reasons,
        errors=diagnosis["rule_errors"],
        feedback=ctx.repair_reason,
        initial=str(ctx.initial.folder.relative_to(ctx.root)),
    )
    save(ctx.folder / "revision.json", change)
    ctx.event("revision", **change)
    ctx.final_rubric = revised


def diagnose(ctx, rows, filename, action):
    report = summarize(rows)
    if action == "compare":
        report["contract_gaps"] = contract_gaps(ctx)
    save(ctx.folder / filename, dict(cases=rows, **report))
    ctx.event(action, submissions=len(rows), **report)
    return report


class EvaluationRefinement:
    def run(self, ctx) -> None:
        """Compare confirmed development and regression labels, then freeze the corrected suite."""
        require(ctx.development, "solutions", "Missing finalized development set")
        cases = [*ctx.development, *ctx.regressions]
        ctx.grader = ctx.initial
        ctx.final_rubric = {}
        before = compare(ctx, ctx.initial, cases, "verifier")
        diagnosis = diagnose(ctx, before, "before.json", "compare")
        if diagnosis["contract_gaps"] or diagnosis["discrepancies"] or ctx.repair_reason:
            errors = list(diagnosis["rule_errors"].values())
            prompt = repair(
                any(e["false_positives"] for e in errors), any(e["false_negatives"] for e in errors)
            )
            baseline = max(e["seq"] for e in ctx.history if e["action"] == "baseline")
            history = [e for e in ctx.history if e["seq"] > baseline]

            submissions = [c for c in cases if c.role != "nop"]
            confirmed = {c.name for c in cases}
            spec = ctx.ask(
                "refinement",
                prompt,
                instruction=ctx.instruction,
                plan=ctx.plan,
                workspace=ctx.workspace,
                original=ctx.initial.files,
                submissions=[c.evidence() for c in submissions],
                controls=[c.evidence() for c in cases if c.role == "nop"],
                correct=[c.name for c in submissions if c.status == PASS],
                incorrect=[c.name for c in submissions if c.status == FAIL],
                grades=before,
                diagnosis=diagnosis,
                feedback=ctx.repair_reason,
                attempts=[
                    e
                    for e in history
                    if (
                        e["stage"] == "solutions"
                        and (
                            (e["action"] == "submission" and e["name"] in confirmed)
                            or (e["action"] == "result" and e["label"].split("/")[0] in confirmed)
                        )
                    )
                    or (
                        e["stage"] == "refinement" and e["action"] == "result" and e["attempt"] == ctx.attempt
                    )
                ],
                previous_refinements=[
                    e for e in history if e["action"] in ("revision", "rescore", "rollback")
                ],
            )
            if "need_evidence" in spec:
                key = spec["need_evidence"]
                require(key in ctx.rules, "refinement", "Unknown evidence request")
                errors = diagnosis["rule_errors"].get(key, {})
                disputed = [name for group in errors.values() for name in group]
                name = spec.get("submission")
                if not name and len(disputed) == 1:
                    name = disputed[0]
                if name:
                    require(name in confirmed, "refinement", "Recheck a known submission")
                    ctx.review_request = (name, key)
                else:
                    require(not disputed, "refinement", "Identify the disputed submission to recheck")
                    ctx.extra_target = key
                ctx.event("need_evidence", rule=key, submission=name)
                raise Problem("solutions", f"Recheck {key} with fresh judge experiments")
            ctx.grader = compile_suite(ctx, spec, "revision")
            record_revision(ctx, spec, diagnosis)
            check_boundaries(ctx, ctx.grader, "refinement")
            after = compare(ctx, ctx.grader, cases, "refinement")
            remaining = diagnose(ctx, after, "after.json", "rescore")["discrepancies"]
            require(not remaining, "refinement", f"Revision still disagrees on {remaining}")
        save(ctx.folder / "rubric.json", ctx.rubric)
        freeze(ctx)
