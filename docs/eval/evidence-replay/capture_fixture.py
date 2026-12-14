# SPDX-License-Identifier: Apache-2.0
"""Start the offline fixture with an empty bytecode cache before importing Forge."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory


def main():
    if any(
        name == "code_forge"
        or name.startswith("code_forge.")
        or name in {"_capture_fixture_host", "tests.test_writer_schema_raw_retention"}
        for name in sys.modules
    ):
        raise RuntimeError("producer modules already imported; use a fresh Python process")

    # Redirect cache *reads* as well as disabling writes. -B on its own still
    # allows CPython to load a cache from an earlier run.
    old_prefix, old_write_flag = sys.pycache_prefix, sys.dont_write_bytecode
    with TemporaryDirectory(prefix="forge-fixture-bytecode-") as empty_cache:
        sys.pycache_prefix = empty_cache
        sys.dont_write_bytecode = True
        try:
            from _capture_fixture_host import capture_pair

            capture_pair(Path(sys.argv[1]))
        finally:
            sys.pycache_prefix = old_prefix
            sys.dont_write_bytecode = old_write_flag


if __name__ == "__main__":
    main()
