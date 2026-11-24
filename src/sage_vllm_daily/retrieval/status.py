"""User-visible collection state; zero records never erases an incomplete request."""


def collection_status_text(bundle):
    unfinished = [q.query_id for q in bundle.queries if q.status in {"pending", "partial"}]
    if bundle.status == "complete":
        return f"请求成功，本次查询结果为 {len(bundle.records)} 条。"
    label = "部分完成" if bundle.status == "partial" else "请求失败，结果未确认"
    scopes = list(dict.fromkeys([*unfinished, *(failure.scope for failure in bundle.failures)]))
    return label + "；未完成查询/范围：" + (", ".join(scopes) or "见采集失败清单")
