"""Three independent reviews of one executed candidate. The runner owns the tally."""

import subprocess
from concurrent.futures import ThreadPoolExecutor

from .. import runtime
from ..core import FAIL, PASS, UNKNOWN, digest, nonempty, verdict
from .evidence import experiment, supported_status
from .prompts import SOLUTION_JUDGE

MAX_ROUNDS = 3
REVIEW_ERRORS = (LookupError, ValueError, TypeError, RuntimeError, OSError, subprocess.TimeoutExpired)


def ballot(ctx, judge_id, candidate, image, inputs):
    model_names = getattr(ctx.model, "judge_models", (None,) * 3)
    experiments = []
    account = dict(judge_id=judge_id, model=model_names[judge_id - 1], experiments=experiments)
    unknown = dict.fromkeys(ctx.rules, UNKNOWN)
    try:
        label = f"judge/{candidate.name}/{judge_id}"
        artifacts = candidate.artifacts.parent / f"judge-{judge_id}" / "artifacts"
        result = runtime.execute(
            ctx, image, candidate.script, f"{label}/replay", capture=artifacts, outputs=ctx.artifacts
        )
        replay = dict(exit_code=result.code, output=result.output, outputs=digest(artifacts))
        account.update(replay=replay, replay_dir=str(artifacts.relative_to(ctx.root)))

        for remaining in range(MAX_ROUNDS, -1, -1):
            answer = ctx.ask(
                "solution_judge",
                SOLUTION_JUDGE,
                replay=replay,
                judge_id=judge_id,
                remaining=remaining,
                experiments=list(experiments),
                **inputs,
            )
            if nonempty(answer.get("needs_planning")):
                return dict(
                    **account, labels=unknown, status=UNKNOWN, needs_planning=answer["needs_planning"]
                )
            if "run" not in answer:
                break
            requests = answer["run"]
            if not remaining or "rules" in answer:
                raise ValueError("Expected a separate final vote within the experiment budget")
            if (
                not isinstance(requests, dict)
                or not requests
                or not requests.keys() <= ctx.requirements.keys()
            ):
                raise ValueError("A run must name public requirement IDs")
            for key, request in requests.items():
                index = len(experiments) + 1
                record = experiment(ctx, image, artifacts, label, index, key, request)
                if replay["outputs"] != candidate.outputs:
                    # Different encodings can still satisfy the same public requirement.
                    original = experiment(
                        ctx, image, candidate.artifacts, f"{label}/original", index, key, request
                    )
                    record["original"] = original
                    rule = ctx.requirements[key]
                    if supported_status(rule, record) != supported_status(rule, original):
                        record["error"] = "Conflicting evidence between submission and replay"
                experiments.append(record)

        rules = answer["rules"]
        if not isinstance(rules, dict) or set(rules) != set(ctx.rules):
            raise ValueError("Expected one vote per public rule")
        labels, reasons, evidence, claims = {}, {}, {}, {}
        for key in ctx.rules:
            vote = rules[key]
            claim, reason = vote["status"], vote["reason"]
            if claim not in (PASS, FAIL, UNKNOWN) or not nonempty(reason):
                raise ValueError(f"Invalid vote for {key}")
            claims[key], reasons[key] = claim, reason
            labels[key] = UNKNOWN
            if vote.get("counterexample") is True and claim != PASS:
                account.setdefault("counterexamples", []).append(key)
            elif claim == UNKNOWN:
                continue
            index = vote.get("experiment")
            if type(index) is not int or not 1 <= index <= len(experiments):
                raise ValueError(f"Missing experiment for {key}")
            record = experiments[index - 1]
            if record["rule"] != key:
                raise ValueError(f"Wrong experiment for {key}")
            evidence[key] = index
            if claim == supported_status(ctx.requirements[key], record):
                labels[key] = claim
        return dict(
            **account,
            claims=claims,
            labels=labels,
            reasons=reasons,
            evidence=evidence,
            status=verdict(labels),
        )
    except REVIEW_ERRORS as exc:
        return dict(**account, labels=unknown, status=UNKNOWN, error=str(exc))


def confirm_counterexample(ctx, candidate, image, inputs, source, key):
    """Rerun the cited experiment on the submission and ask another judge to check its scope."""
    judge = source["judge_id"] % 3 + 1
    index = source.get("evidence", {}).get(key)
    check = dict(rule=key, reported_by=source["judge_id"], experiment=index, judge_id=judge, status=UNKNOWN)
    if index is None:
        return dict(check, error="Missing supporting experiment")
    record = source["experiments"][index - 1]
    rule = ctx.requirements[key]
    if supported_status(rule, record) != FAIL:
        return dict(check, error="The cited observation does not establish a violation")

    request = dict(script=record["script"], reference=record.get("reference_script"))
    label = f"judge/{candidate.name}/{judge}/confirm"
    rerun = experiment(ctx, image, candidate.artifacts, label, 1, key, request)
    check["rerun"] = rerun
    original = record.get("original", record)
    if supported_status(rule, rerun) != FAIL or any(
        rerun.get(field) != original.get(field) for field in ("probe", "reference")
    ):
        return dict(check, error="The violation did not reproduce on the submitted artifacts")

    try:
        answer = ctx.ask(
            "solution_judge",
            SOLUTION_JUDGE,
            judge_id=judge,
            confirm_rule=key,
            remaining=0,
            experiments=[rerun],
            **inputs,
        )
        if nonempty(answer.get("needs_planning")):
            return dict(check, needs_planning=answer["needs_planning"])
        finding = answer["rules"][key]
        check["finding"] = finding
        if (
            finding["status"] == FAIL
            and finding.get("in_scope") is True
            and type(finding.get("experiment")) is int
            and finding["experiment"] == rerun["id"]
            and nonempty(finding["reason"])
        ):
            check["status"] = FAIL
    except REVIEW_ERRORS as exc:
        check["error"] = str(exc)
    return check


def majority(votes):
    for status in (PASS, FAIL):
        if votes.count(status) >= 2:
            return status
    return UNKNOWN


def tally(ballots, rules, counterexamples=()):
    """Keep the ordinary majority for audit and resolve reported counterexamples separately."""
    winners = {k: majority([b["labels"][k] for b in ballots]) for k in rules}
    overall = majority([b["status"] for b in ballots])
    confirmed = {c["rule"] for c in counterexamples if c["status"] == FAIL}
    for check in counterexamples:
        key = check["rule"]
        winners[key] = FAIL if key in confirmed else UNKNOWN
    disputed = [k for k in rules if winners[k] == UNKNOWN]
    status = overall if not disputed and overall == verdict(winners) else UNKNOWN
    if confirmed:
        status = FAIL
    questions = [b["needs_planning"] for b in (*ballots, *counterexamples) if "needs_planning" in b]
    if questions:
        status = UNKNOWN
    return dict(
        ballots=ballots,
        rules=winners,
        overall=overall,
        disputed=disputed,
        status=status,
        questions=questions,
        counterexamples=list(counterexamples),
    )


def artifact_inventory(candidate):
    """Send the hashes and at most 4 KiB of text from this submission."""
    files = {path: {"sha256": checksum} for path, checksum in candidate.outputs.items()}
    remaining = 4096
    for path, item in files.items():
        if not remaining:
            break
        with (candidate.artifacts / path).open("rb") as stream:
            data = stream.read(remaining + 1)
        if b"\0" not in data:
            item.update(
                preview=data[:remaining].decode("utf-8", errors="replace"), truncated=len(data) > remaining
            )
            remaining -= min(len(data), remaining)
    return files


def review(ctx, candidate, result, public, image):
    # Never expose candidate names, lineage, intent, trusted labels or verdicts of other judges.
    inputs = dict(
        **public,
        script=candidate.script,
        exit_code=result.code,
        output=result.output,
        artifacts=artifact_inventory(candidate),
    )
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(ballot, ctx, i, candidate, image, inputs) for i in (1, 2, 3)]
        ballots = [future.result() for future in futures]
    checks = []
    if not any("needs_planning" in b for b in ballots):
        for source in ballots:
            for key in source.get("counterexamples", []):
                checks.append(confirm_counterexample(ctx, candidate, image, inputs, source, key))
    vote = tally(ballots, ctx.rules, checks)
    ctx.event("vote", name=candidate.name, **vote)
    return vote
