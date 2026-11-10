"""Run the recorder on demo data for development: python scripts/dev.py [port]. No account, no network."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("TING_DEMO", "1")
os.environ.setdefault("DB_PATH", str(ROOT / "data" / "demo.db"))
os.environ.setdefault("BACKUP_DIR", str(ROOT / "data" / "backups"))
os.environ.setdefault("TOKEN_FILE", str(ROOT / "data" / "recorder-token"))
os.environ.setdefault("TZ", "America/New_York")
os.environ["PORT"] = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("PORT", "8793")

from ting_recorder.main import main  # noqa: E402

main([])
