"""Technical sources, candidate ideas and the handoff to Planning."""

from ...protocols.schemas import FEEDBACK, POSITIVE, RECORD, RECORDS, TEXT, arr, choice, obj, optional

SOURCE = dict(RECORD, required=["id", "site", "url", "text"], properties=dict.fromkeys(
    ("id", "site", "url", "text"), TEXT
))
PROPOSAL = obj(
    task_idea=TEXT, materials=dict(RECORD, minProperties=1, additionalProperties=obj(url=TEXT, quote=TEXT, fact=TEXT))
)
INPUTS = {
    "search": obj(topic=TEXT, grounding_materials=arr(SOURCE), past_queries=RECORDS, sites=arr(TEXT), feedback=FEEDBACK),
    "material_score": optional(obj(topic=TEXT, sources=arr(SOURCE, minItems=1), feedback=FEEDBACK), "feedback"),
    "research": obj(topic=TEXT, sources=arr(SOURCE, minItems=1), ideas_n=POSITIVE, existing_ideas=arr(TEXT),
                    feedback=FEEDBACK),
}


def replies(role, inputs):
    if role == "search":
        return [optional(obj(query=TEXT, documentation=TEXT), "documentation"), obj(stop=TEXT)]
    if role == "material_score":
        score = dict(type="number", minimum=1, maximum=10)
        return [obj(scores=obj(**{s["id"]: score for s in inputs["sources"]}))]
    if role == "research":
        count = inputs["ideas_n"]
        citation = obj(id=choice(s["id"] for s in inputs["sources"]), quote=TEXT, fact=TEXT)
        idea = obj(problem=TEXT, initial_state=TEXT, operation=TEXT, outcome=TEXT,
                   materials=arr(citation, minItems=1))
        return [obj(ideas=arr(idea, minItems=count, maxItems=count)), obj(infeasible=TEXT)]
