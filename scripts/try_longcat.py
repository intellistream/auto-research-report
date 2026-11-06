"""One bounded live structured call, no PR retrieval. Reads LONGCAT_API_KEY."""

import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pydantic import BaseModel  # noqa: E402

from sage_vllm_daily.agents import AgentHarness, Budget, HarnessError, LLMClient  # noqa: E402
from sage_vllm_daily.config import ModelConfig  # noqa: E402


class Health(BaseModel):
    status: Literal["ok"]


def main():
    try:
        config = replace(ModelConfig.from_env("longcat"), max_tokens=256, timeout_seconds=30)
        with LLMClient(config) as client:
            result = AgentHarness(client, max_retries=0).run_structured(
                "research",
                'Return only JSON {"status":"ok"}.',
                "Connection check",
                Health,
                Budget("longcat-smoke", max_tokens=2048, max_seconds=30),
            )
            print(
                json.dumps(
                    {
                        "status": result.status,
                        "requested_model": config.model,
                        "reported_model": client.trace.records[-1].get("model"),
                        "scope": "connectivity and structured parsing only, not report quality",
                    }
                )
            )
        return 0
    except (ValueError, HarnessError) as error:
        # Do not print service responses, request data or credentials.
        print(
            json.dumps(
                {
                    "status": "failed",
                    "error_type": type(error).__name__,
                    "action": "Check LONGCAT_API_KEY, model settings and service availability",
                }
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
