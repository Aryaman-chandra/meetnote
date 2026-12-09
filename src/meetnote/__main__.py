"""Allow running `python -m meetnote ...`."""

from meetnote.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
