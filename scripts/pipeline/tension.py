"""Normalize the `tension` label the summarizer returns for each speech (#160).

The model writes `tension` as free text. A stray character (2026-10-16 got
"割込み,") produces a label with no TENSION_STYLE entry: the site falls back to a
neutral style, but `validate-data.mjs` reports it as an error on every run
afterwards, burying real errors.

This runs on the model's *answer*, after the request was sent, so it does not
touch the prompt, the request shape or `compute_input_hash`. The same rule is
applied to every speech.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)

# Must equal the keys of TENSION_STYLE in src/lib/config.ts.
# scripts/tests/test_tension_values.py fails if the two drift apart.
KNOWN_TENSIONS = frozenset({
    "追及", "再追及", "答弁", "確認", "割込み",
    "議事", "報告", "要求", "反対討論", "説明", "提案",
})

# Used when the model omits the label, and when it returns one that is still
# unknown after stripping. Same value the assemblers used before #160.
DEFAULT_TENSION = "確認"

# Whitespace and punctuation that can surround a label but never belong to one.
_STRIP_CHARS = (
    " \t\r\n　"
    ",.;:!?'\"`"
    "、。，．；：！？・"
    "「」『』（）()［］[]【】"
)


def normalize_tension(value: object) -> str:
    """Return a label that has a TENSION_STYLE entry.

    Surrounding whitespace/punctuation is dropped first; a value still not in
    KNOWN_TENSIONS (or not a string at all) becomes DEFAULT_TENSION with a
    warning, so the speech is kept rather than lost.
    """
    if value is None:
        return DEFAULT_TENSION
    if isinstance(value, str):
        cleaned = value.strip(_STRIP_CHARS)
        if cleaned in KNOWN_TENSIONS:
            if cleaned != value:
                log.warning("tension %r normalized to %r", value, cleaned)
            return cleaned
    log.warning("unknown tension %r replaced with %r", value, DEFAULT_TENSION)
    return DEFAULT_TENSION
