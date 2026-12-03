"""Inspect the installed rules, prompt and production import boundaries."""

import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from policy import startup_selfcheck


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    result = startup_selfcheck()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["ok"] else 2)
