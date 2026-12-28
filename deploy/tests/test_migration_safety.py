from __future__ import annotations

import ast
import hashlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "kubernetes"))
from migration_safety import (
    PREFIX,
    REVIEWED_STAGES,
    manifest,
    metadata,
    online_revisions,
    safe_upgrade,
    sources,
)
from stack import ROOT


def sources_through(revision):
    """Keep historical migration scenarios independent of newly added revisions."""
    files = sources(ROOT)
    history = {}
    selected = {
        p: s for p, s in files.items() if not p.startswith(PREFIX + "versions/")
    }
    for path, source in files.items():
        if path.startswith(PREFIX + "versions/"):
            info = metadata(ast.parse(source))
            history[info["revision"]] = (info["down_revision"], path, source)
    while revision is not None:
        revision, path, source = history[revision]
        selected[path] = source
    return selected


def migration(revision, parent, body):
    return (
        "from alembic import op\nimport sqlalchemy as sa\n"
        "from sqlalchemy.dialects import postgresql\n"
        f"revision = {revision!r}\ndown_revision = {parent!r}\n"
        "branch_labels = None\ndepends_on = None\n"
        "def upgrade():\n"
        + "\n".join("    " + line for line in body.splitlines())
        + "\n"
    )


class MigrationSafetyTests(unittest.TestCase):
    def test_recognized_operations_without_annotations(self):
        for body in (
            'op.add_column("users", sa.Column("note", sa.Text(), nullable=True))',
            'op.add_column("users", sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()))',
            'op.add_column("users", sa.Column("options", postgresql.JSONB(), nullable=False, server_default="{}"))',
            'op.create_table("new_table", sa.Column("id", sa.BigInteger(), primary_key=True))\nop.create_index("ix_new", "new_table", ["id"])',
            'op.create_table("new_table", sa.Column("id", sa.BigInteger()))\nop.create_index("ix_new", "new_table", ["id"], postgresql_where=sa.text("id IS NOT NULL"))',
            'op.create_table("posts", sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True), '
            'sa.Column("starter", sa.Boolean()), sa.Column("withdrawn_at", sa.DateTime()))\n'
            'op.create_index(op.f("ix_posts"), "posts", ["id"], postgresql_where=sa.text("starter AND withdrawn_at IS NULL"))',
        ):
            with self.subTest(body=body):
                self.assertTrue(safe_upgrade(ast.parse(migration("b", "a", body))))

    def test_seed_requires_a_preceding_create_in_the_same_revision(self):
        create = (
            'op.create_table("site", sa.Column("id", sa.Integer(), primary_key=True), '
            'sa.Column("enabled", sa.Boolean(), server_default=sa.text("false")), '
            'sa.CheckConstraint("id = 1", name=op.f("ck_site_singleton")))'
        )
        seed = 'op.execute("INSERT INTO site (id) VALUES (1)")'
        self.assertTrue(
            safe_upgrade(ast.parse(migration("b", "a", create + "\n" + seed)))
        )
        for body in (
            seed,
            seed + "\n" + create,
            create + "\n" + seed.replace("site", "users"),
            create + "\n" + seed.replace("(1)", "(some_function())"),
            create + "\n" + seed.replace("(1)", "(1); DELETE FROM users"),
            create + "\n" + seed.replace('")', '", **options)'),
        ):
            with self.subTest(body=body):
                self.assertFalse(safe_upgrade(ast.parse(migration("b", "a", body))))

    def test_only_checks_that_pass_for_old_writes_can_skip_review(self):
        add = 'op.add_column("items", sa.Column("weight", sa.Integer(), nullable=True))'
        check = """op.create_check_constraint(op.f('ck_items_weight'), 'items', '"weight" >= 0', postgresql_not_valid=True)"""
        validate = 'op.execute("ALTER TABLE items VALIDATE CONSTRAINT ck_items_weight")'
        body = add + "\n" + check
        self.assertTrue(safe_upgrade(ast.parse(migration("b", "a", body))))
        self.assertTrue(safe_upgrade(ast.parse(migration("c", "b", validate))))
        for unsafe in (
            check,
            add + "\n" + check.replace("'items'", "'other'"),
            body.replace("nullable=True", 'server_default="-1"'),
            body.replace("postgresql_not_valid=True", "postgresql_not_valid=False"),
            body.replace('"weight" >= 0', '"weight" IS NOT NULL'),
            add.replace("weight", "true")
            + "\n"
            + check.replace('"weight" >= 0', "true = false"),
            body + "\n" + validate,
            validate.replace("ck_items_weight", "ck_items_weight; DROP TABLE items"),
        ):
            with self.subTest(body=unsafe):
                self.assertFalse(safe_upgrade(ast.parse(migration("b", "a", unsafe))))

    def test_review_is_scoped_to_exact_standalone_stages_across_skipped_releases(self):
        initial = {PREFIX + "versions/a.py": migration("a", None, "pass")}
        baseline = manifest(initial)
        files = initial.copy()
        stages = {
            "b": """op.create_check_constraint(op.f("ck_items_state_v2"), "items", "state IN ('open','closed')", postgresql_not_valid=True)""",
            "c": 'op.execute("ALTER TABLE items VALIDATE CONSTRAINT ck_items_state_v2")',
            "d": (
                'op.drop_constraint(op.f("ck_items_state"), "items", type_="check")\n'
                'op.execute("ALTER TABLE items RENAME CONSTRAINT ck_items_state_v2 TO ck_items_state")'
            ),
            "e": (
                'op.execute("CREATE FUNCTION item_changed() RETURNS trigger AS $$ '
                'BEGIN RETURN NULL; END $$ LANGUAGE plpgsql;")'
            ),
            "f": (
                'op.execute(sa.text("CREATE TRIGGER trg_items AFTER UPDATE ON items '
                'FOR EACH ROW EXECUTE FUNCTION item_changed()"))'
            ),
        }
        parent = "a"
        with patch.dict(REVIEWED_STAGES, clear=True):
            for revision, body in stages.items():
                path = PREFIX + f"versions/{revision}.py"
                source = migration(revision, parent, body)
                files[path] = source
                if revision == "c":
                    partially_applied = manifest(files)
                else:
                    with self.assertRaisesRegex(ValueError, "review"):
                        online_revisions(baseline, files)
                    REVIEWED_STAGES[revision] = hashlib.sha256(
                        source.encode()
                    ).hexdigest()
                parent = revision
            self.assertEqual(online_revisions(baseline, files), list(stages))
            self.assertEqual(
                online_revisions(partially_applied, files), ["d", "e", "f"]
            )
            files[path] = source.replace("UPDATE", "DELETE")
            with self.assertRaisesRegex(ValueError, "review"):
                online_revisions(baseline, files)

    def test_review_cannot_approve_arbitrary_migration_code_or_mixed_stages(self):
        initial = {PREFIX + "versions/a.py": migration("a", None, "pass")}
        for body in (
            'op.execute("DELETE FROM users")',
            'op.drop_constraint(op.f("ck_items_state"), "items", type_="check")',
            'op.create_check_constraint(op.f("ck_items_state"), "items", "state IS NOT NULL")',
            'op.create_check_constraint(op.f("ck_items_state"), "items", "true); DELETE FROM items; --", postgresql_not_valid=True)',
            'op.execute("CREATE TRIGGER trg AFTER DELETE ON items FOR EACH ROW EXECUTE FUNCTION f()")\n'
            'op.add_column("items", sa.Column("note", sa.Text()))',
            'op.execute("CREATE TRIGGER trg AFTER DELETE ON items FOR EACH ROW EXECUTE FUNCTION f(); DELETE FROM items")',
        ):
            source = migration("b", "a", body)
            digest = hashlib.sha256(source.encode()).hexdigest()
            with self.subTest(body=body), patch.dict(REVIEWED_STAGES, {"b": digest}):
                with self.assertRaises(ValueError):
                    online_revisions(
                        manifest(initial), initial | {PREFIX + "versions/b.py": source}
                    )

    def test_unknown_or_incompatible_operations_fail_closed(self):
        for body in (
            'op.execute("UPDATE users SET name = name")',
            'op.drop_column("users", "name")',
            'op.add_column("users", sa.Column("required", sa.Text(), nullable=False))',
            'op.add_column("users", sa.Column("stamp", sa.DateTime(), server_default=sa.func.now()))',
            'op.add_column("users", sa.Column("key", sa.Text(), unique=True))',
            'op.add_column("users", sa.Column("key", sa.Text(), sa.ForeignKey("other.id")))',
            'op.alter_column("users", "name", nullable=True)',
            'op.create_index("ix_users", "users", ["name"])',
            'op.create_table("items", sa.Column("id", sa.Integer()))\n'
            'op.create_index("ix_items", "items", ["id"], postgresql_where="unsafe_function(id)")',
            'op.create_check_constraint("check_name", "users", "name IS NOT NULL")',
            'for table in ["users"]:\n    op.add_column(table, sa.Column("note", sa.Text()))',
            'op.create_table("new_table", sa.Column("id", sa.Integer()), sa.CheckConstraint("custom_function(id)"))',
            "helper()",
        ):
            with self.subTest(body=body):
                self.assertFalse(safe_upgrade(ast.parse(migration("b", "a", body))))
        source = migration("b", "a", "pass")
        for extra in (
            "import os\n",
            "op.execute('SELECT 1')\n",
            "revision = helper()\n",
        ):
            with self.subTest(extra=extra):
                try:
                    result = safe_upgrade(ast.parse(source + extra))
                except ValueError:
                    result = False
                self.assertFalse(result)

    def test_every_skipped_revision_and_immutable_history_are_checked(self):
        a = PREFIX + "versions/a.py"
        b = PREFIX + "versions/b.py"
        c = PREFIX + "versions/c.py"
        baseline = {PREFIX + "env.py": "runner", a: migration("a", None, "pass")}
        files = baseline | {
            b: migration(
                "b", "a", 'op.add_column("users", sa.Column("note", sa.Text()))'
            ),
            c: migration("c", "b", "pass"),
        }
        self.assertEqual(online_revisions(manifest(baseline), files), ["b", "c"])
        cases = [
            (None, files),
            (manifest(baseline), files | {a: baseline[a] + "# changed"}),
            (manifest(baseline), files | {PREFIX + "env.py": "changed runner"}),
            (
                manifest(baseline),
                files | {b: migration("b", "a", 'op.execute("DELETE FROM users")')},
            ),
            (manifest(baseline), files | {c: migration("c", "a", "pass")}),
            (manifest(baseline), {k: v for k, v in files.items() if k != a}),
            (manifest(baseline), files | {c: migration("a", "b", "pass")}),
            (manifest(baseline), files | {c: migration("c", "missing", "pass")}),
            (manifest(baseline), files | {PREFIX + "helper.py": "pass"}),
        ]
        for previous, candidate in cases:
            with self.subTest(candidate=candidate):
                with self.assertRaises(ValueError):
                    online_revisions(previous, candidate)

    def test_real_additive_chain_and_backfill_refusal(self):
        files = sources_through("9e4a1c3d6f82")
        latest = next(p for p in files if "9e4a1c3d6f82_" in p)
        daily = next(p for p in files if "8d3f0b2c5e71_" in p)
        baseline = {p: s for p, s in files.items() if p not in {latest, daily}}
        self.assertEqual(
            online_revisions(manifest(baseline), files),
            ["8d3f0b2c5e71", "9e4a1c3d6f82"],
        )
        for prefix in ("9e7a1c4b8d20_", "3d9a5e1c7b42_", "2c8f4d0b6e31_"):
            source = next(s for p, s in files.items() if prefix in p)
            self.assertFalse(safe_upgrade(ast.parse(source)))

    def test_existing_declarations_and_public_forums_maintenance_boundary(self):
        files = sources_through("a4d81c6f20be")
        for prefix in ("9a4e1c7b2d60_", "ef3c19bd8560_"):
            source = next(s for p, s in files.items() if prefix in p)
            self.assertTrue(safe_upgrade(ast.parse(source)))
        previous = manifest(
            {p: s for p, s in files.items() if "a4d81c6f20be_" not in p}
        )
        with self.assertRaisesRegex(ValueError, "a4d81c6f20be_public_forums.py.*line"):
            online_revisions(previous, files)
