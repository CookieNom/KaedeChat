"""Select published server baselines independently of abandoned Git tags."""

import json
import re
import sys

TAG = re.compile(r"server-v(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")


def version(tag):
    if not TAG.fullmatch(tag):
        raise ValueError("invalid server release tag")
    return tuple(map(int, tag.removeprefix("server-v").split(".")))


def baselines(pages, target):
    current = version(target)
    if not isinstance(pages, list) or not pages:
        raise ValueError("missing release history")
    published = set()
    for page in pages:
        if not isinstance(page, list):
            raise ValueError("invalid release page")
        for release in page:
            tag = release["tag_name"]
            if tag == target:
                raise ValueError("server release already exists for the selected tag")
            if not tag.startswith("server-v") or release["draft"] or release["prerelease"]:
                continue
            if not release["published_at"] or version(tag) >= current or tag in published:
                raise ValueError("inconsistent server release history or stale target")
            published.add(tag)
    return sorted(published, key=version, reverse=True)


if __name__ == "__main__":
    for prior in baselines(json.load(sys.stdin), sys.argv[1]):
        print(prior)
