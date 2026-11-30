#!/usr/bin/env python3
"""A stand-in for an MCP server that leaves a browser behind (tests of harness/mcp_processes.py).

`fake_mcp.py <pid file> [--browser-child]`: ignores SIGTERM and starts a "browser"
(`sh -c "trap '' TERM; exec sleep 600"`) in a session of its own, so a signal to the server's
process group does not reach it, as Playwright starts its browser. With `--browser-child` the
browser first starts one child with an emptied environment. Appends one `<role> <pid>` line per
process to the pid file (`server`, `browser`, and `child` once the browser has started it), then
prints `ready` on stdout and sleeps.

It does not react to its stdin closing: only SIGKILL ends it before its 10 minutes are up, so a
test that finds it gone knows that the harness stopped it.
"""

import os
import signal
import subprocess
import sys
import time

LIFETIME_S = 600


def main() -> int:
    pid_file = sys.argv[1]
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = f'env -i sleep {LIFETIME_S} & echo "child $!" >> "$1"; ' if "--browser-child" in sys.argv[2:] else ""
    browser = subprocess.Popen(
        ["sh", "-c", f"trap '' TERM; {child}exec sleep {LIFETIME_S}", "sh", pid_file],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    with open(pid_file, "a") as out:
        out.write(f"server {os.getpid()}\nbrowser {browser.pid}\n")
    print("ready", flush=True)
    time.sleep(LIFETIME_S)
    return 0


if __name__ == "__main__":
    sys.exit(main())
