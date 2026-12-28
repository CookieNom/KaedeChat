"""Export application field types and legacy role mappings for offline use."""

import ast
import json
import re
from pathlib import Path


def bound(expr):
    if isinstance(expr, ast.Constant) and type(expr.value) is int:
        return expr.value
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Mult):
        return bound(expr.left) * bound(expr.right)
    raise ValueError("unsupported setting bound")


bounds = {}
HERE = Path(__file__).resolve().parent
DEPLOY = HERE.parents[1]
roles = json.loads((DEPLOY / "kubernetes/environment-keys.json").read_text())
keys = set().union(*roles.values())
keys.update(
    re.findall(r"^(\w+)=", (DEPLOY / "reference.env.example").read_text(), re.M)
)
keys.update(("KAEDE_NAMESPACE", "KAEDE_IMAGE_REPOSITORY", "LIVEKIT_TURN_DOMAIN", "PROMETHEUS_ALERTMANAGER"))
fields = {k: "string" for k in keys}
for node in ast.parse(
    (DEPLOY.parent / "backend/app/core/settings.py").read_text()
).body:
    if isinstance(node, ast.ClassDef) and node.name in (
        "Settings",
        "StorageSettings",
        "PhotoDNASettings",
    ):
        for field in node.body:
            if not isinstance(field, ast.AnnAssign):
                continue
            key = "KAEDE_" + field.target.id.upper()
            if key in keys:
                kind = ast.unparse(field.annotation).split(" | ")[0]
                fields[key] = {
                    "int": "integer",
                    "bool": "boolean",
                    "float": "number",
                }.get(kind, "string")
                if kind == "int" and isinstance(field.value, ast.Call):
                    for kw in field.value.keywords:
                        if kw.arg in ("ge", "le"):
                            try:
                                value = bound(kw.value)
                            except ValueError:
                                continue
                            bounds.setdefault(key, {})[kw.arg] = value
for key in fields:
    if (
        key.endswith(("_ENABLED", "_CREATE_BUCKETS"))
        or key == "ALLOW_NONPRODUCTION_DEPLOYMENT"
    ):
        fields[key] = "boolean"
    if key.endswith(("_PORT", "_WORKERS")):
        fields[key] = "integer"
    if (
        key.endswith(
            (
                "_SECRET",
                "_TOKEN",
                "_PASSWORD",
                "_KEY",
                "_CREDENTIALS",
                "_B64",
                "_DATABASE_URL",
                "_DRAGONFLY_URL",
                "_SMTP_URL",
                "_EVIDENCE_KEY",
                "_SECRET_KEY",
            )
        )
        and key != "KAEDE_TURNSTILE_SITE_KEY"
    ):
        fields[key] = "secret"
(HERE / "metadata.json").write_text(
    json.dumps(
        {"roles": roles, "fields": fields, "bounds": bounds}, sort_keys=True, indent=2
    )
    + "\n"
)
