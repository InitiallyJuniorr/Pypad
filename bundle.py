#!/usr/bin/env python3
"""Bake a folder of your own Python modules (and data files) into pypad.html.

    python3 bundle.py my_modules/                    # updates pypad.html in place
    python3 bundle.py my_modules/ -o class7.html     # writes a separate copy
    python3 bundle.py --clear                        # removes the bundled files

Every file in the folder is added under its relative path, so kids can
`import tools` (tools.py, or tools/__init__.py) and open("words.txt").
Running it again replaces the previous bundle instead of adding to it.
Libraries from PyPI go in the "packages" list inside pypad.html instead.
Standard library only; works with Python 3.8+.
"""
import argparse
import base64
import json
import pathlib
import re
import sys

BEGIN = "<!-- PYPAD:BUNDLE:BEGIN -->"
END = "<!-- PYPAD:BUNDLE:END -->"
SKIP_DIRS = {"__pycache__", ".git", ".venv", "venv", "env", "node_modules", ".mypy_cache"}
SKIP_SUFFIXES = {".pyc", ".pyo"}
WARN_BYTES = 5 * 1024 * 1024


def collect(folder: pathlib.Path) -> dict:
    files = {}
    for path in sorted(folder.rglob("*")):
        rel_parts = path.relative_to(folder).parts
        if path.is_dir() or path.suffix in SKIP_SUFFIXES:
            continue
        if any(part in SKIP_DIRS or part.startswith(".") for part in rel_parts):
            continue
        rel = "/".join(rel_parts)
        if rel == "main.py":
            print("  skipping main.py: that name is reserved for the kids' own code", file=sys.stderr)
            continue
        data = path.read_bytes()
        try:
            files[rel] = data.decode("utf-8")
        except UnicodeDecodeError:  # images, sounds, ...: stored as base64
            files[rel] = {"base64": base64.b64encode(data).decode("ascii")}
    return files


def render(files: dict) -> str:
    if not files:
        return f"{BEGIN}\n{END}"
    payload = json.dumps({"files": files}, ensure_ascii=False, indent=1)
    # "<" can only appear inside JSON strings, where the escape \u003c means the same
    # character to JSON.parse, so a "</script>" or "<!--" in a file can't break the page.
    payload = payload.replace("<", "\\u003c")
    return (f'{BEGIN}\n<script type="application/json" id="pypad-bundle">\n'
            f"{payload}\n</script>\n{END}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", nargs="?", type=pathlib.Path, help="folder of .py / data files to bundle")
    parser.add_argument("--html", type=pathlib.Path, default=pathlib.Path(__file__).with_name("pypad.html"),
                        help="PyPad file to read (default: pypad.html next to this script)")
    parser.add_argument("-o", "--output", type=pathlib.Path, help="where to write (default: overwrite --html)")
    parser.add_argument("--clear", action="store_true", help="remove all bundled files")
    args = parser.parse_args()

    if not args.clear and (args.folder is None or not args.folder.is_dir()):
        parser.error("give a folder to bundle (or --clear)")
    html = args.html.read_text(encoding="utf-8")
    region = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END), re.S)
    if len(region.findall(html)) != 1:
        print(f"error: {args.html} needs exactly one {BEGIN} ... {END} section", file=sys.stderr)
        return 1

    files = {} if args.clear else collect(args.folder)
    new_html = region.sub(lambda _: render(files), html)
    output = args.output or args.html
    output.write_text(new_html, encoding="utf-8")

    if args.clear:
        print(f"Removed bundled files from {output}")
        return 0
    size = sum(len(c) if isinstance(c, str) else len(c["base64"]) for c in files.values())
    print(f"Bundled {len(files)} file(s) ({size / 1024:.0f} KB) into {output}:")
    for rel in files:
        if rel.endswith("/__init__.py"):
            hint = f"import {rel[:-len('/__init__.py')].replace('/', '.')}"
        elif rel.endswith(".py"):
            hint = f"import {rel[:-3].replace('/', '.')}"
        else:
            hint = f'open("{rel}")'
        print(f"  {rel:<32} {hint}")
    if size > WARN_BYTES:
        print("warning: that's a big bundle; the page may load slowly", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
