"""Build independent research tasks by source identity and requested window."""

import hashlib

from sage_vllm_daily.workflow.contracts import ResearchTask, TaskBatch


def build_tasks(bundle):
    grouped = {}
    for event in bundle.events:
        if event.date_membership == "in_window":
            grouped.setdefault(event.record_id, []).append(event.event_id)
    tasks = []
    for record in bundle.records:
        if record.record_id not in grouped:
            continue
        identity = f"{record.record_id}:{bundle.request.window.model_dump_json()}"
        task_id = "research:" + hashlib.sha256(identity.encode()).hexdigest()
        tasks.append(
            ResearchTask(
                task_id=task_id,
                record_id=record.record_id,
                event_ids=sorted(grouped[record.record_id]),
                material_ids=record.material_ids,
                window=bundle.request.window,
                questions=[
                    "What problem is addressed and by which mechanism?",
                    "Which measurements and conditions support each claimed effect?",
                    "What remains unknown or outside the evidence scope?",
                ],
            )
        )
    return TaskBatch(
        collection_run_id=bundle.run_id,
        tasks=tasks,
        excluded_record_ids=[r.record_id for r in bundle.records if r.record_id not in grouped],
    )
