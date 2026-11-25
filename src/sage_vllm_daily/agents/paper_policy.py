from pathlib import Path

PAPER_RELEVANCE_POLICY = (Path(__file__).with_name("prompts") / "paper_relevance.md").read_text(
    encoding="utf-8"
)
