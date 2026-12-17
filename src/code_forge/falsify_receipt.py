# SPDX-License-Identifier: Apache-2.0
"""Legacy structural receipt checks for findings that assert library behaviour.

These helpers recognise claims and receipt-shaped fields; they do not attest
that execution occurred. RealFalsifier makes the provenance decision at the
LLM boundary and does not accept model-authored receipts as host evidence.

The falsifier is a single LLM call. Steps 6 and 9 of its protocol --
"verify against ground truth" and "does this symbol actually exist" --
are prose instructions to a model with no way to check either, and the
reviewer and falsifier share a backend family, so the check is not
independent: it is the same model class asked whether it agrees with
itself.

Measured cost of that (2026-09-02, ashare-lab R21): a finding claiming
"numpy>=1.20 registers np.bool_ in the numbers ABCs" was stamped
CONFIRMED after 4287 seconds. One line refutes it, on two numpy versions:

    >>> isinstance(numpy.bool_(True), numbers.Real)
    False

This module does not try to make the model more accurate. It makes the
ABSENCE of evidence visible: a finding whose truth turns on how a library
actually behaves needs independent evidence. A command/output pair supplied
by the model only satisfies the legacy shape check below, not provenance.
Without host-verified evidence, RealFalsifier routes it to UNCERTAIN.

Deliberately narrow. Only claims about external library or API behaviour
need receipts; claims about the diff's own logic are what the reviewer is
for, and demanding receipts for those would downgrade nearly everything
and make the gate useless.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# Common code nouns are not bare package names.
_BARE_BEHAVIOUR_SUBJECT = (
    r"(?<![\w.])(?!this\b|the\b|it\b|_)"
    r"(?!(?:function|method|helper|caller|callee|wrapper|handler|loop|"
    r"branch|guard|check|test|code|line|block|path|call)\b)"
    r"[a-z][a-z0-9_]{2,}\b"
)

# Phrases that mark a claim about how some library or runtime BEHAVES,
# as opposed to a claim about the code under review. Each is anchored to
# a behavioural verb so that merely naming a library does not trigger it:
# "we call numpy.asarray here" is about the diff, while "numpy returns a
# view" is a claim about numpy.
_BEHAVIOURAL_CLAIM_PATTERNS = (
    # "<lib> >= X.Y does/registers/returns/raises ..."
    # The left operand must be library-shaped, not a number in a comparison.
    r"(?<![\w.])[A-Za-z]\w*(?:\.[A-Za-z_]\w*)*"
    r"\s*[><=]=?\s*[\d.]+\s+\w*\s*(?:does|registers|returns|raises|adds|removes|changes)",
    # "<lib> registers X in ..." / "pandas returns a copy".
    #
    # The subject must look like an EXTERNAL module reference: a dotted
    # path (numpy.bool_, requests.Session) or a bare lowercase package
    # name (aiohttp, httpx, boto3). An allowlist was the wrong shape --
    # it ran to 17 names and still missed every library written after
    # it -- but so is matching any identifier: "this function returns
    # None on the error path" and "_record raises TypeError" are claims
    # about the diff, and demanding receipts for those would downgrade
    # most findings and make the gate useless.
    #
    # Leading underscore excluded (project-internal), and `this|the|it`
    # excluded as subjects for the same reason.
    r"(?<![\w.])(?!this\b|the\b|it\b|_)"
    r"(?:[a-z][\w]*\.[\w.]+|[a-z][a-z0-9_]{2,})"
    r"\b[^.!?\n]{0,60}?"
    r"\b(?:(?P<registration>registers)|is registered|inherits from|implements|"
    r"is a subclass|subclasses|coerces|promotes|deprecates?|deprecating)\b",
    # Unlike "deprecates", "deprecated" can qualify a noun anywhere in
    # a sentence ("the deprecated label"). Require a predicate with an
    # external-looking subject, not merely a nearby adjective.
    # A balanced Markdown code span around the subject is only formatting.
    # Rendering verbs are not bare package subjects in "renders deprecated labels".
    r"(?<![\w.`])(?P<deprecated_ticks>`+)?(?!this\b|the\b|it\b|self\b|cls\b|_)"
    r"(?!(?:(?:render|display|print)(?:s|ed|ing)?|show(?:s|ed|ing|n)?|"
    r"emit(?:s|ted|ting)?|writ(?:e|es|ing|ten)|wrote)"
    r"[ \t]+(?:[a-z]{2,}ly[ \t]+)?deprecated\b)"
    r"(?:[a-z][\w]*\.[\w.]+|[a-z][a-z0-9_]{2,})"
    # Documentation can spell a symbol as a call, within or after its
    # code span. Keep this to one line of shallow call notation.
    r"(?:[ \t]*\([^()\r\n`]{0,60}\))?"
    r"(?(deprecated_ticks)(?P=deprecated_ticks)(?:[ \t]*\([^()\r\n`]{0,60}\))?)"
    # Auxiliary chains matter: "will be deprecated" and "has been
    # deprecated" assert library behavior just as "is deprecated" does.
    r"[ \t]+(?:(?:will|would|can|could|may|might|must|should)[ \t]+)?"
    r"(?:(?:has|have|had|is|are|was|were|be|been|being|not|yet|soon|[a-z]{2,}ly)[ \t]+){0,4}"
    r"deprecated\b",
    # Behavioural verbs that are also common in ordinary logic claims.
    # A dotted subject is enough on its own -- "requests.Session returns
    # a new pool" is unambiguously about a library.
    r"(?<![\w.])[a-z][\w]*\.[\w.]+\b[^.!?\n]{0,60}?"
    r"\b(?:returns|raises|yields|accepts)\b",
    # A BARE package name with those verbs needs a library-shaped object
    # too: an exception/class name (ReadTimeout, ValueError) or one of
    # the copy/view/reference distinctions libraries document. Without
    # that, "the loop returns early" and "httpx raises ReadTimeout" are
    # the same shape to a regex.
    #
    _BARE_BEHAVIOUR_SUBJECT + r"[^.!?\n]{0,40}?\b(?:returns|raises|yields)\b\s+"
    r"(?:a |an |the )?"
    r"(?!(?:True|False|None)\b)"
    r"(?:[A-Z]\w*(?:Error|Exception|Timeout|Warning)?|"
    r"cop(?:y|ies)|view|reference|generator|coroutine|iterator)\b",
    # Singleton values are not class names. For a bare subject, bind the
    # verb directly so "the old expression ... the new one returns False"
    # does not borrow an earlier word as a package name.
    r"(?!\b(?:expression|comparison|predicate|result|one|and|but|then)\b)"
    + _BARE_BEHAVIOUR_SUBJECT
    # A parenthesized version qualifies the package, not the returned value.
    + r"`*(?:[ \t]*\([ \t]*(?:[vV]|[vV]ersion[ \t]+)?[0-9]+"
    r"(?:\.[0-9]+){0,3}(?:(?:a|b|rc)[0-9]+)?[ \t]*\)`*)?"
    r"(?:,?[ \t]+(?:when|if|with|without|for|in|on|under)\b[^,.!?;\n]{1,40},?)?"
    r"[ \t]+(?:(?:[a-z]{2,}ly|sometimes|often|always|never)[ \t]+)?"
    r"(?:returns|raises|yields)[ \t]+(?:True|False|None)\b",
    # "isinstance(x, Y) is True/False" -- an assertion with a truth value
    r"\bisinstance\s*\([^)]*\)\s+(?:is|returns|evaluates to)\s+(?:True|False)",
    # "the <lib> API guarantees/documents ..."
    r"\b(?:API|library|module|package|stdlib|runtime)\b[^.!?\n]{0,60}?\b(?:guarantees|documents|specifies|is documented)",
    # Version-gated behaviour: "since 3.11", "as of numpy 2.0"
    r"\b(?:since|as of|starting (?:in|with)|prior to|before)\s+(?:python\s+)?[\w.]*\s*\d+\.\d+",
)

_COMPILED = tuple(
    # Case matters: several patterns use capitalisation as the signal
    # that a word is a class or exception name. Under IGNORECASE,
    # "[A-Z]\w*" matches "early" and "the loop returns early" becomes a
    # library claim. Anything genuinely case-insensitive spells its
    # alternatives out.
    re.compile(p)
    for p in _BEHAVIOURAL_CLAIM_PATTERNS
)


# Exempt only a directly stated local subject registering a local test hook.
# In "pytest_cov in the file registers ...", "the file" is not that subject.
# Do not treat an unpunctuated conjunction as proof of a new local subject.
_LOCAL_HOOK_REGISTRATION = re.compile(
    r"(?:^|[.!?;:\n][ \t]*|,[ \t]*(?:and|but|while|whereas)[ \t]+)"
    r"(?:here[ \t]+)?(?:the|this)[ \t]+(?:file|test[ \t]+module)[ \t]+"
    r"(?P<verb>registers)[ \t]+(?:a|an)[ \t]+(?:top-level[ \t]+)?"
    r"(?:(?P<ticks>\x60)?[A-Za-z_]\w*\(\)(?(ticks)\x60)[ \t]+hook|cleanup[ \t]+handler)\b"
    # A local subject alone is not enough: the same verb can take a third-party
    # target. Only accept a closed clause, with optional local source detail.
    # This qualified form describes the cleanup body, not a registration target.
    r"(?:[ \t]+at[ \t]+lines?[ \t]+\d+(?:-\d+)?"
    r"(?:[ \t]+that iterates every directory pushed by[ \t]+[A-Za-z_]\w*"
    r"[ \t]+and removes it with[ \t]+(?-i:fs\.rmSync\([A-Za-z_]\w*,"
    r"[ \t]*\{[ \t]*recursive:[ \t]*true,[ \t]*force:[ \t]*true[ \t]*\}\)))?)?"
    # A comma is not a closing boundary unless a separate registration
    # clause follows. In particular, ", via <package>" is still the same verb.
    r"(?=[ \t]*(?:[.!?](?=\s|\Z)|\Z|,[ \t]*(?:and|but|while|whereas)[ \t]+"
    r"[A-Za-z_][\w.]*\b[^.!?;\n]{0,60}?\bregisters\b))",
    re.IGNORECASE,
)
_COORDINATE_CLAUSE = re.compile(r",[ \t]*(?:and|but|while|whereas)[ \t]+", re.IGNORECASE)


@dataclass(frozen=True)
class ReceiptCheck:
    """Outcome of asking whether a finding needs, and has, a receipt."""

    needs_receipt: bool
    has_receipt: bool
    matched_claim: Optional[str] = None
    reason: str = ""

    @property
    def should_downgrade(self) -> bool:
        return self.needs_receipt and not self.has_receipt


def asserts_library_behaviour(description: str) -> Optional[str]:
    """Return the matched phrase if this claims how a library behaves.

    Returns None when the finding is about the code under review, which
    is the common case and must stay cheap to pass.
    """
    if not description:
        return None
    local_verbs = {m.start("verb") for m in _LOCAL_HOOK_REGISTRATION.finditer(description)}
    for pattern in _COMPILED:
        if "registration" not in pattern.groupindex:
            match = pattern.search(description)
            if match:
                return match.group(0)[:120]
            continue

        for match in pattern.finditer(description):
            verb = match.start("registration")
            if verb in local_verbs:
                # Skip this token, not its sentence or subsequent claims.
                continue
            if verb >= 0:
                # Prefer the external clause itself when a broad match borrowed
                # words from the clause before it. Classification is unchanged
                # if the new clause cannot independently match.
                for split in _COORDINATE_CLAUSE.finditer(description, match.start(), verb):
                    own_clause = pattern.search(description, split.end(), match.end())
                    if own_clause is not None and own_clause.start("registration") == verb:
                        match = own_clause
            return match.group(0)[:120]
    return None


def has_execution_receipt(response: object) -> bool:
    """Did the falsifier show what it ran and what came back?

    Both halves are required. A command with no output proves the model
    knows how to phrase a command; output with no command cannot be
    reproduced. Either alone is a story about verification rather than
    verification.
    """
    if not isinstance(response, dict):
        return False
    receipt = response.get("receipt")
    if not isinstance(receipt, dict):
        return False
    command = receipt.get("command")
    output = receipt.get("output")
    return bool(
        isinstance(command, str) and command.strip() and isinstance(output, str) and output.strip()
    )


def check_receipt(description: str, response: dict) -> ReceiptCheck:
    """Decide whether this verdict may stand without an execution receipt."""
    claim = asserts_library_behaviour(description)
    if claim is None:
        return ReceiptCheck(
            needs_receipt=False,
            has_receipt=has_execution_receipt(response),
            reason="claim is about the diff, not about library behaviour",
        )

    present = has_execution_receipt(response)
    return ReceiptCheck(
        needs_receipt=True,
        has_receipt=present,
        matched_claim=claim,
        reason=(
            "library-behaviour claim with a receipt"
            if present
            else "library-behaviour claim with no receipt -- unverified"
        ),
    )
