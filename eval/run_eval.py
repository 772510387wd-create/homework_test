from __future__ import annotations

import json
from pathlib import Path
import sys
import os

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agent import HelpdeskAgent
from app.env_loader import load_dotenv_file
from app.tools import MockTools


def run_eval() -> int:
    root = ROOT
    load_dotenv_file(root / ".env")
    tools = MockTools(root / "data")
    scenarios_path = root / "eval" / "scenarios.json"
    if not os.getenv("OPENAI_API_KEY"):
        print("Missing OPENAI_API_KEY. Set it before running evaluation.")
        return 1

    with scenarios_path.open("r", encoding="utf-8-sig") as f:
        scenarios = json.load(f)

    total = len(scenarios)
    passed = 0

    print(f"Loaded {total} scenarios from {scenarios_path}")
    print("-" * 72)

    for scenario in scenarios:
        agent = HelpdeskAgent(tools)
        session = agent.start_session(scenario["user_id"])

        result = None
        for msg in scenario["messages"]:
            result = agent.handle_turn(session, msg)

        assert result is not None
        ok = result.status == scenario["expected_status"]
        passed += int(ok)

        print(
            f"{scenario['id']}: expected={scenario['expected_status']} "
            f"actual={result.status} confidence={result.confidence:.2f} "
            f"=> {'PASS' if ok else 'FAIL'}"
        )

    print("-" * 72)
    print(f"Pass rate: {passed}/{total} ({passed / total:.0%})")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(run_eval())
