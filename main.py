"""Sandbox entrypoint: copy the bind receipt to the output directory.

Runs offline with no secrets. In the make.fun sandbox the receipt lives
at /bot/PREDICTED.json and must land byte-identical at
/output/PREDICTED.json. Locally (no /bot) it falls back to copying
./PREDICTED.json into ./output/PREDICTED.json so the same code path can
be exercised on a developer machine.
"""

import hashlib
import shutil
import sys
from pathlib import Path


def pick_paths() -> tuple[Path, Path]:
    sandbox_source = Path("/bot/PREDICTED.json")
    if Path("/bot").is_dir():
        # Inside the sandbox: never fall back to a local file, so a
        # missing receipt fails loudly instead of copying the wrong one.
        return sandbox_source, Path("/output/PREDICTED.json")
    here = Path(__file__).resolve().parent
    return here / "PREDICTED.json", here / "output" / "PREDICTED.json"


def main() -> int:
    source, target = pick_paths()
    if not source.is_file():
        print(f"missing bind receipt: {source}", file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    source_bytes = source.read_bytes()
    if source_bytes != target.read_bytes():
        print("copied receipt differs from source", file=sys.stderr)
        return 1
    digest = hashlib.sha256(source_bytes).hexdigest()[:12]
    print(f"copied {source} -> {target} ({len(source_bytes)} bytes, sha256:{digest})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
