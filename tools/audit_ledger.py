"""CLI wrapper: python tools/audit_ledger.py /data/polybot-maker.db"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.audit import audit  # noqa: E402


def main() -> int:
    result = audit(sys.argv[1])
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
