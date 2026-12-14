import pytest
from pydantic import ValidationError

from app.auth.schemas import GuildNavigationUpdate
from app.core.guild_navigation import normalize_guild_navigation, parse_stored_guild_navigation


def test_guild_navigation_normalizes_composite_refs_and_appends_new_guilds() -> None:
    payload = GuildNavigationUpdate.model_validate(
        {
            "items": [
                {
                    "kind": "group",
                    "id": "friends",
                    "name": "Friends",
                    "color": "#2563eb",
                    "guilds": [
                        {"id": "22", "origin_domain": "remote.example"},
                        "11",
                    ],
                    "collapsed": True,
                },
                {"kind": "guild", "guild": "999@gone.example"},
            ]
        }
    )

    assert normalize_guild_navigation(
        payload,
        [(11, "home.example"), (22, "remote.example"), (33, "home.example")],
        "home.example",
    ) == {
        "items": [
            {
                "kind": "group",
                "id": "friends",
                "name": "Friends",
                "color": "#2563eb",
                "guilds": ["22@remote.example", "11@home.example"],
                "collapsed": True,
            },
            {"kind": "guild", "guild": "33@home.example"},
        ]
    }


def test_guild_navigation_rejects_duplicate_and_malformed_groups() -> None:
    with pytest.raises(ValidationError, match="each guild can appear only once"):
        GuildNavigationUpdate.model_validate(
            {
                "items": [
                    {"kind": "guild", "guild": "11@home.example"},
                    {
                        "kind": "group",
                        "id": "again",
                        "name": "Again",
                        "guilds": ["11@home.example"],
                    },
                ]
            }
        )
    group = {"kind": "group", "id": "group", "name": "Group", "guilds": ["11@home.example"]}
    assert len(GuildNavigationUpdate.model_validate({"items": [group]}).items) == 1
    for invalid in ({"id": "bad id"}, {"name": " "}, {"guilds": []}, {"color": "red"}):
        with pytest.raises(ValidationError):
            GuildNavigationUpdate.model_validate({"items": [group | invalid]})


def test_corrupt_stored_guild_navigation_falls_back_safely() -> None:
    parsed = parse_stored_guild_navigation({"items": [{"kind": "unknown"}]})
    assert parsed.items == []


def test_guild_navigation_canonicalizes_singleton_groups() -> None:
    payload = GuildNavigationUpdate.model_validate(
        {
            "items": [
                {
                    "kind": "group",
                    "id": "singleton",
                    "name": "Singleton",
                    "guilds": ["11@home.example"],
                }
            ]
        }
    )

    assert normalize_guild_navigation(
        payload,
        [(11, "home.example")],
        "home.example",
    ) == {"items": [{"kind": "guild", "guild": "11@home.example"}]}


def test_guild_navigation_rejects_nested_group_items() -> None:
    with pytest.raises(ValidationError):
        GuildNavigationUpdate.model_validate(
            {
                "items": [
                    {
                        "kind": "group",
                        "id": "outer",
                        "name": "Outer",
                        "guilds": [
                            {
                                "kind": "group",
                                "id": "nested",
                                "name": "Nested",
                                "guilds": ["11@home.example"],
                            }
                        ],
                    }
                ]
            }
        )


@pytest.mark.asyncio
async def test_accessible_navigation_queries_membership_without_notification_settings():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from sqlalchemy.dialects import postgresql

    from app.api.users import accessible_guild_navigation_refs

    refs = [(10, "home.test"), (10, "remote.test")]
    session = SimpleNamespace(execute=AsyncMock(return_value=Mock(all=Mock(return_value=refs))))
    auth = SimpleNamespace(user=SimpleNamespace(id=7, origin_domain="home.test"))
    assert await accessible_guild_navigation_refs(session, auth) == refs
    statement = session.execute.call_args.args[0]
    sql = str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "JOIN guild_members" in sql
    assert "guild_members.guild_domain = guilds.origin_domain" in sql
    assert "guild_members.user_id = 7" in sql
    assert "guild_members.user_domain = 'home.test'" in sql
    assert "guild_notification_settings" not in sql
