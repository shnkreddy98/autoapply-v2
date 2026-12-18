"""Deterministic check that a tailoring edit only says what the resume already says.

The tailor once had a prompt telling it to treat every tool a JD asks for as one the
candidate had used, and it did: a Cisco bullet came back claiming Qlik Replicate.
A prompt rule alone is not a guarantee, so the replace tool runs every edit through
`ungrounded_terms` and refuses one that names something the source resume does not.

What counts as a claim, kept narrow because a false positive costs an edit:
- a token that looks technical: an inner capital or digit, or + # . inside it
  (AWS, gRPC, C++, Node.js, LangGraph, k8s, EC2)
- a number or metric (60%, 10x, 2M, 4+): its numeric part must be on the resume
- a capitalized word mid-sentence (Kafka, Temporal, Healthcare)
- the first word of a sentence or list item only when the JD uses it as a name:
  a Skills line starting "Python, ..." is a claim, a bullet starting "Spearheaded"
  is not

A term is grounded when it appears anywhere in the source resume, case-insensitive,
ignoring a plural "s". Lowercase prose is never flagged, so
the model can still use the JD's vocabulary for work the resume describes.
"""

import re

# a thousands-grouped number is one token: split at the comma, "1,465" became two
# numbers the resume never states
_TOKEN = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?\+?|[A-Za-z0-9.+#]*[A-Za-z0-9+#]")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def _starts_sentence(text: str, i: int) -> bool:
    """Whether the token at text[i] opens a sentence or list item, so its capital is
    grammar, not a name. A comma does not open one: "Spark, Kafka" capitalizes Kafka
    because it is a name."""
    j = i
    while j > 0 and text[j - 1].isspace():
        j -= 1
    return j == 0 or text[j - 1] in ".!?:;|•–—"


def _norm(token: str) -> str:
    return token.lower().strip(".")


def _variants(token: str) -> set[str]:
    t = _norm(token)
    return {t, t[:-1]} if t.endswith("s") and len(t) > 3 else {t}


def _technical(token: str) -> bool:
    core = token.strip(".")
    return (
        any(c.isdigit() for c in core)
        or any(c in "+#" for c in core)
        or any(c.isupper() for c in core[1:])
        # Node.js, ASP.NET; not "e.g"
        or ("." in core and any(c.isupper() for c in core))
    )


def _tokens(text: str) -> list[tuple[str, bool]]:
    """(token, starts_a_sentence) for each word-ish token in text."""
    return [(m.group(), _starts_sentence(text, m.start())) for m in _TOKEN.finditer(text)]


def _vocab(text: str) -> set[str]:
    words = set()
    for token, _ in _tokens(text.replace("-", " ")):
        words |= _variants(token)
    return words


def _jd_names(job_description: str) -> set[str]:
    """Words the JD writes as names: technical-looking or capitalized mid-sentence."""
    names = set()
    for token, starts in _tokens(job_description):
        if _technical(token) or (token[0].isupper() and not starts):
            names.add(_norm(token))
    return names


def ungrounded_terms(new_text: str, source_text: str, job_description: str = "") -> list[str]:
    """Claims in new_text that source_text does not support, in order, deduplicated."""
    vocab = _vocab(source_text)
    numbers = set(_NUMBER.findall(source_text))
    jd_names = _jd_names(job_description)
    found: list[str] = []
    for token, starts in _tokens(new_text.replace("-", " ")):
        core = token.strip(".")
        if _NUMBER.fullmatch(core) or (core[:1].isdigit() and not core.isalnum()):
            grounded = all(n in numbers for n in _NUMBER.findall(core))
        elif _technical(token) or (core[:1].isupper() and (not starts or _norm(core) in jd_names)):
            grounded = bool(_variants(core) & vocab)
        else:
            continue
        if not grounded and core not in found:
            found.append(core)
    return found
