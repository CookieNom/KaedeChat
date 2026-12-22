"""Run pip-audit with the reviewed backend exception in EXCEPTIONS.md."""

import os
import sys
from importlib.metadata import version
from pathlib import Path


def audit_args(root: Path, pillow_version: str) -> list[str]:
    args = ["--skip-editable"]
    if pillow_version != "13.0.0":
        return args

    # Reopen the finding if backend code starts using Pillow's arithmetic API.
    this_script = Path(__file__).resolve()
    for directory in ("app", "scripts", "migrations"):
        for source in (root / directory).rglob("*.py"):
            if source.resolve() == this_script:
                continue
            code = source.read_text(encoding="utf-8").lower()
            if "imagemath" in code or "_imagingmath" in code:
                return args
    return [*args, "--ignore-vuln", "CVE-2026-137940"]


if __name__ == "__main__":
    flags = audit_args(Path(__file__).resolve().parents[1], version("Pillow"))
    os.execv(sys.executable, [sys.executable, "-m", "pip_audit", *flags])  # noqa: S606
