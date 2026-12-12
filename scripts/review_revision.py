"""Print one synthetic refusal and revision recording."""

import os
import sys


def main() -> None:
    if len(sys.argv) != 1:
        raise SystemExit("usage: python scripts/review_revision.py")
    os.environ["PYDANTIC_AI_NO_BANNER"] = "1"
    from pydantic_ai_decision_inbox.revision import run_revision

    print(run_revision().model_dump_json())


if __name__ == "__main__":
    main()
