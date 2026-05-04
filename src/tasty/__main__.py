"""``python -m tasty`` entry point — defers to the same dispatcher as the
``tasty`` console-script. Useful when the script isn't on PATH (e.g. inside
an editable install run from a fresh shell).
"""

from tasty.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
