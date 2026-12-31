#!/usr/bin/env python3
"""Waits for an upload, and prints the backup's status. Usage: wait-for-backup [SECONDS]

The server's health leaves the backup out, so that failing storage never stops the library.
"""

import subprocess
import sys
import time

COMMAND = "lazar-library"
NOTHING_YET = "Last upload: none yet"


def main(seconds: float) -> int:
    give_up = time.monotonic() + seconds
    said = ""
    while (left := give_up - time.monotonic()) > 0:
        try:
            asked = subprocess.run(  # noqa: S603  # The command beside this one, with fixed arguments.
                [COMMAND, "backup", "status"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
                timeout=left,
            )
        except subprocess.TimeoutExpired:
            # Storage that never answers holds one question for longer than the whole wait.
            said = said or "`lazar-library backup status` did not answer."
            break
        said = asked.stdout.strip()
        if asked.returncode == 0 and NOTHING_YET not in said:
            print(said)
            return 0
        time.sleep(min(1.0, max(0.0, give_up - time.monotonic())))
    print(f"The backup is not uploading, after {seconds:g} seconds.\n{said}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(float(sys.argv[1]) if len(sys.argv) > 1 else 120.0))
