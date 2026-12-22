"""Three independent reviews of one executed candidate. The runner owns the tally."""

import subprocess
from concurrent.futures import ThreadPoolExecutor

from .. import runtime
from ..core import FAIL, PASS, UNKNOWN, digest, nonempty, verdict
from .evidence import experiment, supported_status
from .prompts import SOLUTION_JUDGE

MAX_ROUNDS = 3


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
            if claim == UNKNOWN:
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
    except (LookupError, ValueError, TypeError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        return dict(**account, labels=unknown, status=UNKNOWN, error=str(exc))


def majority(votes):
    for status in (PASS, FAIL):
        if votes.count(status) >= 2:
            return status
    return UNKNOWN


def tally(ballots, rules):
    """Require both a per-rule majority and a majority for the same overall verdict."""
    winners = {k: majority([b["labels"][k] for b in ballots]) for k in rules}
    overall = majority([b["status"] for b in ballots])
    disputed = [k for k in rules if winners[k] == UNKNOWN]
    status = overall if not disputed and overall == verdict(winners) else UNKNOWN
    questions = [b["needs_planning"] for b in ballots if "needs_planning" in b]
    if questions:
        status = UNKNOWN
    return dict(
        ballots=ballots, rules=winners, overall=overall, disputed=disputed, status=status, questions=questions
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
    vote = tally(ballots, ctx.rules)
    ctx.event("vote", name=candidate.name, **vote)
    return vote
