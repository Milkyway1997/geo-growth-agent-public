"""Check the index or a named revision for files that do not belong in shared history."""

import os
import re
import subprocess
import sys
from pathlib import Path

BLOCKED_PATH = re.compile(
    r"(^|/)(\.env(?!\.example$)|runtime/(?![^/]+\.py$)|secrets/|backups/|profiles/|docs/evidence/|"
    r"storage_state[^/]*\.json|\.claude/|node_modules/|\.venv/|\.DS_Store)"
    r"|\.(?:pem|key|dump|db|sqlite3?|har|log|zip|tar|gz|mp4|xlsx?|pdf|docx?)$",
    re.IGNORECASE,
)
BLOCKED_VALUE = re.compile(
    r"-----BEGIN (?:OPENSSH |EC |RSA )?PRIVATE KEY-----"
    r"|(?:sk-(?:proj-)?|gh[pousr]_|github_pat_)[A-Za-z0-9_-]{24,}"
    r"|(?:^|\n)\s*(?:[A-Z_]+_API_KEY|GEO_API_TOKEN|PG_PASSWORD)[ \t]*=[ \t]*[^#\s]+"
    r"|/(?:Users|home)/[^/ \n]+/"
)


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args])


def main(ref: str | None) -> int:
    os.chdir(Path(__file__).resolve().parents[1])
    listing = git("ls-tree", "-rz", ref) if ref else git("ls-files", "-sz")
    failures = []
    names = []
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        details, path = entry.split(b"\t", 1)
        parts = details.split()
        name = path.decode()
        oid = parts[2] if ref else parts[1]
        if parts[0] not in (b"100644", b"100755") or BLOCKED_PATH.search(name):
            failures.append(name)
        else:
            names.append((name, oid))
    # Constant process count even when checking the full tree.
    proc = subprocess.Popen(
        ["git", "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    assert proc.stdin and proc.stdout
    with proc, proc.stdin, proc.stdout:
        for name, oid in names:
            proc.stdin.write(oid + b"\n")
            proc.stdin.flush()
            size = int(proc.stdout.readline().split()[-1])
            data = proc.stdout.read(size)
            proc.stdout.read(1)
            if b"\0" in data or BLOCKED_VALUE.search(data.decode(errors="replace")):
                failures.append(name)
    if proc.returncode:
        raise SystemExit("Git object read failed")
    for name in failures:
        print("Review before sharing", name)
    if not failures:
        print(f"Checked {len(names)} tracked files. Review business content manually.")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else None))
