#!/usr/bin/env python3
"""Guard Renovate's review bypass: bot PRs may only change approved dependency pins.

Renovate now automerges patch and minor updates for both stateless and stateful
services. Major updates remain manual.
Humans are not constrained here; their PRs still need a green CI run and a merge
through the protected branch rules.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys


KIRO_PIN = "infrastructure/kiro-vm/release.json"


def kiro_version_only(base, head):
    return (isinstance(base, dict) and isinstance(head, dict)
            and set(base) == set(head) == {"version", "installer_version", "installer_sha256"}
            and all(base[k] == head[k] for k in base if k != "version")
            and all(isinstance(p["version"], str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,7})(?:\.(?:0|[1-9][0-9]{0,7})){2}", p["version"])
                    for p in (base, head))
            and tuple(map(int, base["version"].split("."))) < tuple(map(int, head["version"].split("."))))


NATIVE_RUNTIME_FILES = frozenset(
    {
        "infrastructure/dev-agent/release.json",
        "infrastructure/dev-agent/runtime/openchamber/package.json",
        "infrastructure/dev-agent/runtime/openchamber/package-lock.json",
    }
)


def is_renovate_bot(author: str) -> bool:
    name = (author or "").lower()
    return name.endswith("[bot]") and "renovate" in name


def evaluate(author: str, labels, changed_files, *, kiro_base=None, kiro_head=None):
    """Return a failure reason, or None when the PR may merge."""
    if not is_renovate_bot(author):
        return None

    files = {path.strip() for path in changed_files if path.strip()}
    if files == {KIRO_PIN}:
        if kiro_version_only(kiro_base, kiro_head):
            return None
        return "A Kiro bot PR may only raise the reviewed release version"
    if files == {"versions.env"}:
        return None
    if (
        files
        and files <= NATIVE_RUNTIME_FILES
        and "infrastructure/dev-agent/release.json" in files
    ):
        return None
    return "Renovate PR changes files other than versions.env or native runtime pins"


def split_values(raw: str):
    return [part for part in raw.replace("\n", ",").split(",") if part.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--author", required=True)
    parser.add_argument("--labels", default="")
    parser.add_argument("--changed-files", default="")
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--head-sha", default="")
    args = parser.parse_args(argv)

    files = split_values(args.changed_files)
    kiro = {}
    if is_renovate_bot(args.author) and {p.strip() for p in files} == {KIRO_PIN}:
        for key, sha in (("kiro_base", args.base_sha), ("kiro_head", args.head_sha)):
            if not re.fullmatch(r"[a-f0-9]{40}", sha):
                parser.error("Kiro bot updates need verified base and head commit IDs")
            raw = subprocess.check_output(["git", "show", f"{sha}:{KIRO_PIN}"])
            kiro[key] = json.loads(raw)
    reason = evaluate(args.author, split_values(args.labels), files, **kiro)
    if reason:
        print(f"automerge policy: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
