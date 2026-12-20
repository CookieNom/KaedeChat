from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from app.db.models import TrackerTask, User


def attribution(actor: User) -> dict[str, str]:
    return {"actor": f"{actor.id}@{actor.origin_domain}", "at": datetime.now(UTC).isoformat()}


def attachments(values: dict[str, Any]) -> dict[str, tuple[str, int, dict[str, Any]]]:
    return {
        item.get("id") or sha256(item["url"].encode()).hexdigest(): (key, index, item)
        for key, items in values.items()
        if isinstance(items, list)
        for index, item in enumerate(items, 1)
        if isinstance(item, dict) and ("id" in item or "url" in item)
    }


def record_activity(
    task: TrackerTask,
    actor: User,
    changes: list[str],
    previous: dict[str, Any] | None = None,
    *,
    parts: tuple[str, ...] = (),
) -> None:
    activity = dict(task.activity or {})
    stamp = attribution(actor)
    editors = dict(activity.get("editors", {}))
    for part in parts:
        editors[part] = stamp
    changes = [*changes, *(f"Changed {part}" for part in parts)]
    if previous is not None:
        current = task.custom_values or {}
        for key in sorted(previous.keys() | current.keys()):
            if previous.get(key) != current.get(key):
                if key in current:
                    editors[f"field {key}"] = stamp
                    items = current[key]
                    if (
                        isinstance(items, list)
                        and items
                        and isinstance(items[0], dict)
                        and "text" in items[0]
                    ):
                        previous_items = previous.get(key, [])
                        for index, comment in enumerate(items):
                            if index >= len(previous_items):
                                changes.append(f"Commented on {key} #{index + 1}")
                            elif previous_items[index]["text"] != comment["text"]:
                                changes.append(f"Edited comment {key} #{index + 1}")
                            elif previous_items[index] != comment:
                                changes.append(f"Changed reactions on {key} #{index + 1}")
                    else:
                        changes.append(f"Updated field {key}")
                else:
                    editors.pop(f"field {key}", None)
                    changes.append(f"Cleared field {key}")
        before, after = attachments(previous), attachments(current)
        owners = dict(activity.get("attachments", {}))
        for ref, (key, index, _) in before.items():
            if ref not in after:
                owners.pop(ref, None)
                changes.append(f"Removed attachment #{index} from {key}")
        for ref, (key, index, _) in after.items():
            if ref not in before:
                owners[ref] = stamp
                changes.append(f"Attached #{index} to {key}")
            else:
                old_key, old_index, old_item = before[ref]
                if old_key != key:
                    changes.append(f"Moved {old_key} #{old_index} to {key} #{index}")
                if old_item != after[ref][2]:
                    changes.append(f"Edited attachment #{index} in {key}")
        activity["attachments"] = owners
    activity["editors"] = editors
    activity["events"] = [*activity.get("events", [])[-99:], {**stamp, "changes": changes}]
    task.activity = activity


def task_evidence(task: TrackerTask, fields: list[dict[str, Any]]) -> dict[str, Any]:
    labels = {field["id"]: field["name"] for field in fields}

    def label(key: str) -> str:
        return f"{labels[key]} ({key})" if key in labels else key

    activity = task.activity or {}
    values = deepcopy(task.custom_values or {})
    snapshot = []
    for field in fields:
        value = values.get(field["id"])
        if field["type"] == "attachments" and value:
            # Preserve ordering and file identity without copying private URLs.
            value = [
                {key: item[key] for key in ("id", "name", "type") if key in item} for item in value
            ]
        snapshot.append(
            {"id": field["id"], "name": field["name"], "type": field["type"], "value": value}
        )
    owners = activity.get("attachments", {})
    return {
        "task_snapshot": {
            "title": task.title,
            "description": task.description,
            "priority": task.priority,
            "assignee": (
                f"{task.assignee_id}@{task.assignee_domain}"
                if task.assignee_id is not None
                else None
            ),
            "due_at": task.due_at.isoformat() if task.due_at else None,
            "completed_at": task.completed_at.isoformat() if task.completed_at else None,
            "position": task.position,
            "fields": snapshot,
        },
        "task_editors": [
            {"part": label(part[6:]) if part.startswith("field ") else part, **editor}
            for part, editor in activity.get("editors", {}).items()
        ],
        "task_activity": deepcopy(activity.get("events", [])),
        "task_attachments": [
            {"field": label(key), "index": index, **owners[ref]}
            for ref, (key, index, _) in attachments(values).items()
            if ref in owners
        ],
        "task_comments": [
            {"field": label(key), **item}
            for key, items in values.items()
            if isinstance(items, list)
            for item in items
            if isinstance(item, dict) and "text" in item
        ],
    }
