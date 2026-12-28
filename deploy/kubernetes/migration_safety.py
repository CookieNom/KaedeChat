"""Legacy renderer imports the same migration classifier as the backend image."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from app.core.migration_safety import (
    PREFIX,
    REVIEWED_STAGES,
    revision_history,
    check_upgrade,
    manifest,
    metadata,
    online_revisions,
    safe_upgrade,
    sources,
)

__all__ = ["PREFIX", "REVIEWED_STAGES", "revision_history", "check_upgrade", "manifest", "metadata", "online_revisions", "safe_upgrade", "sources"]
