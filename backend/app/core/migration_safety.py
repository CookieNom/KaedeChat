"""Conservative, non-executing classification of append-only Alembic upgrades."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from pathlib import Path

PREFIX = "backend/migrations/"
TYPES = {
    "sa.BigInteger",
    "sa.Integer",
    "sa.SmallInteger",
    "sa.String",
    "sa.Text",
    "sa.Boolean",
    "sa.Date",
    "sa.DateTime",
    "sa.Time",
    "sa.LargeBinary",
    "sa.Float",
    "sa.Numeric",
    "sa.JSON",
    "sa.Uuid",
    "JSONB",
    "postgresql.JSONB",
    "postgresql.UUID",
    "postgresql.ARRAY",
}
CONSTRUCTORS = TYPES | {
    "sa.Column",
    "sa.PrimaryKeyConstraint",
    "sa.ForeignKeyConstraint",
    "sa.UniqueConstraint",
    "sa.CheckConstraint",
    "sa.true",
    "sa.false",
    "sa.func.now",
}
IMPORTS = {
    "import sqlalchemy as sa",
    "from alembic import op",
    "from sqlalchemy.dialects import postgresql",
    "from sqlalchemy.dialects.postgresql import JSONB",
    "from __future__ import annotations",
    "from collections.abc import Sequence",
}

# PostgreSQL folds unquoted identifiers and truncates them to 63 bytes. Match
# only names which refer to exactly the table tracked by the classifier.
IDENT = r"[a-z_][a-z_0-9]{0,62}"
COMPARISON = r"\s*(?:>=|<=|<>|=|>|<)\s*(?:-?[0-9]+|true|false)"
CHOICE = r"'[a-z_0-9-]+'"
CHECK = rf"{IDENT}(?:{COMPARISON}| IN \({CHOICE}(?:, *{CHOICE})*\))?"
PREDICATE = rf"(?:{IDENT} AND )?{IDENT} IS (?:NOT )?NULL"
SEED = rf"INSERT INTO ({IDENT}) *\(id\) VALUES *\(1\);?"  # noqa: S608 - match syntax without executing SQL
VALIDATE = rf"ALTER TABLE {IDENT} VALIDATE CONSTRAINT {IDENT};?"

# Revision -> SHA-256 of the complete source. Only standalone stages recognized
# below qualify. Document compatibility with old readers/writers beside each
# entry. Migration code cannot opt itself in.
REVIEWED_STAGES: dict[str, str] = {}


def sources(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted((root / PREFIX).rglob("*.py"))
    }


def manifest(files: dict[str, str]) -> str:
    return json.dumps(
        {p: hashlib.sha256(s.encode()).hexdigest() for p, s in files.items()},
        sort_keys=True,
    )


def name(node: ast.AST) -> str:
    return ast.unparse(node)


def literal(node: ast.AST | None) -> object:
    if node is None:
        raise ValueError("migration assignment needs a literal value")
    return ast.literal_eval(node)


def string(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def single_string(call: ast.Call) -> str:
    return string(call.args[0]) if len(call.args) == 1 and not call.keywords else ""


def expression(node: ast.AST) -> bool:
    if isinstance(node, (ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.UnaryOp)):
        try:
            literal(node)
            return True
        except (ValueError, TypeError):
            return False
    if isinstance(node, ast.Attribute):
        return name(node) in TYPES
    if isinstance(node, ast.Call):
        constructor = name(node.func)
        if constructor == "op.f":
            # Alembic generates names longer than 63 bytes and truncates them
            # itself. These are names, never interpolated into our SQL patterns.
            return bool(re.fullmatch(r"[a-z_][a-z_0-9]*", single_string(node)))
        if constructor == "sa.Identity":
            return not node.args and not node.keywords
        if constructor == "sa.CheckConstraint" and (
            not node.args or not re.fullmatch(CHECK, string(node.args[0]))
        ):
            return False
        if constructor == "sa.text":
            return single_string(node) in {"true", "false", "now()"}
        return (
            constructor in CONSTRUCTORS
            and all(expression(a) for a in node.args)
            and all(k.arg is not None and expression(k.value) for k in node.keywords)
        )
    return False


def metadata(tree: ast.Module) -> dict[str, object]:
    result = {}
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id in {
                    "revision",
                    "down_revision",
                    "depends_on",
                }:
                    result[target.id] = literal(node.value)
    return result


def sql_statement(call: ast.Call) -> str:
    """Read one literal op.execute argument, optionally wrapped in sa.text."""
    if name(call.func) != "op.execute" or len(call.args) != 1 or call.keywords:
        return ""
    arg = call.args[0]
    if isinstance(arg, ast.Call) and name(arg.func) == "sa.text":
        return single_string(arg).strip()
    return string(arg).strip()


def formatted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call) and name(node.func) == "op.f":
        return single_string(node)
    return ""


def staged_check(call: ast.Call) -> bool:
    return (
        name(call.func) == "op.create_check_constraint"
        and len(call.args) == 3
        and bool(re.fullmatch(IDENT, formatted_name(call.args[0])))
        and bool(re.fullmatch(IDENT, string(call.args[1])))
        and bool(string(call.args[2]))
        and not re.search(r";|--|/\*", string(call.args[2]))
        and len(call.keywords) == 1
        and call.keywords[0].arg == "postgresql_not_valid"
        and isinstance(call.keywords[0].value, ast.Constant)
        and call.keywords[0].value.value is True
    )


def reviewable_stage(calls: list[ast.Call]) -> str | None:
    """Restrict what review can authorize, even for an exact source match.

    Each stage gets a separate transaction. A review must establish semantics
    (including function bodies and replacement checks) that syntax cannot.
    """
    if len(calls) == 2:
        drop, rename = calls
        if (
            name(drop.func) == "op.drop_constraint"
            and len(drop.args) == 2
            and len(drop.keywords) == 1
            and drop.keywords[0].arg == "type_"
            and string(drop.keywords[0].value) == "check"
        ):
            old = formatted_name(drop.args[0])
            table = string(drop.args[1])
            match = re.fullmatch(
                rf"ALTER TABLE ({IDENT}) RENAME CONSTRAINT ({IDENT}) TO ({IDENT});?",
                sql_statement(rename),
            )
            if match and (match[1], match[3]) == (table, old) and match[2] != old:
                return "check replacement"
    if len(calls) != 1:
        return None
    call = calls[0]
    if staged_check(call):
        return "check on an existing column"
    sql = sql_statement(call)
    if re.fullmatch(
        rf"CREATE TRIGGER {IDENT} AFTER [^;]+ ON {IDENT} FOR EACH ROW "
        rf"(?:WHEN \([^;]+\) )?EXECUTE FUNCTION {IDENT}\(\);?",
        " ".join(sql.split()),
    ):
        return "trigger installation"
    if re.fullmatch(
        rf"CREATE FUNCTION {IDENT}\([^;()]*\)\s+RETURNS (?:trigger|void)\s+"
        r"AS \$\$(?:(?!\$\$).)*\$\$ LANGUAGE plpgsql;?",
        sql,
        re.DOTALL,
    ):
        return "trigger function"
    return None


def upgrade_calls(tree: ast.Module) -> list[ast.Call]:
    """Collect direct operations only. Never import candidate Python."""
    upgrades = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)) and name(node) in IMPORTS:
            continue
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if not all(
                isinstance(t, ast.Name)
                and t.id in {"revision", "down_revision", "branch_labels", "depends_on"}
                for t in targets
            ):
                raise ValueError(f"line {node.lineno} has a non-metadata assignment")
            literal(node.value)
            if any(isinstance(n, ast.Call) for n in ast.walk(node)):
                raise ValueError(f"line {node.lineno} uses dynamic metadata")
            if (
                any(
                    isinstance(t, ast.Name) and t.id in {"branch_labels", "depends_on"}
                    for t in targets
                )
                and literal(node.value) is not None
            ):
                raise ValueError(f"line {node.lineno} declares branches or dependencies")
            continue
        if isinstance(node, ast.FunctionDef) and node.name in {"upgrade", "downgrade"}:
            if (
                node.decorator_list
                or ast.unparse(node.args)
                or (node.returns is not None and name(node.returns) != "None")
            ):
                raise ValueError(f"line {node.lineno} has an unsupported function signature")
            if node.name == "upgrade":
                upgrades.append(node)
            continue
        if isinstance(node, ast.FunctionDef):
            raise ValueError(f"line {node.lineno} defines a helper function")
        raise ValueError(f"line {node.lineno} has an unsupported top-level statement")
    if len(upgrades) != 1:
        raise ValueError("expected a single upgrade function")
    calls = []
    for node in upgrades[0].body:
        if isinstance(node, ast.Pass):
            continue
        if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
            raise ValueError(f"line {node.lineno} needs a direct Alembic operation")
        calls.append(node.value)
    return calls


def check_index(call: ast.Call, created: set[str]) -> None:
    """Only index columns on a table created in this revision."""
    options = {k.arg: k.value for k in call.keywords}
    if (
        len(call.args) != 3
        or not (string(call.args[0]) or formatted_name(call.args[0]))
        or string(call.args[1]) not in created
        or not isinstance(call.args[2], (ast.List, ast.Tuple))
        or not call.args[2].elts
        or not all(string(col) for col in call.args[2].elts)
        or set(options) - {"unique", "postgresql_where"}
        or ("unique" in options and not isinstance(literal(options["unique"]), bool))
    ):
        raise ValueError(f"line {call.lineno} needs a simple index on a new table")
    where = options.get("postgresql_where")
    if where is not None and not (
        isinstance(where, ast.Call)
        and name(where.func) == "sa.text"
        and re.fullmatch(PREDICATE, single_string(where))
    ):
        raise ValueError(f"line {call.lineno} has an unsupported index predicate")


def check_added_column(call: ast.Call) -> tuple[str, str] | None:
    """Return the table and column only when old inserts leave the column NULL."""
    location = f"line {call.lineno}"
    if len(call.args) != 2 or call.keywords or not string(call.args[0]):
        raise ValueError(f"{location} has unsupported add_column options")
    column = call.args[1]
    if (
        not isinstance(column, ast.Call)
        or name(column.func) != "sa.Column"
        or len(column.args) != 2
    ):
        raise ValueError(f"{location} needs a simple column declaration")
    if not string(column.args[0]):
        raise ValueError(f"{location} needs a literal column name")
    typ = column.args[1]
    if name(typ.func if isinstance(typ, ast.Call) else typ) not in TYPES:
        raise ValueError(f"{location} has an unsupported column type")
    options = {k.arg: k.value for k in column.keywords}
    if set(options) - {"nullable", "server_default", "comment"}:
        raise ValueError(f"{location} has unsupported column options")
    default = options.get("server_default")
    if default is not None and not (
        isinstance(default, ast.Constant)
        and isinstance(default.value, str)
        or isinstance(default, ast.Call)
        and name(default) in {"sa.true()", "sa.false()", "sa.text('true')", "sa.text('false')"}
    ):
        raise ValueError(f"{location} needs a constant column default")
    nullable = literal(options["nullable"]) if "nullable" in options else True
    if not isinstance(nullable, bool) or (nullable is False and default is None):
        raise ValueError(f"{location} needs a nullable column or constant default")
    if nullable and default is None:
        return string(call.args[0]), string(column.args[0])
    return None


def check_upgrade(tree: ast.Module, digest: str | None = None) -> None:
    calls = upgrade_calls(tree)
    if stage := reviewable_stage(calls):
        revision = metadata(tree).get("revision")
        if not digest or not isinstance(revision, str) or REVIEWED_STAGES.get(revision) != digest:
            raise ValueError(f"line {calls[0].lineno} requires review of the {stage} for this file")
        return
    created: set[str] = set()
    nullable_columns = set()
    for call in calls:
        location = f"line {call.lineno}"
        operation = name(call.func)
        if operation == "op.execute":
            sql = sql_statement(call)
            seed = re.fullmatch(SEED, sql)
            if seed and seed[1] in created:
                continue
            if re.fullmatch(VALIDATE, sql):
                if len(calls) != 1:
                    raise ValueError(f"{location} must validate in a separate revision")
                continue
            raise ValueError(f"{location} contains unrecognized SQL")
        if operation == "op.create_index":
            check_index(call, created)
            continue
        if not all(expression(a) for a in call.args) or not all(
            k.arg is not None and expression(k.value) for k in call.keywords
        ):
            raise ValueError(f"{location} has unsupported arguments or expressions")
        if operation == "op.create_table":
            if len(call.args) < 2 or call.keywords:
                raise ValueError(f"{location} has unsupported table options")
            table = string(call.args[0])
            if not table or table in created:
                raise ValueError(f"{location} needs a unique literal table name")
            if not all(
                isinstance(a, ast.Call) and name(a.func) in CONSTRUCTORS - TYPES
                for a in call.args[1:]
            ):
                raise ValueError(f"{location} has unsupported table definitions")
            created.add(table)
        elif operation == "op.add_column":
            if column := check_added_column(call):
                nullable_columns.add(column)
        elif staged_check(call):
            # NOT VALID checks new writes immediately. Old writers leave a fresh
            # nullable column NULL. Quote it so even "true" is a column, not SQL TRUE.
            comparison = re.fullmatch(rf'"({IDENT})"{COMPARISON}', string(call.args[2]))
            if not comparison or (string(call.args[1]), comparison[1]) not in nullable_columns:
                raise ValueError(f"{location} can reject existing writes")
        else:
            raise ValueError(f"{location} uses an unsupported migration operation")


def safe_upgrade(tree: ast.Module) -> bool:
    try:
        check_upgrade(tree)
    except (ValueError, TypeError):
        return False
    return True


def online_revisions(previous: str | None, files: dict[str, str]) -> list[str]:
    return appended_revisions(previous, files, online=True)


def appended_revisions(previous: str | None, files: dict[str, str], *, online: bool) -> list[str]:
    """Validate the same history and ancestry during maintenance."""
    try:
        baseline = json.loads(previous or "null")
        hashes = json.loads(manifest(files))
        if not isinstance(baseline, dict) or not baseline:
            raise ValueError("migration baseline is unavailable")
        if any(hashes.get(path) != value for path, value in baseline.items()):
            raise ValueError("previous migration files were modified or removed")
        added = set(files) - set(baseline)
        if any(not p.startswith(PREFIX + "versions/") for p in added):
            raise ValueError("migration runner or helper changed")
        ordered = revision_history(files)
        for _, path in ordered:
            if online and path in added:
                try:
                    check_upgrade(ast.parse(files[path]), hashes[path])
                except ValueError as exc:
                    raise ValueError(
                        f"{Path(path).name} contains operations not proven online-safe ({exc})"
                    ) from exc
        pending = [r for r, p in ordered if p in added]
        if added and {p for _, p in ordered[-len(added) :]} != added:
            raise ValueError("new migrations do not extend the deployed history")
        return pending
    except (SyntaxError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError("migration history could not be classified safely") from exc


def revision_history(files: dict[str, str]) -> list[tuple[str, str]]:
    revisions = {}
    for path, source in files.items():
        if not path.startswith(PREFIX + "versions/"):
            continue
        tree = ast.parse(source)
        info = metadata(tree)
        revision, parent = info.get("revision"), info["down_revision"]
        if (
            not isinstance(revision, str)
            or not revision
            or info.get("depends_on") is not None
            or revision in revisions
            or not (parent is None or isinstance(parent, str))
        ):
            raise ValueError("migration history is not a unique linear chain")
        revisions[revision] = (parent, path)
    heads = set(revisions) - {parent for parent, _ in revisions.values()}
    if len(heads) != 1:
        raise ValueError("migration history has multiple heads")
    ordered = []
    seen = set()
    current: str | None = heads.pop()
    while current is not None:
        if current in seen or current not in revisions:
            raise ValueError("migration history is incomplete or cyclic")
        seen.add(current)
        parent, path = revisions[current]
        ordered.append((current, path))
        current = parent
    if seen != set(revisions):
        raise ValueError("migration history is disconnected")
    ordered.reverse()
    return ordered


def migration_plan(previous: str, directory: Path) -> dict[str, object]:
    """Analyze only migrations bundled in this image. Never execute candidate source."""
    files = {
        PREFIX + path.relative_to(directory).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(directory.rglob("*.py"))
    }
    report: dict[str, object] = {
        "version": 1,
        "baseline_sha256": hashlib.sha256(previous.encode()).hexdigest(),
        "target_sha256": hashlib.sha256(manifest(files).encode()).hexdigest(),
    }
    try:
        revisions = online_revisions(previous, files)
    except ValueError as error:
        try:
            revisions = appended_revisions(previous, files, online=False)
        except ValueError:
            revisions = []
        return report | {"mode": "maintenance", "reason": str(error), "revisions": revisions}
    return report | {"mode": "online", "reason": "", "revisions": revisions}
