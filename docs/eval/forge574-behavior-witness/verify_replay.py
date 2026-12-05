"""Exercise the exact documented CLI with this interpreter and a wrong patch."""

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def replay_in(root):
    # Only this script and fixture files from the reviewed packet are copied.
    return subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-B", str(root / "replay.py")],
        capture_output=True,
        check=False,
        timeout=10,
    )


def main():
    expected = (ROOT / "results.json").read_bytes()
    result = replay_in(ROOT)
    if result.returncode != 0 or result.stdout != expected:
        raise SystemExit(f"positive replay did not match: {result.stderr.decode()}")

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for name in ("replay.py", "manifest.json"):
            shutil.copyfile(ROOT / name, root / name)
        shutil.copytree(ROOT / "cases", root / "cases")
        other_diff = (root / "cases" / "W28" / "candidate.diff.json").read_bytes()
        (root / "cases" / "K43" / "candidate.diff.json").write_bytes(other_diff)
        manifest = root / "manifest.json"
        data = json.loads(manifest.read_bytes())
        data["K43"]["files"]["candidate.diff"] = hashlib.sha256(
            "".join(json.loads(other_diff)).encode()
        ).hexdigest()
        manifest.write_text(json.dumps(data), encoding="utf-8")
        result = replay_in(root)
        diagnostic = b"archived patch does not produce pinned candidate: K43"
        if result.returncode != 1 or result.stdout or result.stderr.strip() != diagnostic:
            raise SystemExit("wrong patch with matching digest was not rejected as a mismatch")
    print(f"Python {sys.version.split()[0]}: exact replay and wrong-patch rejection verified")


if __name__ == "__main__":
    main()
