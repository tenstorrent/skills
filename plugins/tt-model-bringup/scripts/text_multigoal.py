#!/usr/bin/env python3
"""Launch the existing text bring-up stages through multigoal."""

import pathlib
import subprocess
import sys


def main() -> int:
    scripts = pathlib.Path(__file__).resolve().parent
    prompt_dir = scripts.parent / "prompts" / "model_bringup_text"
    prompts = sorted(prompt_dir.glob("[0-9][0-9]-*.txt"))
    if not prompts:
        print(f"No text bring-up prompts found in {prompt_dir}", file=sys.stderr)
        return 2

    return subprocess.call([sys.executable, str(scripts / "multigoal"), *map(str, prompts), *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main())
