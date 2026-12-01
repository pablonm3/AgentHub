#!/usr/bin/env python3
"""A stand-in for a project service (a tunnel) in the tests: `fake_service.py <marker> [<broken>]`.

It is "up" while the marker file exists: the file is written at start and removed when the process
gets SIGTERM, so `test -f <marker>` is the service's check. With the `<broken>` file present it
prints a line and exits 1 instead, as a tunnel does when its server cannot be reached.
"""

import os
import signal
import sys
import time
from pathlib import Path

marker = Path(sys.argv[1])
broken = Path(sys.argv[2]) if len(sys.argv) > 2 else None
if broken is not None and broken.exists():
    print("connect to host dev-server port 22: Connection refused", flush=True)
    sys.exit(1)


def stop(signum, frame):
    marker.unlink(missing_ok=True)
    sys.exit(0)


signal.signal(signal.SIGTERM, stop)
marker.write_text(str(os.getpid()))
while True:
    time.sleep(0.05)
