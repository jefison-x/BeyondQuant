#!/usr/bin/env python3
"""Generate a parse-only rc4 Product overlay without changing BYQ source.

Requires PyYAML. The output is a disposable diagnostic file, never a Product
profile or an authorization to deploy it.
"""

import argparse
import json
import os
from pathlib import Path
import yaml


def personas(value):
    if isinstance(value, dict):
        if "persona" in value:
            yield value["persona"]
        for item in value.values():
            yield from personas(item)
    elif isinstance(value, list):
        for item in value:
            yield from personas(item)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    temp_root = Path("/tmp").resolve(strict=True)
    output_parent = args.output.parent.resolve(strict=True)
    if not args.output.is_absolute() or not (output_parent == temp_root or temp_root in output_parent.parents):
        raise ValueError("output must be inside /tmp")
    if args.output.exists() or args.output.is_symlink() or args.output.resolve() == args.source.resolve():
        raise ValueError("output must be a new disposable file distinct from source")
    source = args.source.read_text()
    lines = source.splitlines()
    if not (lines[523].startswith('        persona: "') and lines[555].endswith('"')):
        raise ValueError("expected Product persona block is missing")
    original = list(personas(yaml.load(source, Loader=yaml.BaseLoader)))
    if len(original) != 6:
        raise ValueError("expected six personas")
    rewritten = lines[:523] + ["        persona: " + json.dumps(original[0], ensure_ascii=False)] + lines[556:]
    output = "\n".join(rewritten) + "\n"
    if list(personas(yaml.load(output, Loader=yaml.BaseLoader))) != original:
        raise ValueError("persona content changed")
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(output)
    print("six persona strings preserved")


if __name__ == "__main__":
    main()
