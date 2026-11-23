"""Parallel reviews must update their own trace entries and preserve redaction."""

import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from sage_vllm_daily.agents.harness import Trace


def test_parallel_trace_indexes_and_statuses_stay_bound_to_their_request():
    secret = "parallel-fixture-credential"
    trace = Trace(secrets=(secret,))
    start = Barrier(8)
    previous_interval = sys.getswitchinterval()

    def write(worker):
        start.wait(timeout=5)
        indices = []
        for sequence in range(50):
            card_id = f"{worker}-{sequence}"
            index = trace.record(
                card_id=card_id,
                detail={f"entry-{n}": f"request-{card_id}: {secret}" for n in range(12)},
            )
            trace.status(index, "validated-" + card_id)
            indices.append(index)
        return indices

    try:
        sys.setswitchinterval(0.00001)
        with ThreadPoolExecutor(max_workers=8) as pool:
            batches = list(pool.map(write, range(8)))
    finally:
        sys.setswitchinterval(previous_interval)
    records = trace.records
    assert sorted(index for batch in batches for index in batch) == list(range(400))
    assert [record["step"] for record in records] == list(range(1, 401))
    assert all(record["status"] == "validated-" + record["card_id"] for record in records)
    assert secret not in trace.to_jsonl()


def test_registering_a_secret_also_redacts_existing_concurrent_records():
    trace = Trace()
    secret = "late-fixture-credential"
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda number: trace.record(card_id=str(number), detail=secret), range(30)))
        pool.submit(trace.add_secret, secret).result(timeout=5)
        list(
            pool.map(lambda number: trace.record(card_id=str(number), detail=secret), range(30, 60))
        )
    assert len(trace.records) == 60
    assert secret not in trace.to_jsonl()
