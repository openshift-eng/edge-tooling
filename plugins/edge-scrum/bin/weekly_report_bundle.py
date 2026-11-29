#!/usr/bin/env python3
"""The script bundle chai-bot loads into its code sandbox for the weekly-report skill.

The sandbox has no network, so the scripts reach it as a stored result: chai-bot fetches
``plugins/edge-scrum/bundle/weekly-report.json`` with ``fetch_web_content`` and loads it
with ``load_result_ids``. The bundle is ``{"files": {name: source}}`` for every
``bin/*.py``. The skill names the bundle's SHA-256 (:func:`digest`); the sandbox computes
it from the files it received and runs nothing when the two differ.

Usage: ``weekly_report_bundle.py`` checks that the bundle and the skill's SHA-256 match
``bin/`` (exit 1 if not); ``weekly_report_bundle.py --write`` rewrites both.
"""

import argparse
import hashlib
import json
import os
import re
import sys

BIN = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(BIN)
BUNDLE = os.path.join(PLUGIN, "bundle", "weekly-report.json")
SKILL = os.path.join(PLUGIN, "chai", "weekly-report", "SKILL.md")
SKILL_LINE = re.compile(r'^BUNDLE_SHA256 = "([0-9a-f]*)"$', re.M)


def bundle_files(bin_dir=BIN):
    """Every ``*.py`` directly in ``bin_dir`` (not the tests), by file name."""
    files = {}
    for name in sorted(os.listdir(bin_dir)):
        path = os.path.join(bin_dir, name)
        if name.endswith(".py") and os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                files[name] = fh.read()
    return files


def digest(files):
    """The bundle's SHA-256: of the JSON ``{name: SHA-256 of the file's UTF-8 text}``,
    keys sorted, no spaces. The sandbox computes the same from what it loaded, so a
    re-serialized bundle (another JSON layout) still matches."""
    manifest = {name: hashlib.sha256(text.encode("utf-8")).hexdigest() for name, text in files.items()}
    return hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def render(files):
    return json.dumps({"files": files}, indent=1, sort_keys=True) + "\n"


def skill_digest(text):
    m = SKILL_LINE.search(text)
    return m.group(1) if m else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--write", action="store_true", help="rewrite the bundle and the skill's SHA-256")
    args = parser.parse_args(argv)
    files = bundle_files()
    want, sha = render(files), digest(files)
    with open(SKILL, encoding="utf-8") as fh:
        skill = fh.read()
    if skill_digest(skill) is None:
        print(f"{SKILL}: no line BUNDLE_SHA256 = \"...\"", file=sys.stderr)
        return 1
    if args.write:
        os.makedirs(os.path.dirname(BUNDLE), exist_ok=True)
        with open(BUNDLE, "w", encoding="utf-8") as fh:
            fh.write(want)
        with open(SKILL, "w", encoding="utf-8") as fh:
            fh.write(SKILL_LINE.sub(f'BUNDLE_SHA256 = "{sha}"', skill, count=1))
        print(sha)
        return 0
    have = None
    if os.path.exists(BUNDLE):
        with open(BUNDLE, encoding="utf-8") as fh:
            have = fh.read()
    stale = [what for what, ok in (("bundle", have == want), ("skill SHA-256", skill_digest(skill) == sha)) if not ok]
    if stale:
        print(f"out of date: {', '.join(stale)}; run {os.path.basename(__file__)} --write", file=sys.stderr)
        return 1
    print(sha)
    return 0


if __name__ == "__main__":
    sys.exit(main())
