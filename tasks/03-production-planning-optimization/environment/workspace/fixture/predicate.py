def evaluate(parameter_rows, result):
    present = {row["row_id"] for row in parameter_rows}
    required = set(result["diagnosis"]["required_row_ids"])
    return {
        "infeasible": result["status"] == "infeasible" and required.issubset(present),
        "result_field_refs": ["status", "diagnosis.required_row_ids"]
    }
