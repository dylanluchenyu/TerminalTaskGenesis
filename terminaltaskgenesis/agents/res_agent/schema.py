"""Technical sources, candidate ideas and the handoff to Planning."""

from ...protocols.schemas import FEEDBACK, POSITIVE, RECORD, RECORDS, S, TEXT, arr, choice, obj, optional

SOURCE = dict(RECORD, required=["id", "site", "url", "text"], properties=dict.fromkeys(
    ("id", "site", "url", "text"), TEXT
) | dict(channel=TEXT, title=S, doi=TEXT, abstract=S))
TASK_IDEA = obj(problem=TEXT, initial_state=TEXT, operation=TEXT, outcome=TEXT)
PROPOSAL = obj(
    task_idea=TASK_IDEA, materials=dict(RECORD, minProperties=1, additionalProperties=obj(url=TEXT, quote=TEXT, fact=TEXT))
)
INPUTS = {
    "search": obj(topic=TEXT, grounding_materials=arr(SOURCE), past_queries=RECORDS, sites=arr(TEXT),
                  communities=dict(RECORD, additionalProperties=TEXT), feedback=FEEDBACK),
    "material_score": optional(obj(topic=TEXT, sources=arr(SOURCE, minItems=1), feedback=FEEDBACK), "feedback"),
    "research": obj(topic=TEXT, sources=arr(SOURCE, minItems=1), ideas_n=POSITIVE, existing_ideas=arr(TASK_IDEA),
                    feedback=FEEDBACK),
}


def replies(role, inputs):
    if role == "search":
        channels = [
            obj(channel=choice(["github", "crossref"]), query=TEXT),
            obj(channel=choice(["docs"]), query=TEXT, url=TEXT),
        ]
        if inputs.get("communities"):
            channels.append(obj(channel=choice(["stackexchange"]), site=choice(inputs["communities"]), query=TEXT))
        result = [obj(searches=arr({"anyOf": channels}, minItems=1, maxItems=4))]
        if inputs.get("past_queries"):
            result.append(obj(stop=TEXT))
        return result
    if role == "material_score":
        score = dict(type="number", minimum=1, maximum=10)
        return [obj(scores=obj(**{s["id"]: score for s in inputs["sources"]}))]
    if role == "research":
        count = inputs["ideas_n"]
        citation = obj(id=choice(s["id"] for s in inputs["sources"]), quote=TEXT, fact=TEXT)
        idea = obj(task_idea=TASK_IDEA, materials=arr(citation, minItems=1))
        return [obj(ideas=arr(idea, minItems=count, maxItems=count)), obj(infeasible=TEXT)]
