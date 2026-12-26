from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    UniqueConstraint,
    false,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

DOMAIN = 253


class PublicSite(Base):
    """Instance controls. Every read path checks this single row."""

    __tablename__ = "public_site"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    discover_enabled: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    shopping_enabled: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    version: Mapped[int] = mapped_column(Integer, server_default="1", nullable=False)
    cdn_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)


class PublicGuild(Base):
    """Public profile. Rows outlive guilds so a slug can never be taken over."""

    __tablename__ = "public_guilds"
    guild_id: Mapped[int] = mapped_column(BigInteger)
    guild_domain: Mapped[str] = mapped_column(String(DOMAIN))
    slug: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    published: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    # The owner who made these choices. A transfer needs the new owner to confirm them.
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    owner_domain: Mapped[str] = mapped_column(String(DOMAIN), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(String(500), server_default="", nullable=False)
    rules: Mapped[str] = mapped_column(String(4000), server_default="", nullable=False)
    category: Mapped[str] = mapped_column(String(32), server_default="other", nullable=False)
    language: Mapped[str] = mapped_column(String(35), server_default="en", nullable=False)
    tags: Mapped[list[str]] = mapped_column(JSONB, server_default="[]", nullable=False)
    show_artwork: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    listed: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    indexable: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    allow_shopping: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    join_invite_code: Mapped[str | None] = mapped_column(String(8))
    version: Mapped[int] = mapped_column(Integer, server_default="1", nullable=False)
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    suspend_reason: Mapped[str | None] = mapped_column(String(500))
    __table_args__ = (PrimaryKeyConstraint("guild_id", "guild_domain"),)


class PublicForum(Base):
    """One period of a forum being public. Turning it on again creates a new row."""

    __tablename__ = "public_forums"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    channel_domain: Mapped[str] = mapped_column(String(DOMAIN), nullable=False)
    guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    guild_domain: Mapped[str] = mapped_column(String(DOMAIN), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    listed: Mapped[bool] = mapped_column(Boolean, server_default=true(), nullable=False)
    indexable: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    version: Mapped[int] = mapped_column(Integer, server_default="1", nullable=False)
    enabled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    suspend_reason: Mapped[str | None] = mapped_column(String(500))
    # Last state seen by the reconciler, used to notice changes made elsewhere.
    was_live: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    __table_args__ = (
        ForeignKeyConstraint(
            ["guild_id", "guild_domain"],
            ["public_guilds.guild_id", "public_guilds.guild_domain"],
        ),
        Index(
            "uq_public_forums_active",
            "channel_id",
            "channel_domain",
            unique=True,
            postgresql_where=text("disabled_at IS NULL"),
        ),
        Index("ix_public_forums_guild", "guild_id", "guild_domain"),
    )


class PublicConsent(Base):
    """What one author agreed to for one public period of a forum."""

    __tablename__ = "public_consents"
    forum_id: Mapped[str] = mapped_column(ForeignKey("public_forums.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(BigInteger)
    user_domain: Mapped[str] = mapped_column(String(DOMAIN))
    alias: Mapped[str | None] = mapped_column(String(50))
    indexable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    shopping: Mapped[bool] = mapped_column(Boolean, nullable=False)
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    confirmed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    __table_args__ = (
        PrimaryKeyConstraint("forum_id", "user_id", "user_domain"),
        Index("ix_public_consents_user", "user_id", "user_domain"),
    )


class PublicAuthorSuspension(Base):
    __tablename__ = "public_author_suspensions"
    user_id: Mapped[int] = mapped_column(BigInteger)
    user_domain: Mapped[str] = mapped_column(String(DOMAIN))
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    __table_args__ = (PrimaryKeyConstraint("user_id", "user_domain"),)


class PublicPost(Base):
    """Permission to show one message. The text itself always comes from the message.

    There is deliberately no message foreign key: the row stays behind as a tombstone,
    so a removed URL keeps returning 410 and its ID is never reused.
    """

    __tablename__ = "public_posts"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    forum_id: Mapped[str] = mapped_column(ForeignKey("public_forums.id"), nullable=False)
    topic_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    topic_domain: Mapped[str] = mapped_column(String(DOMAIN), nullable=False)
    starter: Mapped[bool] = mapped_column(Boolean, nullable=False)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_domain: Mapped[str] = mapped_column(String(DOMAIN), nullable=False)
    author_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    author_domain: Mapped[str] = mapped_column(String(DOMAIN), nullable=False)
    alias: Mapped[str | None] = mapped_column(String(50))
    indexable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    shopping: Mapped[bool] = mapped_column(Boolean, nullable=False)
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    suspend_reason: Mapped[str | None] = mapped_column(String(500))
    score: Mapped[float] = mapped_column(Float, server_default="0", nullable=False)
    __table_args__ = (
        UniqueConstraint("message_id", "message_domain", name="uq_public_posts_message"),
        Index("ix_public_posts_topic", "topic_id", "topic_domain", "message_id"),
        Index("ix_public_posts_author", "author_id", "author_domain", "published_at"),
        Index(
            "ix_public_posts_new",
            "forum_id",
            "published_at",
            "id",
            postgresql_where=text("starter AND withdrawn_at IS NULL"),
        ),
        Index(
            "ix_public_posts_popular",
            "forum_id",
            "score",
            "id",
            postgresql_where=text("starter AND withdrawn_at IS NULL"),
        ),
    )


class PublicMedia(Base):
    """The exact attachments bound to a post."""

    __tablename__ = "public_media"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    post_id: Mapped[str] = mapped_column(ForeignKey("public_posts.id"), nullable=False)
    attachment_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    attachment_domain: Mapped[str] = mapped_column(String(DOMAIN), nullable=False)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("post_id", "attachment_id", "attachment_domain", name="uq_public_media"),
        Index("ix_public_media_attachment", "attachment_id", "attachment_domain"),
    )


class PublicCachePurge(Base):
    """Paths to clear from Cloudflare, once now and again after open downloads end."""

    __tablename__ = "public_cache_purges"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    path: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    stage: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(64))
    __table_args__ = (Index("ix_public_cache_purges_due", "next_attempt_at"),)


class PublicSearchOutbox(Base):
    __tablename__ = "public_search_outbox"
    post_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    queued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
