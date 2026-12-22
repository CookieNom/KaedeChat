from pathlib import Path

from scripts.audit_dependencies import audit_args


def test_pillow_exception_requires_reviewed_version_and_no_image_math(tmp_path: Path) -> None:
    source = tmp_path / "app" / "preview.py"
    source.parent.mkdir()
    source.write_text("from PIL import Image")
    assert audit_args(tmp_path, "13.0.0") == ["--skip-editable", "--ignore-vuln", "CVE-2026-137940"]
    assert audit_args(tmp_path, "13.0.1") == ["--skip-editable"]

    for module in ("ImageMath", "_imagingmath"):
        source.write_text(f"from PIL import {module}")
        assert audit_args(tmp_path, "13.0.0") == ["--skip-editable"]
