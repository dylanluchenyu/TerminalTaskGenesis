"""Three independent reviews of one executed candidate. The runner owns the tally."""

import json
import subprocess

from .. import runtime
from ..core import FAIL, PASS, UNKNOWN, artifact_attributes, digest, nonempty, verdict
from .evidence import experiment, probe_fields, supported_status
from .prompts import SOLUTION_JUDGE

MAX_ROUNDS = 3
REVIEW_ERRORS = (LookupError, ValueError, TypeError, RuntimeError, OSError, subprocess.TimeoutExpired)


def validate_vote(key: str, vote: dict, *, confirmation=False) -> None:
    """A conclusive claim or a reported witness must identify an executed experiment."""
    flag = "in_scope" if confirmation else "counterexample"
    if not isinstance(vote, dict) or vote.keys() - {"status", "reason", "experiment", flag}:
        raise ValueError(f"Unexpected vote fields for {key}")
    status, index = vote.get("status"), vote.get("experiment")
    if status not in (PASS, FAIL, UNKNOWN) or not nonempty(vote.get("reason")):
        raise ValueError(f"Invalid vote for {key}")
    if type(vote.get(flag, None if confirmation else False)) is not bool or (
        status == PASS and vote.get("counterexample")
    ):
        raise ValueError(f"Invalid {flag} for {key}")
    if status != UNKNOWN or vote.get(flag) or index is not None:
        if type(index) is not int or index < 1:
            raise ValueError(f"Missing experiment for {key}")


def ballot(ctx, judge_id, candidate, image, inputs):
    """Replay once and collect one independent review, with at most MAX_ROUNDS probe requests."""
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
        replay_attributes = artifact_attributes(artifacts)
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
                or (not experiments and requests.keys() != ctx.requirements.keys())
            ):
                raise ValueError("Use public IDs and include every requirement in the first run")
            for key, request in requests.items():
                index = len(experiments) + 1
                record = experiment(ctx, image, artifacts, label, index, key, request)
                if replay["outputs"] != candidate.outputs or replay_attributes != candidate.attributes:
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
            validate_vote(key, vote)
            claim, reason = vote["status"], vote["reason"]
            claims[key], reasons[key] = claim, reason
            labels[key] = UNKNOWN
            if vote.get("counterexample") is True and claim != PASS:
                account.setdefault("counterexamples", []).append(key)
            elif claim == UNKNOWN and vote.get("experiment") is None:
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

    request = dict(script=record["script"])
    if "reference_script" in record:
        request["reference"] = record["reference_script"]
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
        if not isinstance(answer.get("rules"), dict) or set(answer["rules"]) != {key}:
            raise ValueError("Confirmation must address exactly the reported rule")
        finding = answer["rules"][key]
        validate_vote(key, finding, confirmation=True)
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
    files = {path: attrs.copy() for path, attrs in candidate.attributes.items()}
    remaining = 4096
    for path, checksum in candidate.outputs.items():
        item = files[path]
        item["sha256"] = checksum
        if not remaining:
            continue
        with (candidate.artifacts / path).open("rb") as stream:
            data = stream.read(remaining + 1)
        if b"\0" not in data:
            item.update(
                preview=data[:remaining].decode("utf-8", errors="replace"), truncated=len(data) > remaining
            )
            remaining -= min(len(data), remaining)
    return files


def review_instruction(ctx) -> str:
    """Append only the runner's per-ID command interface to a copy of the public text."""
    fields = {key: probe_fields(rule) for key, rule in ctx.requirements.items()}
    return ctx.instruction + "\n## Runner metadata (required run fields by ID)\n" + json.dumps(fields)


def submit_review(pool, ctx, candidate, public, image):
    """Submit three blind replays without waiting inside a worker."""
    inputs = dict(
        **public,
        script=candidate.script,
        exit_code=candidate.exit_code,
        output=candidate.output,
        artifacts=artifact_inventory(candidate),
    )
    inputs["instruction"] = review_instruction(ctx)
    seats = [pool.submit(ballot, ctx, i, candidate, image, inputs) for i in (1, 2, 3)]
    return inputs, seats


def finish_review(ctx, candidate, image, inputs, seats):
    """The coordinator gathers seats in order before checking counterexamples."""
    ballots = [seat.result() for seat in seats]
    checks = []
    if not any("needs_planning" in b for b in ballots):
        for source in ballots:
            for key in source.get("counterexamples", []):
                checks.append(confirm_counterexample(ctx, candidate, image, inputs, source, key))
    vote = tally(ballots, ctx.rules, checks)
    ctx.event("vote", name=candidate.name, **vote)
    return vote
