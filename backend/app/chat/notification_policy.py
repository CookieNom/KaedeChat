from __future__ import annotations

from collections.abc import Iterable, Sequence
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime

from app.chat.allowed_mentions import allowed_mention_texts
from app.chat.mentions import USER_MENTION


def normalize_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def active_guild_mute(
    muted: bool,
    mute_expires_at: datetime | None,
    *,
    now: datetime | None = None,
) -> tuple[bool, datetime | None]:
    if not muted:
        return False, None
    if mute_expires_at is None:
        return True, None
    normalized = normalize_utc(mute_expires_at)
    reference = normalize_utc(now) if now is not None else datetime.now(UTC)
    if normalized <= reference:
        return False, None
    return True, normalized


def is_guild_muted(
    muted: bool,
    mute_expires_at: datetime | None,
    *,
    now: datetime | None = None,
) -> bool:
    return active_guild_mute(muted, mute_expires_at, now=now)[0]


def parse_identity_ref_pairs(
    refs: Sequence[object] | None,
    *,
    default_domain: str | None = None,
) -> list[tuple[int, str]]:
    if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
        return []
    parsed: list[tuple[int, str]] = []
    seen: set[tuple[int, str]] = set()
    for item in refs:
        raw_id: object | None = None
        raw_domain: object | None = None
        if isinstance(item, str):
            if "@" in item:
                raw_id, raw_domain = item.split("@", 1)
            elif default_domain:
                raw_id, raw_domain = item, default_domain
        elif isinstance(item, dict):
            raw_id = item.get("id")
            raw_domain = item.get("origin_domain") or item.get("domain") or default_domain
        if raw_id is None or raw_domain is None:
            continue
        id_text = str(raw_id).strip()
        domain_text = str(raw_domain).strip().lower()
        if not id_text.isdigit() or not domain_text:
            continue
        pair = (int(id_text), domain_text)
        if pair not in seen:
            seen.add(pair)
            parsed.append(pair)
    return parsed


def format_identity_refs(pairs: Iterable[tuple[int, str]]) -> list[dict[str, str]]:
    return [
        {"id": str(entity_id), "origin_domain": domain}
        for entity_id, domain in dict.fromkeys(pairs)
    ]


def extract_direct_mention_pairs_from_message(
    message: object,
    *,
    referenced_author_ref: tuple[int, str] | None = None,
    mention_user_refs: Sequence[object] | None = None,
) -> set[tuple[int, str]]:
    raw_mentions = (
        mention_user_refs
        if mention_user_refs is not None
        else getattr(message, "mention_user_refs", None)
    )
    authorized = set(parse_identity_ref_pairs(raw_mentions))
    if not authorized:
        return set()

    mention_everyone = bool(getattr(message, "mention_everyone", False))
    mention_roles = parse_identity_ref_pairs(getattr(message, "mention_role_refs", None))
    if not mention_everyone and not mention_roles:
        return authorized

    default_domain = str(
        getattr(message, "channel_domain", None) or getattr(message, "origin_domain", "") or ""
    ).lower()
    e2ee = getattr(message, "e2ee", None)
    if isinstance(e2ee, dict) and (
        "rich_payload_digest" in e2ee
        or "message_mention_user_refs" in e2ee
        or "message_replied_user_ref" in e2ee
    ):
        raw_e2ee_users = e2ee.get("message_mention_user_refs")
        candidates = set(
            parse_identity_ref_pairs(
                raw_e2ee_users if isinstance(raw_e2ee_users, Sequence) else None,
                default_domain=default_domain,
            )
        )
        replied_ref = e2ee.get("message_replied_user_ref")
        if isinstance(replied_ref, str):
            candidates.update(
                parse_identity_ref_pairs([replied_ref], default_domain=default_domain)
            )
        if referenced_author_ref is not None:
            candidates.add((referenced_author_ref[0], referenced_author_ref[1].lower()))
        return candidates & authorized

    candidates = set()
    raw_components = getattr(message, "components", None)
    components: Sequence[object] = (
        raw_components
        if isinstance(raw_components, Sequence) and not isinstance(raw_components, (str, bytes))
        else ()
    )
    for text in allowed_mention_texts(getattr(message, "content", None), components):
        for match in USER_MENTION.finditer(text):
            raw_id = match.group("id")
            domain = (match.group("domain") or default_domain).strip().lower()
            if raw_id and raw_id.isdigit() and domain:
                candidates.add((int(raw_id), domain))
    if referenced_author_ref is not None:
        candidates.add((referenced_author_ref[0], referenced_author_ref[1].lower()))
    return candidates & authorized


def compute_direct_mention_user_refs_for_message(
    message: object,
    *,
    explicit_direct_pairs: Iterable[tuple[int, str]] | None = None,
    referenced_author_ref: tuple[int, str] | None = None,
) -> list[dict[str, str]]:
    authorized_list = parse_identity_ref_pairs(getattr(message, "mention_user_refs", None))
    if not authorized_list:
        return []
    if explicit_direct_pairs is not None:
        direct_set = {(uid, dom.lower()) for uid, dom in explicit_direct_pairs}
    else:
        direct_set = extract_direct_mention_pairs_from_message(
            message,
            referenced_author_ref=referenced_author_ref,
        )
    return [
        {"id": str(user_id), "origin_domain": domain}
        for user_id, domain in authorized_list
        if (user_id, domain) in direct_set
    ]


def is_effective_guild_mention(
    message: object,
    *,
    user_id: int,
    user_domain: str,
    suppress_everyone: bool = False,
    suppress_roles: bool = False,
    direct_mention_user_refs: Sequence[object] | None = None,
    mention_user_refs: Sequence[object] | None = None,
    referenced_author_ref: tuple[int, str] | None = None,
    user_role_refs: AbstractSet[tuple[int, str]] | None = None,
) -> bool:
    normalized_domain = user_domain.lower()
    author_id = getattr(message, "author_id", None)
    author_domain = str(getattr(message, "author_domain", "") or "").lower()
    if (author_id, author_domain) == (user_id, normalized_domain):
        return False

    raw_mentions = (
        mention_user_refs
        if mention_user_refs is not None
        else getattr(message, "mention_user_refs", None)
    )
    authorized = set(parse_identity_ref_pairs(raw_mentions))
    if (user_id, normalized_domain) not in authorized:
        return False

    if not suppress_everyone and not suppress_roles:
        return True

    if direct_mention_user_refs is not None:
        direct_pairs = set(parse_identity_ref_pairs(direct_mention_user_refs))
    else:
        direct_pairs = extract_direct_mention_pairs_from_message(
            message,
            referenced_author_ref=referenced_author_ref,
            mention_user_refs=raw_mentions,
        )
    is_direct = (user_id, normalized_domain) in direct_pairs
    if is_direct:
        return True

    is_everyone = bool(getattr(message, "mention_everyone", False))
    if is_everyone and not suppress_everyone:
        return True

    mentioned_roles = set(parse_identity_ref_pairs(getattr(message, "mention_role_refs", None)))
    if user_role_refs is not None:
        normalized_user_roles = {(rid, rdom.lower()) for rid, rdom in user_role_refs}
        is_role = bool(mentioned_roles & normalized_user_roles) or (
            not is_direct and not is_everyone
        )
    else:
        is_role = bool(mentioned_roles) or (not is_direct and not is_everyone)
    return bool(is_role and not suppress_roles)
