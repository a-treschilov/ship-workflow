"""Keep a controller process-group identity alive until its guard finishes cleanup."""

import os
import signal
import sys


def run(lifetime, ready):
    if os.getpgrp() != os.getppid():
        raise ValueError("Invalid supervisor anchor process group")
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    os.write(ready, b"1")
    os.close(ready)
    try:
        while os.read(lifetime, 1024):
            pass
    finally:
        os.close(lifetime)


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] != "anchor":
        raise SystemExit("Invalid supervisor anchor action")
    run(int(sys.argv[2]), int(sys.argv[3]))
