"""Text marks: hidden characters (copy-paste) and word choices (retyping)."""
import difflib
import hashlib
import hmac
import json
import math
import re
from pathlib import Path

from .payload import pack, unpack

ZERO, ONE, EDGE = "​", "‌", "⁠"
FRAME = re.compile(f"{EDGE}([{ZERO}{ONE}]{{40}}){EDGE}")
WORD = re.compile(r"[A-Za-z0-9]+(?:'[A-Za-z]+)?")


def load_pairs(path=None) -> list[list[str]]:
    return json.loads(Path(path or Path(__file__).with_name("words.json")).read_text("utf-8"))


def _choice(student: int, exam: int, index: int, key: str) -> int:
    msg = f"{student}:{exam}:{index}".encode()
    return hmac.new(key.encode(), msg, hashlib.sha256).digest()[0] & 1


def _canonical(pairs):
    return {w.lower(): (i, side) for i, pair in enumerate(pairs) for side, w in enumerate(pair)}


def _tokens(text: str, lookup):
    """(comparison token, variant side or None) for every word."""
    out = []
    for word in WORD.findall(FRAME.sub("", text)):
        hit = lookup.get(word.lower())
        out.append((f"#{hit[0]}", hit[1]) if hit else (word.lower(), None))
    return out


def embed(text: str, student: int, exam: int, key: str, pairs=None, every: int = 8) -> str:
    """pairs=None leaves the wording alone; pass load_pairs() to vary it too."""
    frame = EDGE + "".join(ONE if b else ZERO for b in pack(student, exam, key)) + EDGE
    text = FRAME.sub("", text)

    if pairs:
        lookup, count = _canonical(pairs), 0

        def swap(m):
            nonlocal count
            hit = lookup.get(m.group().lower())
            if not hit:
                return m.group()
            word = pairs[hit[0]][_choice(student, exam, count, key)]
            count += 1
            if m.group().isupper() and len(m.group()) > 1:
                return word.upper()
            return word.capitalize() if m.group()[0].isupper() else word

        text = WORD.sub(swap, text)

    parts = re.split(r"(\s+)", text)       # words at even positions
    for i in range(0, len(parts), 2 * every):
        parts[i] += frame
    return "".join(parts)


def detect(leaked: str, key: str) -> tuple[int, int] | None:
    """Read hidden characters. None if absent, damaged or contradictory."""
    hits = {unpack([int(c == ONE) for c in f], key) for f in FRAME.findall(leaked)} - {None}
    return hits.pop() if len(hits) == 1 else None


def detect_wording(leaked: str, original: str, candidates, key: str, pairs=None) -> dict:
    """candidates: [(student, exam), ...] that were actually issued."""
    lookup = _canonical(pairs or load_pairs())
    orig, leak = _tokens(original, lookup), _tokens(leaked, lookup)
    match = difflib.SequenceMatcher(None, [t for t, _ in orig], [t for t, _ in leak], autojunk=False)

    # k-th variable word of the original -> side seen in the leak
    index = {pos: k for k, pos in enumerate(p for p, (_, s) in enumerate(orig) if s is not None)}
    seen = {}
    for a, b, size in match.get_matching_blocks():
        for n in range(size):
            if a + n in index:
                seen[index[a + n]] = leak[b + n][1]

    candidates = list(candidates)
    needed = math.ceil(math.log2(max(len(candidates), 2))) + 10   # <0.1% chance of a fluke
    if len(seen) < needed:
        return {"status": "not_enough_text", "choices": len(seen), "needed": needed}
    matches = [c for c in candidates
               if all(_choice(*c, k, key) == side for k, side in seen.items())]
    if len(matches) != 1:
        return {"status": "not_found", "choices": len(seen), "needed": needed}
    return {"status": "found", "student": matches[0][0], "exam": matches[0][1],
            "choices": len(seen), "needed": needed}
