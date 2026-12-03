"""Opt-in proof for a single functional sample. Never imported by Forge CLI."""

from dataclasses import dataclass
from pathlib import Path
from subprocess import SubprocessError

from verify_k81 import CANDIDATE, FINDING, SOURCE, digest, observe, supports

DELTA = "1460492de67cc203dd9a866cace19e7131eb272b270a8585cc60df24f24b2f54"
DESCRIPTION = "1a3b0d9945b46d1c387595951a0b79f10ffecff7ca7bcf47478f113f94500058"


@dataclass(frozen=True)
class FishTrial:
    click_repo: str
    fish: str
    candidate: str
    receipt: dict | None

    def proves(self, finding, diff_text, raw_verdict):
        # A conflict or an unexpected model response is not an acceptance.
        if raw_verdict != "UNCERTAIN":
            return False
        if (
            self.candidate != CANDIDATE
            or finding.id != f"l1-expert-{FINDING}"
            or finding.fingerprint != FINDING
            or finding.source != "L1"
            or finding.file != SOURCE
            or finding.line_range != [183, 183]
            or digest(finding.description.encode()) != DESCRIPTION
            or diff_text is None
            or digest(diff_text.encode()) != DELTA
            or type(self.receipt) is not dict
        ):
            return False
        try:
            current = observe(
                str(Path(self.click_repo).resolve(strict=True)),
                str(Path(self.fish).resolve(strict=True)),
            )
        except (OSError, ValueError, RuntimeError, SubprocessError):
            return False
        return supports(self.receipt, current)
