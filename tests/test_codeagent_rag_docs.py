from app.services import codeagent_retrieval


def test_local_docs_search_excludes_archived_material(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(codeagent_retrieval, "REPO_ROOT", tmp_path)
    marker = "indexcleanupmarker"
    for path in ("README.md", "docs/guide.md", "docs/evals/old.md", "docs/superpowers/specs/draft.md"):
        document = tmp_path / path
        document.parent.mkdir(parents=True, exist_ok=True)
        document.write_text(f"# {marker}\n", encoding="utf-8")

    codeagent_retrieval.clear_retrieval_cache()
    try:
        hits = codeagent_retrieval.search_docs(marker)
    finally:
        codeagent_retrieval.clear_retrieval_cache()

    assert {hit["path"] for hit in hits} == {"README.md", "docs/guide.md"}
