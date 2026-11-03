"""Pure page invariant checks; collector and replay call this on raw Atom."""

from dataclasses import dataclass, field

from sage_vllm_daily.retrieval.http import CollectionError


@dataclass
class PageState:
    page_size: int
    offset: int = 0
    total: int | None = None
    pages: int = 0
    seen: set = field(default_factory=set)

    def accept(self, feed, response_id):
        if feed.start_index != self.offset:
            raise CollectionError("start_index_mismatch", response_id)
        if self.total is not None and feed.total_results != self.total:
            raise CollectionError("total_count_changed", response_id)
        expected = min(self.page_size, max(0, feed.total_results - self.offset))
        if len(feed.papers) != expected:
            raise CollectionError("page_count_mismatch", response_id)
        ids = [paper.arxiv_id for paper in feed.papers]
        if len(ids) != len(set(ids)) or self.seen.intersection(ids):
            raise CollectionError("duplicate_result_in_query", response_id)
        self.total = feed.total_results
        self.seen.update(ids)
        self.offset += len(ids)
        self.pages += 1

    @property
    def complete(self):
        return self.total is not None and self.offset == self.total
