import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.api import vendor
from app.public import shopping
from app.public.shopping import is_amazon, shopping_destination
from app.vendor import Extension, LinkRule, load_extensions

# The web and mobile clients consume these exact cases too.
CASES = json.loads(
    (Path(__file__).parents[2] / "frontend/src/lib/vendor/links.cases.json").read_text()
)
RULES = [LinkRule(**rule) for rule in CASES["rules"]]


@pytest.mark.parametrize("case", CASES["changes"], ids=lambda case: case["original"])
def test_applies_just_one_eligible_rule(case):
    original, expected = case["original"], case["expected"]
    assert shopping_destination(original, RULES, case["mode"]) == expected
    assert shopping_destination(original, RULES, "disabled") == original
    assert shopping_destination(original, [], "extended") == original
    assert shopping_destination(expected, RULES, "extended") == expected
    if original.split("/")[2].lower() != expected.split("/")[2].lower():
        assert shopping_destination(original, RULES, "privacy") == case.get(
            "privacyExpected", original
        )


@pytest.mark.parametrize("original", CASES["unchanged"])
def test_preserves_ineligible_links(original):
    assert shopping_destination(original, RULES, "extended") == original


@pytest.mark.parametrize(
    ("index", "changes"),
    [
        (1, {"replacement_host": "track.test"}),
        (1, {"redirect_template": RULES[0].redirect_template}),
        (1, {"kind": "redirect", "replacement_host": "shop.test@other.test"}),
        (1, {"parameters": {"customid": "alice"}}),
        *(
            (0, {"redirect_template": template})
            for template in (
                "http://track.test/?u={url}",
                "https://127.0.0.1/?u={url}",
                "https://host.local/?u={url}",
                "https://shop.test@track.test/?u={url}",
                "https://track.test/?u={url}&dest={url}",
                "https://track.test/?u={url}&clickref=alice",
                "https://prf.hn/click/camref:abc/pubref:alice/destination:{url}",
                "https://track.test/clickref/alice/{url}",
                "https://track.test/customid=alice/{url}",
                "https://track.test/?u={url}&clickref={user}",
            )
        ),
    ],
)
def test_rejects_unsafe_rules(index, changes):
    original = "https://shop.test/en/product"
    rule = RULES[index].model_copy(update=changes)
    assert shopping_destination(original, [rule], "extended") == original


@pytest.mark.parametrize(
    "host",
    [
        "shop.local",
        "192.168.0.10",
        "www.awin1.com",
        "af.gog.com",
        "a.co",
        "rover.ebay.com",
        "track.adtraction.com",
    ],
)
def test_never_treats_private_or_tracking_hosts_as_retailers(host):
    original = f"https://{host}/en/product"
    rule = RULES[1].model_copy(update={"host": host})
    assert shopping_destination(original, [rule], "extended") == original


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        ("https://shop.test:443/en?", "https://shop.test:443/en?tag=1"),
        ("https://shop.test/en?a&", "https://shop.test/en?a&tag=1"),
        ("https://shop.test?a=1#", "https://shop.test?a=1&tag=1#"),
        ("https://shop.test/en?a=caf%C3%A9+x", "https://shop.test/en?a=caf%C3%A9+x&tag=1"),
        # Python and JavaScript, or Python's URL and escape handling, disagree about these.
        *(
            (link, link)
            for link in (
                "https://shop.test./en",
                "https://shop.test:/en",
                "https://shop.test:0443/en",
                "https://shop.test/en?x=%ED%A0%80",
                "https://shop.test/en?x=%zz",
                "https://shop.test/en?%E2%84%AAx=1",
                "https://shop.test/en?%C5%BFig=1",
                "https://shop.test/en?x=%0A",
                "https://shop.test/en\ufeff",
                "https://shop.test/en\x01",
                "https://shop.test/en\n",
                "https://shop.test/caf\u00e9",
            )
        ),
    ],
)
def test_parser_differences_keep_the_original(original, expected):
    rule = LinkRule(host="shop.test", parameters={"tag": "1"})
    assert shopping_destination(original, [rule], "privacy") == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.amazon.com/dp/B0?tag=store-20", True),
        ("https://AMAZON.co.uk/dp/B0", True),
        ("http://www.amazon.com/dp/B0", False),
        ("https://www.amazon.com.evil.test/", False),
        ("https://www.amazon.com@evil.test/", False),
        ("https://evilamazon.com/", False),
        ("https://amazon.dev/", False),
        ("https://aws.amazon.com/", False),
        ("https://amzn.to/x", False),
    ],
)
def test_amazon_hosts_are_exact(url, expected):
    assert is_amazon(url) is expected


def test_parameters_follow_javascript_property_order():
    fields = {"b": "1", "4294967295": "z", "4294967294": "y", "2": "x", "01": "w"}
    rule = LinkRule(host="shop.test", parameters=fields)
    assert shopping_destination("https://shop.test/", [rule], "privacy") == (
        "https://shop.test/?2=x&4294967294=y&b=1&4294967295=z&01=w"
    )


class Session:
    """Just the two reads used here, counting how often whole catalogs are loaded."""

    def __init__(self, **records):
        self.rows = {
            key: SimpleNamespace(records=value, version=1) for key, value in records.items()
        }
        self.loads = 0

    async def execute(self, _statement):
        return [(key, row.version) for key, row in sorted(self.rows.items())]

    async def get(self, _model, key, **_options):
        self.loads += 1
        return self.rows.get(key[1])


def extension(public=None):
    return Extension(
        "Example",
        "",
        [],
        lambda rows: rows,
        lambda rows, _platform: [LinkRule(host="chat.test", parameters={"ref": "chat"})],
        public_link_rules=public,
    )


def by_hostname(rows, hostname):
    return [LinkRule(**row["rule"]) for row in rows if hostname in row["public_hosts"]]


@pytest.fixture
def installed(monkeypatch):
    packages: dict[str, Extension] = {}
    monkeypatch.setattr(shopping, "extensions", packages)
    monkeypatch.setattr(shopping, "_cache", {})
    return packages


async def test_legacy_extension_loads_without_public_rules(tmp_path, installed):
    package = tmp_path / "legacy"
    package.mkdir()
    (package / "extension.py").write_text(
        "from app.vendor import Extension, LinkRule\n"
        'extension = Extension("Legacy", "", [], lambda rows: rows,\n'
        '    lambda rows, platform: [LinkRule(host="shop.test", parameters={"ref": "x"})])'
    )
    session = Session(legacy=[{}])
    supported, count, reason = await shopping.public_shopping_capability(session, "a", "site.test")
    assert (supported, count) == (False, 0) and "Install" in reason
    installed.update(load_extensions(tmp_path))
    assert installed["legacy"].public_link_rules is None
    assert await shopping.public_rules(session, "a", "site.test") == []
    supported, count, reason = await shopping.public_shopping_capability(session, "a", "site.test")
    assert (supported, count) == (False, 0) and "Update" in reason


async def test_rules_are_isolated_by_hostname_and_cached_by_version(installed):
    installed["example"] = extension(by_hostname)
    session = Session(
        example=[
            {"rule": {"host": h, "program": "one", **r}, "public_hosts": ["site.test"]}
            for h, r in (("a.test", {"parameters": {"ref": "x"}}), ("b.test", {}))
        ]
        + [{"rule": {"host": "a.test", "program": "two"}, "public_hosts": ["other.test"]}]
    )
    rules = await shopping.public_rules(session, "home", "SITE.test")
    assert [rule.host for rule in rules] == ["a.test", "b.test"]
    assert "program" not in rules[0].model_dump()
    assert await shopping.public_shopping_capability(session, "home", "site.test") == (
        True,
        1,
        None,
    )
    assert session.loads == 1
    assert len(await shopping.public_rules(session, "home", "other.test")) == 1
    supported, count, reason = await shopping.public_shopping_capability(
        session, "home", "chat.test"
    )
    assert supported and not count and "chat.test" in reason
    row = session.rows["example"]
    row.version, row.records = 2, []
    assert await shopping.public_rules(session, "home", "site.test") == []
    row.version, row.records = 1, None
    installed.clear()
    assert await shopping.public_rules(session, "home", "other.test") == []


@pytest.mark.parametrize("wrong_type", [False, True])
async def test_failing_extension_is_contained_and_logged_safely(installed, caplog, wrong_type):
    def broken(_rows, _hostname):
        if wrong_type:
            return [{"host": "private-token"}]
        raise RuntimeError("https://track.test/?key=private-token")

    installed["broken"] = extension(broken)
    session = Session(broken=[{}])
    with caplog.at_level(logging.WARNING):
        assert await shopping.public_rules(session, "home", "site.test") == []
    assert "broken" in caplog.text
    assert "private-token" not in caplog.text and "track.test" not in caplog.text
    supported, count, reason = await shopping.public_shopping_capability(
        session, "home", "site.test"
    )
    assert supported and not count and "couldn't load" in reason
    # Other extensions keep working.
    installed["example"] = extension(by_hostname)
    session.rows["example"] = SimpleNamespace(
        version=1, records=[{"rule": {"host": "a.test"}, "public_hosts": ["site.test"]}]
    )
    assert len(await shopping.public_rules(session, "home", "site.test")) == 1


def test_merging_matches_the_signed_in_api():
    assert shopping._merged(RULES) == vendor.permitted_rules(RULES, "extended")
