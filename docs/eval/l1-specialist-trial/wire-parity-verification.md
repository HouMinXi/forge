# Verify saved wire parity evidence

From the repository root, run the receiver in a fresh output directory,
then run the reader there (or on a copy of a saved run):

```sh
PYTHONPATH=src python3 -B docs/eval/l1-specialist-trial/wire_parity.py --output ./parity-run
PYTHONPATH=src python3 -B docs/eval/l1-specialist-trial/verify_wire_parity.py ./parity-run
PYTHONPATH=src python3 -B -m unittest discover -s docs/eval/l1-specialist-trial -v
```

The reader opens no sockets and does not change the artifacts. It
compares the saved plan with the pinned fixture, checks capture files
and slot order, reruns the parity comparator on the saved bytes, and
reconciles the resulting verdict with the terminal report.

- Exit 0: evidence is consistent and the local controls passed.
- Exit 2: evidence is consistent, but the batch did not pass.
- Exit 1: evidence is missing or inconsistent.

An interrupted batch can have all eight captures for a control and
still exit 2. The reader checks consistency with the reporter's
recorded interruption; saved request bodies cannot prove that the
sender completed or establish authentic provenance on their own.
This does not qualify a live provider or a formal blind run.
