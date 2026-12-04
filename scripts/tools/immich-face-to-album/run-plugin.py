#!/usr/bin/env python3
"""Run the face-to-album CLI without placing its API key in OS argv."""

import os
import runpy
import sys
from pathlib import Path


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("usage: run-plugin.py PLUGIN_SCRIPT [PLUGIN_ARGS ...]")

    api_key = os.environ.pop("IMMICH_FACE_TO_ALBUM_API_KEY", "")
    if not api_key:
        raise SystemExit("IMMICH_FACE_TO_ALBUM_API_KEY must be set")

    plugin = Path(sys.argv[1]).resolve(strict=True)
    forwarded_args = sys.argv[2:]

    # Match direct `python /path/to/__main__.py` import and argv semantics. This
    # assignment changes Python objects, not the kernel-managed command line.
    sys.path[0] = str(plugin.parent)
    sys.argv = [str(plugin), "--key", api_key, *forwarded_args]
    runpy.run_path(str(plugin), run_name="__main__")


if __name__ == "__main__":
    main()
