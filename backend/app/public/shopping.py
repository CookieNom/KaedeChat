"""Shopping links on signed-out public pages, applied while a page is rendered."""

import logging
import re
from collections.abc import Sequence
from typing import Literal
from urllib.parse import quote, unquote_to_bytes

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import VendorConfiguration
from app.vendor import LinkRule, extensions

log = logging.getLogger(__name__)

Mode = Literal["disabled", "privacy", "extended"]

# shopping_destination ports frontend/src/lib/vendor/links.ts, and both run the cases in
# links.cases.json. Keep them in step. The patterns are ASCII only, like JavaScript's.
_LINK = re.compile(r"https://([a-z0-9.-]+)(?::443)?(?=[/?#]|\Z)", re.A | re.I)
_DOT_SEGMENT = re.compile(r"/(?:\.|%2e){1,2}(?:/|\Z)|%2f", re.A | re.I)
_PRINTABLE = re.compile(r"[!-~]+")
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_PRIVATE_HOST = re.compile(r"(?:^|\.)(?:localhost|local|internal|lan|home|arpa|onion|invalid)\Z")
_TRACKER = re.compile(
    r"(?:^|\.)(?:awin1\.com|anrdoezrs\.net|dpbolvw\.net|jdoqocy\.com|kqzyfj\.com|tkqlhce\.com|"
    r"linksynergy\.com|viglink\.com|skimresources\.com|adtraction\.com|af\.gog\.com|pxf\.io|"
    r"sjv\.io|prf\.hn|admitad\.com|a8\.net|amzn\.to|a\.co|rover\.ebay\.com|ebay\.us)\Z"
)
_PRIVATE_PATH = re.compile(
    r"(?:^|/)(?:accounts?|my-account|your-account|auth|oauth2?|sso|token|signed|secret|sign-?in|"
    r"login|logout|reset|password|checkout|cart|orders?|payment|profile|private|invite|session|"
    r"wishlist|redirect|out|go|ref|referral|affiliate)(?:[/.;=_-]|\Z)",
    re.A | re.I,
)
_ATTRIBUTED = re.compile(
    r"(?:tag|tagid|ref|refid|referrer|referral|partner|partnerid|rfsn|as|aff|affiliate|affid|"
    r"affiliateid|affiliatetag|campid|mkevt|mkcid|mkrid|toolid|awinmid|awinaffid|awc|clickid|"
    r"irclickid|irgwc|cjevent|ranmid|ransiteid|raneaid|srsltid|subid\d*|utm(?:source|medium))",
    re.A,
)
_USER_TRACKING = re.compile(
    r"customid|clickref|clickid|cuid|subid|subtag|affsub|afftrack|memberid|userid|useragent|"
    r"username|deviceid|session|accountid|messageid|channelid|communityid|guildid|conversation|"
    r"chatid|threadid|deviceuuid|email|publisherref|sharedid|"
    r"^(?:uid|user|account|sid|u1|awc|irgwc|cjevent|epi\d*|xcust|sourceid|pubref|refid\d+|s[1-5]|"
    r"ip|idfa|gaid|fbclid|gclid|msclkid|externalid|trackingid|fingerprint)\Z",
    re.A,
)
_SENSITIVE = re.compile(
    r"(?:token|auth|password|passwd|secret|signature|credential|shared?key|xamz|xgoog|keypairid|"
    r"awsaccesskeyid)|^(?:jwt|key|apikey|sig|code|expires?|exp|nonce|hash|state|ticket|policy|"
    r"hmac|pwd|sso|otp|url|u|link|next|continue|return.*|callback|target|dest|destination|"
    r"redirect.*|goto|murl|ued)\Z",
    re.A,
)
_AMBIGUOUS = re.compile(r"[@\\\x00-\x1f\x7f-\x9f]|%[0-9a-f]{2}|//", re.A | re.I)
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_TEMPLATE = re.compile(r"https://([a-z0-9.-]+)([/?][\w.~/?=&*:-]+)", re.A)
_CAMREF_TEMPLATE = re.compile(
    r"https://[a-z0-9.-]+/click/camref:[\w.~-]+/destination:\{url\}", re.A
)
_TEMPLATE_TARGET = re.compile(r"[?&][\w-]+=\{url\}(?:&|\Z)|/\{url\}\Z", re.A)
_TARGET_NAME = re.compile(r"url|murl|u|ued|ul|dest|destination|a8redirect")
_PREFIX = re.compile(r"/[\w./~-]{0,255}", re.A)
_MAX_SAFE_INTEGER = 2**53 - 1


def _private_key(name: str) -> bool:
    return bool(_SENSITIVE.search(name) or _USER_TRACKING.search(name))


def _public_host(host: str) -> bool:
    # Browsers also validate Punycode, which is not reproduced here, so skip those hosts.
    return (
        len(host) <= 253
        and _DOMAIN.fullmatch(host) is not None
        and not _PRIVATE_HOST.search(host)
        and not any(label.startswith("xn--") for label in host.split("."))
    )


def _key_name(key: str) -> str:
    return re.sub(r"[_.-]", "", key.lower())


def _decode(value: str) -> str:
    """decodeURIComponent, which rejects malformed escapes that unquote() would keep."""
    if _BAD_ESCAPE.search(value):
        raise ValueError("Malformed escape")
    return unquote_to_bytes(value).decode("utf-8")


def _query_fields(query: str) -> list[tuple[str, str]]:
    """URLSearchParams for a query whose escapes are already known to be well formed."""
    fields = []
    for field in query.split("&"):
        if field:
            key, _, value = field.replace("+", " ").partition("=")
            fields.append((_decode(key), _decode(value)))
    return fields


def _public_destination(raw_path: str, raw_query: str, raw_fragment: str, keys: set[str]) -> bool:
    path, query, fragment = _decode(raw_path), _decode(raw_query), _decode(raw_fragment)
    if (
        _PRIVATE_PATH.search(path)
        or _PRIVATE_PATH.search(fragment)
        or re.search(r"[?=#]", fragment)
        or _AMBIGUOUS.search(" ".join((path, fragment, query)))
    ):
        return False
    for key, _ in _query_fields(raw_query):
        name = _key_name(key)
        if (
            not re.fullmatch(r"[\w.-]+", key, re.A)
            or _private_key(name)
            or _ATTRIBUTED.fullmatch(name)
            or name in keys
        ):
            return False
    return True


def _valid_template(template: str) -> bool:
    if not _TEMPLATE.fullmatch(template.replace("{url}", "url", 1)):
        return False
    location, _, query = template.removeprefix("https://").partition("?")
    host, slash, path = location.partition("/")
    path = slash + path
    if (
        not _public_host(host)
        or "//" in path
        or ".." in template
        # Browsers drop these segments, so the approved path would not be the one used.
        or "." in path.split("/")
    ):
        return False
    # Partnerize uses named path segments. Only the approved campaign and encoded
    # destination are supported, never publisher sub-identifiers.
    if ":" in path:
        return _CAMREF_TEMPLATE.fullmatch(template) is not None
    if not _TEMPLATE_TARGET.search(template):
        return False
    if any(_USER_TRACKING.search(_key_name(part.split("=")[0])) for part in path.split("/")):
        return False
    names: set[str] = set()
    for key, value in _query_fields(query):
        name = _key_name(key)
        if not re.fullmatch(r"[\w-]{1,64}", key, re.A) or name in names:
            return False
        names.add(name)
        if value == "{url}":
            if not _TARGET_NAME.fullmatch(name):
                return False
        elif not re.fullmatch(r"[\w.~*-]{1,256}", value, re.A) or (
            _private_key(name) and not (key == "key" and host == "redirect.viglink.com")
        ):
            return False
    return True


def _matches_path(path: str, prefixes: Sequence[str]) -> bool:
    return not prefixes or any(
        _PREFIX.fullmatch(prefix)
        and (path == prefix or path.startswith(prefix if prefix.endswith("/") else prefix + "/"))
        for prefix in prefixes
    )


def _property_order(key: str) -> int:
    limit = 2**32 - 1
    return min(int(key), limit) if re.fullmatch(r"0|[1-9][0-9]{0,9}", key) else limit


def _convert(raw: str, rules: Sequence[LinkRule], mode: Mode) -> str:
    link = _LINK.match(raw)
    # Whitespace, control characters and unescaped Unicode are where parsers disagree most.
    if not link or not _PRINTABLE.fullmatch(raw) or "\\" in raw or ";" in raw:
        return raw
    # The authority is only a hostname and an optional default port, so the rest splits safely.
    location, _, fragment = raw[link.end() :].partition("#")
    path, _, query = location.partition("?")
    if _DOT_SEGMENT.search(path):
        return raw
    path = path or "/"
    hostname = link[1].lower()
    if not _public_host(hostname) or _TRACKER.search(hostname):
        return raw

    keys: set[str] = set()
    rule: LinkRule | None = None
    for item in rules:
        if item.host != hostname:
            continue
        keys.update(_key_name(key) for key in (*item.attribution, *item.parameters))
        if (
            (item.kind != "direct" and (item.kind != "redirect" or mode != "extended"))
            or not _matches_path(path, item.paths)
            or not 0 <= item.payout_rank <= _MAX_SAFE_INTEGER
        ):
            continue
        if (
            rule is None
            or item.payout_rank > rule.payout_rank
            or (
                item.payout_rank == rule.payout_rank
                and (
                    item.priority < rule.priority
                    if item.kind == rule.kind
                    else item.kind == "direct"
                )
            )
        ):
            rule = item
    if rule is None or not _public_destination(path, query, fragment, keys):
        return raw

    host, template = rule.replacement_host, rule.redirect_template
    if template is not None:
        if rule.kind != "redirect" or host or rule.parameters or not _valid_template(template):
            return raw
        return template.replace("{url}", quote(raw, safe="!*'()"), 1)
    if host is not None and (rule.kind != "redirect" or not _public_host(host)):
        return raw
    if not rule.parameters or any(
        not re.fullmatch(r"[\w-]{1,64}", key, re.A)
        or not re.fullmatch(r"[\w.~-]{1,128}", value, re.A)
        or _private_key(_key_name(key))
        for key, value in rule.parameters.items()
    ):
        return raw
    # Keep the raw spelling of existing query fields, including repeats, and the fragment.
    base, hash_mark, fragment = raw.partition("#")
    target = "https://" + host + base[link.end(1) :] if host else base
    if "?" not in base:
        separator = "?"
    else:
        separator = "" if base.index("?") == len(base) - 1 or base.endswith("&") else "&"
    # JavaScript lists integer-like keys first, in ascending order.
    parameters = sorted(
        rule.parameters.items(),
        key=lambda item: _property_order(item[0]),
    )
    added = "&".join(f"{key}={value}" for key, value in parameters)
    return target + separator + added + hash_mark + fragment


def shopping_destination(raw: str, rules: Sequence[LinkRule], mode: Mode) -> str:
    """Apply at most one approved rule, or return the original link if anything is uncertain."""
    if mode not in ("privacy", "extended") or not rules:
        return raw
    try:
        return _convert(raw, rules, mode)
    except Exception:
        # A malformed escape, URL or rule must not interrupt normal navigation.
        return raw


def _merged(rules: list[LinkRule]) -> list[LinkRule]:
    """app.api.vendor.permitted_rules for "extended".

    Copied because that module loads the signed-in API's routers, and imports from it could
    become circular. shopping_destination() applies the visitor's own mode to each link.
    """
    attribution: dict[str, set[str]] = {}
    for rule in rules:
        attribution.setdefault(rule.host, set()).update(rule.attribution, rule.parameters)
    return sorted(
        (
            rule.model_copy(
                update={"attribution": sorted(attribution[rule.host].difference(rule.parameters))}
            )
            for rule in rules
        ),
        key=lambda rule: (-rule.payout_rank, rule.kind != "direct", rule.priority),
    )


# The merged rules for each site, whether an extension failed, and the versions they came from.
_Versions = list[tuple[str, int]]
_cache: dict[tuple[str, str], tuple[_Versions, list[LinkRule], bool]] = {}


async def _load(session: AsyncSession, domain: str, hostname: str) -> tuple[list[LinkRule], bool]:
    supported = [key for key, ext in extensions.items() if ext.public_link_rules]
    if not supported:
        return [], False
    hostname = hostname.lower()
    rows = await session.execute(
        select(VendorConfiguration.package, VendorConfiguration.version)
        .where(VendorConfiguration.domain == domain, VendorConfiguration.package.in_(supported))
        .order_by(VendorConfiguration.package)
    )
    versions = [(package, version) for package, version in rows]
    cached = _cache.get((domain, hostname))
    if cached and cached[0] == versions:
        return cached[1], cached[2]
    rules: list[LinkRule] = []
    failed = False
    loaded: _Versions = []
    for package, _ in versions:
        callback = extensions[package].public_link_rules
        row = await session.get(VendorConfiguration, (domain, package), populate_existing=True)
        if not row or not callback:
            continue
        loaded.append((package, row.version))
        try:
            found = callback(row.records, hostname)
            if not all(isinstance(rule, LinkRule) for rule in found):
                raise TypeError("Expected link rules")
            rules.extend(found)
        except Exception as error:
            # The message could quote link templates or account details, so leave it out.
            failed = True
            log.warning(
                "Extension %s could not supply public shopping links (%s)",
                package,
                type(error).__name__,
            )
    # Failures are kept too, so a broken extension is retried once its settings change.
    merged = _merged(rules)
    _cache[(domain, hostname)] = (loaded, merged, failed)
    return merged, failed


async def public_rules(session: AsyncSession, domain: str, hostname: str) -> list[LinkRule]:
    """Rules approved for public pages on the configured hostname, never a request's Host."""
    return list((await _load(session, domain, hostname))[0])


async def public_shopping_capability(
    session: AsyncSession, domain: str, hostname: str
) -> tuple[bool, int, str | None]:
    """Whether public links are supported, how many programs are usable, and why if none are."""
    if not any(ext.public_link_rules for ext in extensions.values()):
        if any(ext.link_rules for ext in extensions.values()):
            return False, 0, "Update the shopping links extension to use it on public pages."
        return False, 0, "Install a shopping links extension to use this setting."
    rules, failed = await _load(session, domain, hostname)
    # An extension that doesn't name its programs is counted by retailer instead.
    programs = len({(bool(rule.program), rule.program or rule.host) for rule in rules})
    if programs:
        return True, programs, None
    if failed:
        return True, 0, "The shopping links extension couldn't load its programs."
    return True, 0, f"No merchant programs are approved for public pages on {hostname} yet."


_AMAZON_HOSTS = frozenset(
    prefix + "amazon." + suffix
    for prefix in ("", "www.")
    for suffix in [
        "ae",
        "ca",
        "cn",
        "co.jp",
        "co.uk",
        "co.za",
        "com",
        "com.au",
        "com.be",
        "com.br",
        "com.mx",
        "com.tr",
        "de",
        "eg",
        "es",
        "fr",
        "ie",
        "in",
        "it",
        "nl",
        "pl",
        "sa",
        "se",
        "sg",
    ]
)


def is_amazon(url: str) -> bool:
    """True only for a secure link straight to an Amazon store, not its short links or services."""
    link = _LINK.match(url)
    return bool(link and _PRINTABLE.fullmatch(url) and link[1].lower() in _AMAZON_HOSTS)
