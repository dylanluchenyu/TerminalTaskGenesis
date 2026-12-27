"""Port of analyze_ideas_semantic_similarity.py and dedup_ideas.py (see LICENSE)."""

from functools import lru_cache
from pathlib import Path


def concatenate_idea(idea):
    """Keep cited evidence out of the text used for idea comparison."""
    output = "Problem: " + idea["problem"].strip() + "\n"
    output += "Initial state: " + idea["initial_state"].strip() + "\n"
    output += "Operation: " + idea["operation"].strip() + "\n"
    output += "Outcome: " + idea["outcome"].strip()
    return output


@lru_cache(maxsize=1)
def _encoder(directory):
    if directory and not Path(directory).is_dir():
        raise ValueError("Provide a local MiniLM model directory")
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError as exc:
        raise RuntimeError("Install sentence-transformers for local embedding similarity") from exc
    if directory:
        return SentenceTransformer(directory, local_files_only=True, device="cpu")
    return SentenceTransformer(
        "sentence-transformers/all-MiniLM-L6-v2",
        revision="1110a243fdf4706b3f48f1d95db1a4f5529b4d41",
        device="cpu",
    )


def cosine_similarity(directory, all_ideas):
    """Port of the upstream MiniLM encoding and pairwise comparison."""
    model = _encoder(directory)
    operations = [text.partition("\nOperation: ")[2] or text for text in all_ideas]
    embeddings = model.encode(operations, show_progress_bar=False)
    similarity_matrix = model.similarity(embeddings, embeddings)
    similarity_matrix.fill_diagonal_(0)
    return similarity_matrix.tolist()


def deduplicate(ctx, history, candidates):
    """Greedy upstream filter. Every historical row vetoes repeats, even if itself retired."""
    all_ideas = history + candidates
    matrix = cosine_similarity(ctx.research.embedding_model, all_ideas) if len(all_ideas) > 1 else [[0]]
    threshold = ctx.research.similarity_threshold
    final_ideas = []
    filter_idx = set()
    for i in range(len(all_ideas)):
        if i in filter_idx:
            continue
        if i >= len(history):
            final_ideas.append(i - len(history))
        for j in range(max(i + 1, len(history)), len(all_ideas)):
            if matrix[i][j] > threshold or all_ideas[j] == all_ideas[i]:
                filter_idx.add(j)
    return final_ideas, matrix, threshold
