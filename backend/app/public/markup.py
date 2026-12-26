"""Turn community Markdown into a small, safe subset of HTML."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlsplit

from markupsafe import Markup, escape

Link = Callable[[str, Markup], Markup]
MAX_DEPTH = 6

INLINE = re.compile(
    r"\\(?P<escaped>[\\`*_~|>\[\]()#<-])"
    r"|`(?P<code>[^`\n]+)`"
    r"|\[(?P<label>[^\[\]\n]{1,300})\]\((?P<target>https?://[^\s()<>]{1,2000})\)"
    r"|<(?P<angle>https?://[^\s<>]{1,2000})>"
    r"|(?P<url>https?://[^\s<>|]{1,2000})"
    r"|<a?:(?P<emoji>[A-Za-z0-9_]{2,32}):[0-9]{1,19}(?:@[A-Za-z0-9.-]{1,253})?>"
    r"|<t:(?P<time>-?[0-9]{1,12})(?::[a-zA-Z])?>"
    r"|<(?P<mention>@&|@!?|#)[0-9]{1,19}(?:@[A-Za-z0-9.-]{1,253})?>"
    r"|\*\*(?P<bold>[^\n]+?)\*\*(?!\*)"
    r"|__(?P<underline>[^\n]+?)__(?!_)"
    r"|~~(?P<strike>[^\n]+?)~~"
    r"|\|\|(?P<spoiler>[^\n]+?)\|\|"
    r"|\*(?P<star>[^\s*](?:[^*\n]*[^\s*])?)\*"
    r"|(?<![A-Za-z0-9_])_(?P<under>[^\s_](?:[^_\n]*[^\s_])?)_(?![A-Za-z0-9_])"
)
MENTIONS = {"@": "@member", "@!": "@member", "@&": "@role", "#": "#channel"}
TAGS = {
    "bold": Markup("<strong>{}</strong>"),
    "underline": Markup("<u>{}</u>"),
    "strike": Markup("<s>{}</s>"),
    "spoiler": Markup('<span class="spoiler" tabindex="0">{}</span>'),
    "star": Markup("<em>{}</em>"),
    "under": Markup("<em>{}</em>"),
}
HEADING = re.compile(r"(#{1,3}) +(\S.*)")
BULLET = re.compile(r" {0,6}[-*] +(\S.*)")
NUMBER = re.compile(r" {0,6}([0-9]{1,4})[.)] +(\S.*)")
FENCE = re.compile(r"```[^\n`]{0,40}\n?(.*?)(?:```|\Z)", re.S)


def trim_url(url: str) -> tuple[str, str]:
    """Leave sentence punctuation and an unmatched closing bracket outside a link."""
    end = len(url)
    while end and (
        url[end - 1] in ".,;:!?'\"*_~、。"
        or (url[end - 1] == ")" and url.count(")", 0, end) > url.count("(", 0, end))
    ):
        end -= 1
    return url[:end], url[end:]


def safe_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return (
            parts.scheme in {"http", "https"}
            and bool(parts.hostname)
            and parts.username is None
            and not re.search(r"[\x00-\x20\x7f\\]", url)
        )
    except ValueError:
        return False


def plain_link(url: str, label: Markup) -> Markup:
    return Markup(
        '<a href="{}" rel="ugc nofollow noopener noreferrer" referrerpolicy="no-referrer">{}</a>'
    ).format(url, label)


def inline(source: str, link: Link = plain_link, depth: int = 0) -> Markup:
    if depth > MAX_DEPTH:
        return escape(source)
    parts: list[Markup] = []
    position = 0
    for match in INLINE.finditer(source):
        parts.append(escape(source[position : match.start()]))
        position = match.end()
        kind, value = match.lastgroup or "", match[match.lastgroup or 0]
        if kind == "escaped" or not kind:
            parts.append(escape(value))
        elif kind == "code":
            parts.append(Markup("<code>{}</code>").format(value))
        elif kind == "target":
            # Show where a renamed link really goes.
            label = Markup("{} ({})").format(match["label"], urlsplit(value).hostname or "")
            parts.append(link(value, label) if safe_url(value) else escape(match[0]))
        elif kind in {"url", "angle"}:
            url, rest = trim_url(value) if kind == "url" else (value, "")
            shown = url if len(url) <= 80 else url[:77] + "…"
            parts.append(link(url, escape(shown)) if safe_url(url) else escape(url))
            parts.append(escape(rest))
        elif kind == "emoji":
            parts.append(escape(f":{value}:"))
        elif kind == "mention":
            parts.append(Markup('<span class="mention">{}</span>').format(MENTIONS[value]))
        elif kind == "time":
            try:
                moment = datetime.fromtimestamp(int(value), UTC)
            except (OverflowError, ValueError, OSError):
                parts.append(escape(match[0]))
                continue
            parts.append(
                Markup('<time datetime="{}">{}</time>').format(
                    moment.isoformat(), f"{moment:%Y-%m-%d %H:%M} UTC"
                )
            )
        else:
            parts.append(TAGS[kind].format(inline(value, link, depth + 1)))
    parts.append(escape(source[position:]))
    return Markup("").join(parts)


def blocks(source: str, link: Link = plain_link) -> Markup:
    """Render a whole post. Raw HTML always comes out as visible text."""
    html: list[Markup] = []
    position = 0
    for fence in FENCE.finditer(source):
        html.append(prose(source[position : fence.start()], link))
        html.append(Markup("<pre><code>{}</code></pre>").format(fence[1].strip("\n")))
        position = fence.end()
    html.append(prose(source[position:], link))
    return Markup("").join(html)


def prose(source: str, link: Link) -> Markup:
    html: list[Markup] = []
    group: list[Markup] = []
    kind = ""
    start = 1

    def close() -> None:
        nonlocal group
        if group:
            if kind == "ol":
                html.append(Markup('<ol start="{}">{}</ol>').format(start, Markup("").join(group)))
            elif kind == "ul":
                html.append(Markup("<ul>{}</ul>").format(Markup("").join(group)))
            else:
                tag = "blockquote" if kind == "quote" else "p"
                html.append(
                    Markup(f"<{tag}>{{}}</{tag}>").format(Markup("<br>").join(group))  # noqa: S704
                )
        group = []

    for line in source.split("\n"):
        heading, bullet, number = HEADING.match(line), BULLET.match(line), NUMBER.match(line)
        if not line.strip():
            close()
            kind = ""
            continue
        if heading:
            close()
            kind = ""
            # The page title is the h1 and each section an h2, so posts begin at h3.
            level = len(heading[1]) + 2
            html.append(
                Markup(f"<h{level}>{{}}</h{level}>").format(  # noqa: S704
                    inline(heading[2], link)
                )
            )
            continue
        next_kind = "ul" if bullet else "ol" if number else "quote" if line[:2] == "> " else "p"
        if next_kind != kind:
            close()
            kind = next_kind
            start = int(number[1]) if number else 1
        if bullet or number:
            item = bullet[1] if bullet else number[2] if number else ""
            group.append(Markup("<li>{}</li>").format(inline(item, link)))
        else:
            group.append(inline(line[2:] if kind == "quote" else line, link))
    close()
    return Markup("").join(html)


def summary(source: str | None, limit: int = 200) -> str:
    """Plain text for cards and descriptions. Spoilers stay hidden."""
    text = re.sub(r"\|\|.+?\|\|", "…", source or "", flags=re.S)
    text = FENCE.sub(" ", text)
    text = re.sub(r"(?m)^\s*(?:#{1,3}|>|[-*]) +", "", text)
    text = str(inline(text, lambda url, label: label).striptags())
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
