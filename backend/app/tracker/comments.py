from typing import Any

from app.chat.custom_emojis import canonical_reaction_emoji
from app.db.models import User
from app.tracker.activity import attribution


def valid_comment(item: object) -> bool:
    if not isinstance(item, dict) or item.keys() - {
        "text",
        "actor",
        "at",
        "edited_at",
        "reactions",
    }:
        return False
    if not all(isinstance(item.get(k), str) for k in ("actor", "at", "text")):
        return False
    reactions = item.get("reactions", {})
    return (
        isinstance(item.get("edited_at", ""), str)
        and 0 < len(item["text"]) <= 2000
        and bool(item["text"].strip())
        and isinstance(reactions, dict)
        and len(reactions) <= 30
        and all(
            isinstance(emoji, str)
            and len(emoji) <= 320
            and canonical_reaction_emoji(emoji) == emoji
            and isinstance(users, list)
            and bool(users)
            and all(isinstance(user, str) for user in users)
            and len(set(users)) == len(users)
            for emoji, users in reactions.items()
        )
    )


def update_comments(
    history: list[dict[str, Any]], incoming: object, actor: User
) -> tuple[list[dict[str, Any]], list[str]]:
    """Keep comment order and attribution immutable. Only accept the caller's changes."""
    if not isinstance(incoming, list):
        raise ValueError("Invalid comments")
    entries = incoming.copy()
    draft = entries.pop() if entries and isinstance(entries[-1], str) else None
    if len(entries) != len(history):
        raise ValueError("Refresh the task before changing comments.")
    stamp = attribution(actor)
    caller = stamp["actor"]
    updated = []
    check_emojis = []
    for old, entry in zip(history, entries, strict=True):
        if not valid_comment(entry) or any(
            old.get(k) != entry.get(k) for k in ("actor", "at", "edited_at")
        ):
            raise ValueError("Comment attribution cannot be changed.")
        comment = dict(old)
        if old["text"] != entry["text"]:
            if old["actor"] != caller:
                raise ValueError("You can only edit your own comments.")
            comment.update(text=entry["text"].strip(), edited_at=stamp["at"])
            check_emojis.append(comment["text"])
        before, after = old.get("reactions", {}), entry.get("reactions", {})
        for emoji in before.keys() | after.keys():
            previous, users = before.get(emoji, []), after.get(emoji, [])
            if [u for u in previous if u != caller] != [u for u in users if u != caller]:
                raise ValueError("You can only change your own reactions.")
            if caller in users and caller not in previous:
                check_emojis.append(emoji)
        if after:
            comment["reactions"] = after
        else:
            comment.pop("reactions", None)
        updated.append(comment)
    if draft is not None:
        updated.append({**stamp, "text": draft.strip()})
        check_emojis.append(draft)
    return updated, check_emojis
