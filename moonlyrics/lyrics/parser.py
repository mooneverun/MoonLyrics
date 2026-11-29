"""Parse synchronized LRC timestamps and text."""

import re

from .. import lyrics


MAX_TIME = 8 * 3600
MAX_LINES = 8000
MAX_INPUT = 1_000_000
MAX_TEXT = 16000
MAX_TOTAL_TEXT = 2_000_000

_stamp = re.compile(r"\[(\d{1,3}):([0-5]?\d)(?:[.:](\d{1,3}))?\]")
_word_stamp = re.compile(r"<\d{1,3}:\d{2}(?:[.:]\d+)?>")
_offset = re.compile(r"\[offset:\s*([+-]?\d+)\s*\]", re.I)


def parse_lrc(text):
    if not isinstance(text, str) or len(text) > MAX_INPUT:
        return ()
    offset = _offset.search(text)
    if offset and len(offset[1].lstrip("+-")) > 12:
        return ()
    adjustment = int(offset[1]) / 1000 if offset else 0.
    groups = {}
    for raw in text.splitlines()[:MAX_LINES]:
        stamps = list(lyrics._stamp.finditer(raw))
        if not stamps:
            continue
        content = lyrics._word_stamp.sub("", raw[stamps[-1].end():])
        clean = lyrics._simplified.convert(content.strip())
        if len(clean) > MAX_TEXT:
            continue
        for stamp in stamps:
            cue = int(stamp[1]) * 60 + int(stamp[2]) + int((stamp[3] or "0").ljust(3, "0")) / 1000
            seconds = max(0., cue - adjustment)
            if seconds > MAX_TIME or (len(groups) >= MAX_LINES and seconds not in groups):
                continue
            texts = groups.setdefault(seconds, {})
            if clean:
                texts[clean] = None

    lines = []
    text_budget = MAX_TOTAL_TEXT
    for seconds, texts in sorted(groups.items()):
        length = sum(map(len, texts)) + 3 * max(0, len(texts) - 1)
        if length <= min(MAX_TEXT, text_budget):
            text_budget -= length
            lines.append(lyrics.LyricLine(seconds, " / ".join(texts)))
    return tuple(lines) if any(line.text for line in lines) else ()


def parse_synced_lrc(text, duration):
    """A single timestamped placeholder must not hide another source's real lyrics."""
    try:
        lines = lyrics.parse_lrc(text)
    except (ValueError, OverflowError):
        return ()
    usable = [line for line in lines if line.text and (duration <= 0 or line.time <= duration + 5)]
    return lines if len(usable) >= 2 else ()
