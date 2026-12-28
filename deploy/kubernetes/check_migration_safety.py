"""Preview the automatic deployment decision for the working tree."""

import argparse
import subprocess

from migration_safety import manifest, online_revisions, sources
from stack import ROOT
from update_notices import git, target_sources


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base", default="HEAD", help="Git revision to compare against"
    )
    parser.add_argument(
        "--github",
        action="store_true",
        help="Warn in GitHub Actions instead of failing for maintenance",
    )
    args = parser.parse_args()
    try:
        base = git(
            "rev-parse", "--verify", "--end-of-options", args.base + "^{commit}"
        ).strip()
        previous = manifest(target_sources(base))
        files = sources(ROOT)
    except (OSError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"Cannot compare migrations against {args.base!r}: {exc}\n")

    try:
        approved = online_revisions(previous, files)
    except ValueError as exc:
        message = f"Migration requires maintenance: {exc}"
        if not args.github:
            parser.exit(1, message + "\n")
        # A filename may contain a newline or an Actions escape sequence.
        escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print("::warning::" + escaped)
        return
    if approved:
        print("Eligible for automatic migration:", ", ".join(map(repr, approved)))
    else:
        print("No migration changes.")


if __name__ == "__main__":
    main()
