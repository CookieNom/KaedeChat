"""Add public forums, guest reports and the triggers that withdraw public copies.

Revision ID: a4d81c6f20be
Revises: f627bce216a9
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "a4d81c6f20be"
down_revision = "f627bce216a9"
branch_labels = None
depends_on = None

SOURCES = "source IN ('user','guest','photodna')"
OLD_SOURCES = "source IN ('user','photodna')"
CATEGORIES = (
    "category IN ('spam','harassment','hate','sexual_content','revenge_porn',"
    "'unsolicited_sexual_content','violence','self_harm','impersonation','privacy',{}"
    "'malware','illegal_content','csam','other')"
)
USER_REPORTER = (
    "(source = 'user' AND reporter_id IS NOT NULL AND reporter_domain IS NOT NULL "
    "AND reporter_is_local IS NOT NULL) OR "
)
GUEST_REPORTER = (
    "(source = 'guest' AND reporter_id IS NULL AND reporter_domain IS NULL "
    "AND reporter_is_local IS NULL AND target_type IN ('message','guild')) OR "
)
PHOTODNA_REPORTER = (
    "(source = 'photodna' AND reporter_id IS NULL "
    "AND reporter_domain IS NULL AND reporter_is_local IS NULL "
    "AND target_type = 'attachment' AND category = 'illegal_content' "
    "AND encryption_mode = 'plaintext')"
)

FUNCTIONS = """
CREATE FUNCTION kaede_public_post_touched(topic bigint, topic_host text, post text, whole boolean)
RETURNS void AS $$
BEGIN
    -- Hiding a topic's first post hides the whole topic, so clear every reply too.
    INSERT INTO public_cache_purges (path)
    SELECT '/media/public/' || p.id || '/' FROM public_posts p
    WHERE (p.id = post OR (whole AND p.topic_id = topic AND p.topic_domain = topic_host))
      AND EXISTS (SELECT FROM public_media a WHERE a.post_id = p.id);
    INSERT INTO public_search_outbox (post_id)
    SELECT p.id FROM public_posts p
    WHERE p.id = post OR (whole AND p.topic_id = topic AND p.topic_domain = topic_host)
    ORDER BY p.id
    ON CONFLICT (post_id) DO UPDATE SET queued_at = clock_timestamp();
END $$ LANGUAGE plpgsql;

CREATE FUNCTION kaede_public_post_changed() RETURNS trigger AS $$
BEGIN
    PERFORM kaede_public_post_touched(NEW.topic_id, NEW.topic_domain, NEW.id, NEW.starter);
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE FUNCTION kaede_public_message_changed() RETURNS trigger AS $$
DECLARE
    post public_posts%ROWTYPE;
BEGIN
    SELECT * INTO post FROM public_posts
    WHERE message_id = OLD.id AND message_domain = OLD.origin_domain;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF TG_OP = 'DELETE' OR NEW.deleted_at IS NOT NULL OR NEW.e2ee IS NOT NULL THEN
        UPDATE public_posts SET withdrawn_at = now()
        WHERE id = post.id AND withdrawn_at IS NULL;
    ELSIF NEW.safety_state IS DISTINCT FROM OLD.safety_state THEN
        PERFORM kaede_public_post_touched(post.topic_id, post.topic_domain, post.id, post.starter);
    ELSE
        INSERT INTO public_search_outbox (post_id) VALUES (post.id)
        ON CONFLICT (post_id) DO UPDATE SET queued_at = clock_timestamp();
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE FUNCTION kaede_public_attachment_changed() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' OR NEW.deleted_at IS NOT NULL
       OR (NEW.message_id, NEW.message_domain) IS DISTINCT FROM (OLD.message_id, OLD.message_domain)
    THEN
        UPDATE public_media SET removed_at = now()
        WHERE attachment_id = OLD.id AND attachment_domain = OLD.origin_domain
          AND removed_at IS NULL;
    END IF;
    INSERT INTO public_cache_purges (path)
    SELECT '/media/public/' || post_id || '/' || id || '/' FROM public_media
    WHERE attachment_id = OLD.id AND attachment_domain = OLD.origin_domain;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE FUNCTION kaede_public_topic_changed() RETURNS trigger AS $$
DECLARE
    post record;
BEGIN
    SELECT id, topic_id, topic_domain INTO post FROM public_posts
    WHERE topic_id = OLD.id AND topic_domain = OLD.origin_domain AND starter LIMIT 1;
    IF FOUND THEN
        PERFORM kaede_public_post_touched(post.topic_id, post.topic_domain, post.id, true);
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE FUNCTION kaede_public_owner_changed() RETURNS trigger AS $$
BEGIN
    -- Hide everything until the new owner confirms. Reversing a transfer does not republish.
    UPDATE public_guilds SET published = false, version = version + 1
    WHERE guild_id = NEW.id AND guild_domain = NEW.origin_domain AND published;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_public_post_changed
    AFTER UPDATE OF withdrawn_at, suspended_at ON public_posts FOR EACH ROW
    WHEN (OLD.withdrawn_at IS DISTINCT FROM NEW.withdrawn_at
          OR OLD.suspended_at IS DISTINCT FROM NEW.suspended_at)
    EXECUTE FUNCTION kaede_public_post_changed();
CREATE TRIGGER trg_public_message_changed
    AFTER UPDATE OF content, e2ee, deleted_at, safety_state ON messages FOR EACH ROW
    WHEN (OLD.content IS DISTINCT FROM NEW.content OR OLD.e2ee IS DISTINCT FROM NEW.e2ee
          OR OLD.deleted_at IS DISTINCT FROM NEW.deleted_at
          OR OLD.safety_state IS DISTINCT FROM NEW.safety_state)
    EXECUTE FUNCTION kaede_public_message_changed();
CREATE TRIGGER trg_public_message_deleted AFTER DELETE ON messages FOR EACH ROW
    EXECUTE FUNCTION kaede_public_message_changed();
CREATE TRIGGER trg_public_attachment_changed
    AFTER UPDATE OF deleted_at, message_id, message_domain, scan_status ON attachments FOR EACH ROW
    WHEN (OLD.message_id IS NOT NULL
          AND (OLD.deleted_at IS DISTINCT FROM NEW.deleted_at
               OR OLD.message_id IS DISTINCT FROM NEW.message_id
               OR OLD.message_domain IS DISTINCT FROM NEW.message_domain
               OR (OLD.scan_status = 'clean' AND NEW.scan_status <> 'clean')))
    EXECUTE FUNCTION kaede_public_attachment_changed();
CREATE TRIGGER trg_public_attachment_deleted AFTER DELETE ON attachments FOR EACH ROW
    WHEN (OLD.message_id IS NOT NULL) EXECUTE FUNCTION kaede_public_attachment_changed();
CREATE TRIGGER trg_public_topic_changed AFTER UPDATE OF name, unavailable ON channels FOR EACH ROW
    WHEN (NEW.type = 11 AND (OLD.name IS DISTINCT FROM NEW.name
                             OR OLD.unavailable IS DISTINCT FROM NEW.unavailable))
    EXECUTE FUNCTION kaede_public_topic_changed();
CREATE TRIGGER trg_public_owner_changed AFTER UPDATE OF owner_id, owner_domain ON guilds
    FOR EACH ROW WHEN ((OLD.owner_id, OLD.owner_domain)
                       IS DISTINCT FROM (NEW.owner_id, NEW.owner_domain))
    EXECUTE FUNCTION kaede_public_owner_changed();
"""


def _flag(name: str, default: str = "false") -> sa.Column:
    return sa.Column(name, sa.Boolean(), server_default=sa.text(default), nullable=False)


def _time(name: str, *, now: bool = False) -> sa.Column:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        server_default=sa.func.now() if now else None,
        nullable=not now,
    )


def _id(name: str) -> sa.Column:
    return sa.Column(name, sa.BigInteger(), nullable=False)


def _domain(name: str) -> sa.Column:
    return sa.Column(name, sa.String(253), nullable=False)


def _version() -> sa.Column:
    return sa.Column("version", sa.Integer(), server_default="1", nullable=False)


def _replace_check(table: str, name: str, expression: str) -> None:
    op.drop_constraint(op.f(f"ck_{table}_{name}"), table, type_="check")
    op.create_check_constraint(op.f(f"ck_{table}_{name}"), table, expression)


def upgrade() -> None:
    op.create_table(
        "public_site",
        sa.Column("id", sa.Integer(), autoincrement=False, primary_key=True),
        _flag("enabled"),
        _flag("discover_enabled"),
        _flag("shopping_enabled"),
        _version(),
        _time("cdn_verified_at"),
        sa.CheckConstraint("id = 1", name=op.f("ck_public_site_singleton")),
    )
    op.execute("INSERT INTO public_site (id) VALUES (1)")
    op.create_table(
        "public_guilds",
        _id("guild_id"),
        _domain("guild_domain"),
        sa.Column("slug", sa.String(80), nullable=False),
        _flag("published"),
        _id("owner_id"),
        _domain("owner_domain"),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("description", sa.String(500), server_default="", nullable=False),
        sa.Column("rules", sa.String(4000), server_default="", nullable=False),
        sa.Column("category", sa.String(32), server_default="other", nullable=False),
        sa.Column("language", sa.String(35), server_default="en", nullable=False),
        sa.Column("tags", JSONB(), server_default="[]", nullable=False),
        _flag("show_artwork"),
        _flag("listed"),
        _flag("indexable"),
        _flag("allow_shopping"),
        sa.Column("join_invite_code", sa.String(8)),
        _version(),
        _time("suspended_at"),
        sa.Column("suspend_reason", sa.String(500)),
        sa.PrimaryKeyConstraint("guild_id", "guild_domain"),
        sa.UniqueConstraint("slug"),
    )
    op.create_table(
        "public_forums",
        sa.Column("id", sa.String(16), primary_key=True),
        _id("channel_id"),
        _domain("channel_domain"),
        _id("guild_id"),
        _domain("guild_domain"),
        sa.Column("slug", sa.String(80), nullable=False),
        _flag("listed", "true"),
        _flag("indexable"),
        _version(),
        _time("enabled_at", now=True),
        _time("disabled_at"),
        _time("suspended_at"),
        sa.Column("suspend_reason", sa.String(500)),
        _flag("was_live"),
        sa.ForeignKeyConstraint(
            ["guild_id", "guild_domain"],
            ["public_guilds.guild_id", "public_guilds.guild_domain"],
        ),
        sa.UniqueConstraint("slug"),
    )
    op.create_index(
        "uq_public_forums_active",
        "public_forums",
        ["channel_id", "channel_domain"],
        unique=True,
        postgresql_where=sa.text("disabled_at IS NULL"),
    )
    op.create_index("ix_public_forums_guild", "public_forums", ["guild_id", "guild_domain"])
    op.create_table(
        "public_consents",
        sa.Column("forum_id", sa.String(16), nullable=False),
        _id("user_id"),
        _domain("user_domain"),
        sa.Column("alias", sa.String(50)),
        sa.Column("indexable", sa.Boolean(), nullable=False),
        sa.Column("shopping", sa.Boolean(), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        _time("confirmed_at", now=True),
        sa.PrimaryKeyConstraint("forum_id", "user_id", "user_domain"),
        sa.ForeignKeyConstraint(["forum_id"], ["public_forums.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_public_consents_user", "public_consents", ["user_id", "user_domain"])
    op.create_table(
        "public_author_suspensions",
        _id("user_id"),
        _domain("user_domain"),
        sa.Column("reason", sa.String(500), nullable=False),
        _time("created_at", now=True),
        sa.PrimaryKeyConstraint("user_id", "user_domain"),
    )
    op.create_table(
        "public_posts",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("forum_id", sa.String(16), nullable=False),
        _id("topic_id"),
        _domain("topic_domain"),
        sa.Column("starter", sa.Boolean(), nullable=False),
        _id("message_id"),
        _domain("message_domain"),
        _id("author_id"),
        _domain("author_domain"),
        sa.Column("alias", sa.String(50)),
        sa.Column("indexable", sa.Boolean(), nullable=False),
        sa.Column("shopping", sa.Boolean(), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        _time("published_at", now=True),
        _time("withdrawn_at"),
        _time("suspended_at"),
        sa.Column("suspend_reason", sa.String(500)),
        sa.Column("score", sa.Float(), server_default="0", nullable=False),
        sa.ForeignKeyConstraint(["forum_id"], ["public_forums.id"]),
        sa.UniqueConstraint("message_id", "message_domain", name="uq_public_posts_message"),
    )
    op.create_index(
        "ix_public_posts_topic", "public_posts", ["topic_id", "topic_domain", "message_id"]
    )
    op.create_index(
        "ix_public_posts_author", "public_posts", ["author_id", "author_domain", "published_at"]
    )
    for name, column in (("new", "published_at"), ("popular", "score")):
        op.create_index(
            f"ix_public_posts_{name}",
            "public_posts",
            ["forum_id", column, "id"],
            postgresql_where=sa.text("starter AND withdrawn_at IS NULL"),
        )
    op.create_table(
        "public_media",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("post_id", sa.String(16), nullable=False),
        _id("attachment_id"),
        _domain("attachment_domain"),
        _time("removed_at"),
        sa.ForeignKeyConstraint(["post_id"], ["public_posts.id"]),
        sa.UniqueConstraint(
            "post_id", "attachment_id", "attachment_domain", name="uq_public_media"
        ),
    )
    op.create_index(
        "ix_public_media_attachment", "public_media", ["attachment_id", "attachment_domain"]
    )
    op.create_table(
        "public_cache_purges",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("path", sa.String(200), nullable=False),
        _time("created_at", now=True),
        _time("next_attempt_at", now=True),
        sa.Column("stage", sa.Integer(), server_default="0", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_error", sa.String(64)),
    )
    op.create_index("ix_public_cache_purges_due", "public_cache_purges", ["next_attempt_at"])
    op.create_table(
        "public_search_outbox",
        sa.Column("post_id", sa.String(16), primary_key=True),
        _time("queued_at", now=True),
    )
    _replace_check("child_safety_cases", "source_value", SOURCES)
    _replace_check("abuse_reports", "abuse_report_source_value", SOURCES)
    _replace_check(
        "abuse_reports", "abuse_report_category_value", CATEGORIES.format("'copyright',")
    )
    _replace_check(
        "abuse_reports",
        "abuse_report_source_reporter_policy",
        USER_REPORTER + GUEST_REPORTER + PHOTODNA_REPORTER,
    )
    # asyncpg prepares one statement at a time.
    for statement in FUNCTIONS.replace("\nCREATE ", "\n--split\nCREATE ").split("--split"):
        if statement.strip():
            op.execute(sa.text(statement.replace(":", "\\:")))


def downgrade() -> None:
    connection = op.get_bind()
    if connection.scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM public_guilds) "
            "OR EXISTS (SELECT FROM abuse_reports WHERE source = 'guest' "
            "OR category = 'copyright') "
            "OR EXISTS (SELECT FROM child_safety_cases WHERE source = 'guest')"
        )
    ):
        raise RuntimeError("Cannot remove public forums while pages or guest reports exist")
    for trigger, table in (
        ("trg_public_message_changed", "messages"),
        ("trg_public_message_deleted", "messages"),
        ("trg_public_attachment_changed", "attachments"),
        ("trg_public_attachment_deleted", "attachments"),
        ("trg_public_topic_changed", "channels"),
        ("trg_public_owner_changed", "guilds"),
        ("trg_public_post_changed", "public_posts"),
    ):
        op.execute(f"DROP TRIGGER {trigger} ON {table}")
    for name in ("message", "attachment", "topic", "owner", "post"):
        op.execute(f"DROP FUNCTION kaede_public_{name}_changed()")
    op.execute("DROP FUNCTION kaede_public_post_touched(bigint, text, text, boolean)")
    for table in (
        "public_search_outbox",
        "public_cache_purges",
        "public_media",
        "public_posts",
        "public_author_suspensions",
        "public_consents",
        "public_forums",
        "public_guilds",
        "public_site",
    ):
        op.drop_table(table)
    _replace_check("child_safety_cases", "source_value", OLD_SOURCES)
    _replace_check("abuse_reports", "abuse_report_source_value", OLD_SOURCES)
    _replace_check("abuse_reports", "abuse_report_category_value", CATEGORIES.format(""))
    _replace_check(
        "abuse_reports", "abuse_report_source_reporter_policy", USER_REPORTER + PHOTODNA_REPORTER
    )
