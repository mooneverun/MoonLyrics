"""Parse synchronized LRC timestamps and text."""

import re

from .. import lyrics


_stamp = re.compile(r"\[(\d{1,3}):([0-5]?\d)(?:[.:](\d{1,3}))?\]")
_word_stamp = re.compile(r"<\d{1,3}:\d{2}(?:[.:]\d+)?>")


def parse_lrc(text):
    if not isinstance(text, str) or len(text) > 1_000_000:
        return ()
    offset = re.search(r"\[offset:\s*([+-]?\d+)\s*\]", text, re.I)
    adjustment = int(offset[1]) / 1000 if offset else 0.
    groups = {}
    for raw in text.splitlines()[:8000]:
        stamps = list(lyrics._stamp.finditer(raw))
        if not stamps:
            continue
        content = lyrics._simplified.convert(lyrics._word_stamp.sub("", raw[stamps[-1].end():]).strip())
        for stamp in stamps:
            seconds = int(stamp[1]) * 60 + int(stamp[2]) + int((stamp[3] or "0").ljust(3, "0")) / 1000
            seconds = max(0., seconds - adjustment)
            if seconds > 8 * 3600:
                continue
            texts = groups.setdefault(seconds, [])
            if content and content not in texts:
                texts.append(content)
    lines = tuple(lyrics.LyricLine(seconds, " / ".join(texts)) for seconds, texts in sorted(groups.items()))
    return lines if any(line.text for line in lines) else ()


def parse_synced_lrc(text, duration):
    """A single timestamped placeholder must not hide another source's real lyrics."""
    try:
        lines = lyrics.parse_lrc(text)
    except (ValueError, OverflowError):
        return ()
    usable = [line for line in lines if line.text and (duration <= 0 or line.time <= duration + 5)]
    return lines if len(usable) >= 2 else ()
