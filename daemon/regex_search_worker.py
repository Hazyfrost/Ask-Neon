"""Matches one regular expression against files, in a process of its own.

Remote callers choose the pattern, and Python's ``re`` can neither be
interrupted nor releases the GIL while it backtracks. Running it here lets the
daemon give up on a hostile pattern without freezing its other threads.

Reads a JSON request on stdin and writes the hits as JSON on stdout. Started
with ``python -I``, so it must only import the standard library.
"""

import json
import re
import sys


def main() -> None:
    request = json.loads(sys.stdin.buffer.read())
    pattern = re.compile(request["pattern"])
    cap = int(request["cap"])
    hits = []
    for rel, path in request["files"]:
        try:
            with open(path, "rb") as handle:
                raw = handle.read()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        for number, line in enumerate(raw.decode("utf-8", errors="ignore").splitlines(), start=1):
            if pattern.search(line):
                hits.append([rel, number, line[:200]])
                if len(hits) > cap:
                    break
        if len(hits) > cap:
            break
    sys.stdout.buffer.write(json.dumps(hits).encode("ascii"))


if __name__ == "__main__":
    main()
