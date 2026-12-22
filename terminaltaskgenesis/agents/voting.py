"""Three independent reviews of one executed candidate. The runner owns the tally."""

from concurrent.futures import ThreadPoolExecutor

from ..core import FAIL, PASS, UNKNOWN, nonempty, verdict
from .prompts import SOLUTION_JUDGES


def ballot(ctx, judge_id, inputs):
    model_names = getattr(ctx.model, "judge_models", (None,) * 3)
    account = dict(judge_id=judge_id, model=model_names[judge_id - 1])
    try:
        answer = ctx.ask("solution_judge", SOLUTION_JUDGES[judge_id - 1], judge_id=judge_id, **inputs)
        rules = answer["rules"]
        if not isinstance(rules, dict) or set(rules) != set(ctx.rules):
            raise ValueError("Expected one vote per public rule")
        labels, reasons = {}, {}
        for key in ctx.rules:
            label, reason = rules[key]["status"], rules[key]["reason"]
            if label not in (PASS, FAIL, UNKNOWN) or not nonempty(reason):
                raise ValueError(f"Invalid vote for {key}")
            labels[key], reasons[key] = label, reason
        return dict(**account, labels=labels, reasons=reasons, status=verdict(labels))
    except (LookupError, ValueError, TypeError, RuntimeError, OSError) as exc:
        # An unavailable judge cannot reduce the threshold for the other two.
        return dict(**account, labels=dict.fromkeys(ctx.rules, UNKNOWN), status=UNKNOWN, error=str(exc))


def majority(votes):
    for status in (PASS, FAIL):
        if votes.count(status) >= 2:
            return status
    return UNKNOWN


def tally(ballots, measured):
    """Require both a per-rule majority and a majority for the same overall verdict."""
    winners = {k: majority([b["labels"][k] for b in ballots]) for k in measured}
    overall = majority([b["status"] for b in ballots])
    disputed = [k for k in measured if winners[k] == UNKNOWN or winners[k] != measured[k]]
    status = overall if not disputed and overall == verdict(winners) else UNKNOWN
    return dict(ballots=ballots, rules=winners, overall=overall, disputed=disputed, status=status)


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


def review(ctx, candidate, result, public):
    # Never expose candidate names, lineage, intent, trusted labels or verdicts of other judges.
    readings = {}
    for key, record in candidate.observations.items():
        readings[key] = {
            field: record.get(field)
            for field in (
                "artifact",
                "observable",
                "observed",
                "repeat",
                "operator",
                "reference",
                "tolerance",
            )
        }
        readings[key]["present"] = (candidate.artifacts / record["artifact"]).exists()
    inputs = dict(
        **public,
        criteria=ctx.criteria,
        observations=readings,
        script=candidate.script,
        exit_code=result.code,
        output=result.output,
        artifacts=artifact_inventory(candidate),
    )
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(ballot, ctx, i, inputs) for i in (1, 2, 3)]
        ballots = [future.result() for future in futures]
    vote = tally(ballots, candidate.expected)
    ctx.event("vote", name=candidate.name, **vote)
    return vote
