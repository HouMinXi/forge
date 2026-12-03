"""Fixed functional case. No Forge configuration, model calls or network."""

import argparse
import copy
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile

BASE = "c69643b60cf971cd5d8e5d3902632807ceab9b8f"
CANDIDATE = "19fd4d6e18bc9fce451f92f422696b11169faa57"
FIXED = "c3535905c77a29afc84861b29d3ad366ce5451bd"
SOURCE = "src/click/shell_completion.py"
INPUT = "forge574_probe r"
FINDING = "94a4755edc09b004"
ROWS = "read\tRead the fixture\nrun\tRun the fixture\n"
PROBE = """#!/usr/bin/python3
import click
@click.group()
def main(): pass
@main.command(help="Run the fixture")
def run(): pass
@main.command(help="Read the fixture")
def read(): pass
main()
"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def git(repo, *args):
    return subprocess.check_output(
        ["git", "--no-replace-objects", "--no-lazy-fetch", "-C", repo, *args],
        timeout=20,
    )


def run_case(repo, fish, root, role, revision):
    tree = root / role
    tree.mkdir()
    archive = git(repo, "archive", "--format=tar", revision, "src/click")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(tree, filter="data")
    source = (tree / SOURCE).read_bytes()
    if source != git(repo, "show", f"{revision}:{SOURCE}"):
        raise ValueError("extracted target differs from pinned Git blob")
    env = {
        "PATH": str(root / "bin") + ":/usr/bin:/bin",
        "HOME": str(root / "home"),
        "XDG_CONFIG_HOME": str(root / "home"),
        "LC_ALL": "C.UTF-8",
        "PYTHONPATH": str(tree / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    probe = str(root / "bin" / "forge574_probe")
    proc = subprocess.run(
        [probe],
        cwd=root,
        env={**env, "_FORGE574_PROBE_COMPLETE": "fish_source"},
        capture_output=True,
        timeout=15,
        check=True,
    )
    if proc.stderr or not proc.stdout:
        raise ValueError("completion script generation did not complete cleanly")
    script = f"K81-{role}.fish"
    (root / script).write_bytes(proc.stdout)
    proc2 = subprocess.run(
        [fish, "--no-config", "-c", f'source {script}; complete -C "{INPUT}"'],
        cwd=root,
        env=env,
        capture_output=True,
        timeout=15,
    )
    return {
        "revision": revision,
        "source_sha256": digest(source),
        "generated_script_sha256": digest(proc.stdout),
        "exit": proc2.returncode,
        "stdout": proc2.stdout.decode(),
        "stderr": proc2.stderr.decode(),
        "stdout_sha256": digest(proc2.stdout),
        "stderr_sha256": digest(proc2.stderr),
    }


def observe(repo, fish):
    if git(repo, "rev-parse", f"{CANDIDATE}^1").decode().strip() != BASE:
        raise ValueError("base is not the candidate's first parent")
    src = git(repo, "show", f"{CANDIDATE}:{SOURCE}").splitlines()
    if b"string split " not in src[182]:
        raise ValueError("finding anchor is not present in the candidate")
    with tempfile.TemporaryDirectory(prefix="k81-fish-") as d:
        root = Path(d)
        (root / "bin").mkdir()
        (root / "home").mkdir()
        probe = root / "bin" / "forge574_probe"
        probe.write_text(PROBE)
        probe.chmod(0o700)
        version = (
            subprocess.check_output(
                [fish, "--version"],
                cwd=root,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(root / "home"),
                    "LC_ALL": "C.UTF-8",
                },
                timeout=5,
            )
            .decode()
            .strip()
        )
        if version != "fish, version 4.9.3":
            raise ValueError(f"unqualified version: {version}")
        return {
            "schema": "forge574-k81-v1",
            "finding": FINDING,
            "source": SOURCE,
            "line": 183,
            "input": INPUT,
            "fixture_sha256": digest(PROBE.encode()),
            "fish": version,
            "fish_binary_sha256": digest(Path(fish).read_bytes()),
            "base": run_case(repo, fish, root, "base", BASE),
            "candidate": run_case(repo, fish, root, "candidate", CANDIDATE),
            "fixed": run_case(repo, fish, root, "fixed", FIXED),
        }


def supports(receipt, observed):
    if type(receipt) is not dict:
        return False
    # Python's container equality treats false and 0 (and 0.0 and 0) as equal.
    # A matching JSON receipt must preserve both the values and their types.
    if json.dumps(receipt, sort_keys=True) != json.dumps(observed, sort_keys=True):
        return False
    if any(observed[role]["exit"] != 0 for role in ("base", "candidate", "fixed")):
        return False
    base, candidate, fixed = (observed[k] for k in ("base", "candidate", "fixed"))
    return (
        base["stdout"] == fixed["stdout"] == ROWS
        and base["stderr"] == fixed["stderr"] == ""
        and candidate["stdout"] == ""
        and "string split: missing argument\n" in candidate["stderr"]
        and "fish: Unknown command: plain\n" in candidate["stderr"]
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--click-repo", required=True)
    p.add_argument("--fish", required=True)
    p.add_argument("--receipt", required=True)
    p.add_argument("--capture", action="store_true")
    args = p.parse_args()
    observed = observe(
        str(Path(args.click_repo).resolve(strict=True)),
        str(Path(args.fish).resolve(strict=True)),
    )
    receipt = Path(args.receipt)
    if args.capture:
        if not supports(observed, observed):
            raise SystemExit("observed behavior does not match the fixed case")
        with receipt.open("x", encoding="utf-8") as out:
            json.dump(observed, out, indent=2, ensure_ascii=False)
            out.write("\n")
    supplied = json.loads(receipt.read_bytes())
    if not supports(supplied, observed):
        raise SystemExit("receipt does not match independently reproduced behavior")
    controls = {"missing": None}
    for name in (
        "wrong-finding",
        "wrong-candidate",
        "unrelated-pass",
        "altered-output",
    ):
        controls[name] = copy.deepcopy(supplied)
    controls["wrong-finding"]["finding"] = "fb756ffe6f47f23f"
    controls["wrong-candidate"]["candidate"]["revision"] = BASE
    controls["unrelated-pass"]["candidate"] = dict(supplied["base"], revision=CANDIDATE)
    controls["altered-output"]["candidate"]["stderr"] = ""
    for name, variant in controls.items():
        if supports(variant, observed):
            raise SystemExit(f"negative control wrongly accepted: {name}")
    print(
        "Supports K81 only: 2 / 0 / 2; missing, wrong finding, wrong candidate, "
        "unrelated pass and altered output rejected."
    )


if __name__ == "__main__":
    main()
