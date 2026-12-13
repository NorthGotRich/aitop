"""agenttop command line."""
from __future__ import annotations

import argparse
import curses
import os
import shutil
import sys
from pathlib import Path


def parse(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="agenttop", description="Terminal system, AI agent and token burn monitor for macOS")
    p.add_argument("--offline", action="store_true", help="never contact cloud agent providers")
    p.add_argument("--tokenwatch", metavar="PATH", type=Path, help="absolute path to a trusted tokenwatch.py")
    p.add_argument("--once", action="store_true", help="print one plain-text screen and exit")
    args = p.parse_args(argv)
    if args.tokenwatch is not None and not args.tokenwatch.is_absolute():
        p.error("--tokenwatch must be an absolute path")
    return args


def main(argv=None) -> int:
    args = parse(argv)
    from .ui import Monitor, once, run

    mon = Monitor(offline=args.offline, tokenwatch=args.tokenwatch)
    mon.start()
    try:
        if args.once or not (sys.stdin.isatty() and sys.stdout.isatty()):
            size = shutil.get_terminal_size((120, 40))
            print(once(mon, size.columns, size.lines - 1))
        else:
            # macOS curses sends only the low byte of repeated wide glyphs
            # with Ghostty's REP capability. Its stock xterm entry omits REP.
            term = os.environ.get("TERM")
            if sys.platform == "darwin" and term == "xterm-ghostty":
                os.environ["TERM"] = "xterm-256color"
            try:
                curses.wrapper(run, mon)
            finally:
                if term == "xterm-ghostty":
                    os.environ["TERM"] = term
    except KeyboardInterrupt:
        pass
    finally:
        mon.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
