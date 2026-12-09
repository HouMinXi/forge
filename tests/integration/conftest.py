# SPDX-License-Identifier: Apache-2.0

# Native route diagnostics require explicitly admitted local interpreters.
# Their fixture projects are collected by the native drivers, not host pytest.
# Explicitly naming the diagnostic file still permits a local run.
collect_ignore = ["fixtures", "test_mutation_native_exec.py"]
