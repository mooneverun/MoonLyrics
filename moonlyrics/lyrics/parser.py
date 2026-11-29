"""Parse synchronized lyric formats with bounded input and timing."""

import re
import zlib

from .. import lyrics


MAX_TIME = 8 * 3600
MAX_LINES = 8000
MAX_INPUT = 1_000_000
MAX_KRC_TEXT = 2_000_000
MAX_WORDS = 2048
MAX_TEXT = 16000

_stamp = re.compile(r"\[(\d{1,3}):([0-5]?\d)(?:[.:](\d{1,3}))?\]")
_word_stamp = re.compile(r"<(\d{1,3}):(\d{2})(?:[.:](\d+))?>")
_offset = re.compile(r"\[offset:\s*([+-]?\d+)\s*\]", re.I)
_line_ms = re.compile(r"\[(\d{1,8}),(\d{1,8})\]")
_yrc_word = re.compile(r"\((\d{1,8}),(\d{1,8}),\d{1,8}\)")
_krc_word = re.compile(r"<(\d{1,8}),(\d{1,8}),\d{1,8}>")
_krc_key = bytes((64, 71, 97, 119, 94, 50, 116, 71, 81, 54, 49, 45, 206, 210, 110, 105))


def _adjustment(text):
    offset = _offset.search(text)
    if offset and len(offset[1].lstrip("+-")) > 12:
        return None
    return int(offset[1]) / 1000 if offset else 0.


def _seconds(stamp):
    return int(stamp[1]) * 60 + int(stamp[2]) + int((stamp[3] or "0").ljust(3, "0")) / 1000


def _chunks(content, stamps):
    # Preserve untimed leading text and spaces used to separate timed words.
    return [(content[:stamp.start()] if index == 0 else "") + content[stamp.end():end]
            for index, (stamp, end) in enumerate(zip(stamps, [s.start() for s in stamps[1:]] + [len(content)]))]


def _simplify_chunks(chunks):
    for index, chunk in enumerate(chunks):
        chunks[index] = chunk.lstrip()
        if chunks[index]:
            break
    for index in range(len(chunks) - 1, -1, -1):
        chunks[index] = chunks[index].rstrip()
        if chunks[index]:
            break
    content = "".join(chunks)
    simplified = lyrics._simplified.convert(content)
    if len(content) != len(simplified):
        chunks = [lyrics._simplified.convert(chunk) for chunk in chunks]
    length = sum(map(len, chunks))
    start = total = 0
    for index, chunk in enumerate(chunks):
        total += len(chunk)
        end = round(total * len(simplified) / length) if length else 0
        chunks[index] = simplified[start:end]
        start = end
    return simplified, chunks


def _join_lines(groups):
    rows = sorted(groups.items())
    lines = []
    text_budget = MAX_KRC_TEXT
    for index, (time, texts) in enumerate(rows):
        length = sum(map(len, texts)) + 3 * max(0, len(texts) - 1)
        if length > MAX_TEXT or length > text_budget:
            continue
        text_budget -= length
        words = ()
        if len(texts) == 1:
            words = next(iter(texts.values()))
            cue = rows[index + 1][0] if index + 1 < len(rows) else None
            words = tuple(lyrics.LyricWord(start, end if end is not None else
                                         min(MAX_TIME, max(start, cue if cue is not None else start + .75)), chunk)
                          for start, end, chunk in words)
        lines.append(lyrics.LyricLine(time, " / ".join(texts), words))
    return tuple(lines) if any(line.text for line in lines) else ()


def parse_lrc(text):
    if not isinstance(text, str) or len(text) > MAX_INPUT:
        return ()
    adjustment = _adjustment(text)
    if adjustment is None:
        return ()
    groups = {}
    words_remaining = MAX_INPUT // 10
    for raw in text.splitlines()[:MAX_LINES]:
        stamps = list(lyrics._stamp.finditer(raw))
        if not stamps:
            continue
        content = raw[stamps[-1].end():]
        word_stamps = list(lyrics._word_stamp.finditer(content))
        text_without_stamps = lyrics._word_stamp.sub("", content)
        clean = lyrics._simplified.convert(text_without_stamps.strip())
        timings = []
        if len(clean) > MAX_TEXT:
            continue
        if (0 < len(word_stamps) <= MAX_WORDS
                and all(int(stamp[2]) < 60 and len(stamp[3] or "") <= 3 for stamp in word_stamps)):
            starts = [_seconds(stamp) for stamp in word_stamps]
            if starts == sorted(starts) and starts[-1] <= MAX_TIME:
                clean, chunks = _simplify_chunks(_chunks(content, word_stamps))
                timings = [(start, end, chunk) for start, end, chunk
                           in zip(starts, starts[1:] + [None], chunks) if chunk]
        first_cue = _seconds(stamps[0])
        for stamp in stamps:
            cue = _seconds(stamp)
            seconds = max(0., cue - adjustment)
            if seconds > MAX_TIME or (len(groups) >= MAX_LINES and seconds not in groups):
                continue
            texts = groups.setdefault(seconds, {})
            if not clean:
                continue
            shift = cue - first_cue - adjustment
            words = ()
            if len(timings) <= words_remaining:
                words = tuple((max(seconds, min(MAX_TIME, start + shift)),
                               max(seconds, min(MAX_TIME, end + shift)) if end is not None else None,
                               chunk) for start, end, chunk in timings)
                words_remaining -= len(words)
            if clean not in texts or words:
                texts[clean] = words
    return _join_lines(groups)


def _parse_word_timed(text, stamp_pattern, *, relative, limit):
    if not isinstance(text, str) or len(text) > limit:
        return ()
    try:
        if len(text.encode("utf-8")) > limit:
            return ()
    except UnicodeError:
        return ()
    rows = text.splitlines()
    if len(rows) > MAX_LINES:
        return ()
    adjustment = _adjustment(text) if relative else 0.
    if adjustment is None:
        return ()
    groups = {}
    for raw in rows:
        raw = raw.lstrip("\ufeff \t")
        cue = _line_ms.match(raw)
        if cue is None:
            continue
        line_start, duration = (int(value) for value in cue.groups())
        if line_start + duration > MAX_TIME * 1000:
            continue
        seconds = max(0., round(line_start / 1000 - adjustment, 3))
        if seconds > MAX_TIME:
            continue
        content = raw[cue.end():]
        stamps = list(stamp_pattern.finditer(content))
        if not 0 < len(stamps) <= MAX_WORDS or stamps[0].start() or len(content) > MAX_INPUT:
            continue
        starts = [int(stamp[1]) + (line_start if relative else 0) for stamp in stamps]
        ends = [start + int(stamp[2]) for start, stamp in zip(starts, stamps)]
        if starts != sorted(starts) or max(ends) > MAX_TIME * 1000 or max(ends) / 1000 - adjustment > MAX_TIME:
            continue
        clean, chunks = _simplify_chunks(_chunks(content, stamps))
        if clean and len(clean) <= MAX_TEXT:
            words = tuple((max(seconds, round(start / 1000 - adjustment, 3)),
                           max(seconds, round(end / 1000 - adjustment, 3)), chunk)
                          for start, end, chunk in zip(starts, ends, chunks) if chunk)
            groups.setdefault(seconds, {}).setdefault(clean, words)
    return _join_lines(groups)


def parse_yrc(text):
    return _parse_word_timed(text, _yrc_word, relative=False, limit=MAX_INPUT)


def decode_krc(data):
    """Return decoded KRC text, or an empty string for invalid or oversized data."""
    if not isinstance(data, bytes) or not data.startswith(b"krc1") or len(data) > MAX_KRC_TEXT:
        return ""
    try:
        encoded = bytes(byte ^ _krc_key[index % len(_krc_key)] for index, byte in enumerate(memoryview(data)[4:]))
        inflater = zlib.decompressobj()
        text = inflater.decompress(encoded, MAX_KRC_TEXT + 1)
        if len(text) <= MAX_KRC_TEXT and inflater.eof and not inflater.unused_data:
            return text.decode("utf-8-sig")
    except (zlib.error, UnicodeError):
        pass
    return ""


def parse_krc(data):
    text = decode_krc(data) if isinstance(data, bytes) else data
    return _parse_word_timed(text, _krc_word, relative=True, limit=MAX_KRC_TEXT)


def _synced(parser, data, duration):
    try:
        lines = parser(data)
    except (ValueError, OverflowError):
        return ()
    usable = [line for line in lines if line.text and (duration <= 0 or line.time <= duration + 5)]
    return lines if len(usable) >= 2 else ()


def parse_synced_lrc(text, duration):
    """A single timestamped placeholder must not hide another source's real lyrics."""
    return _synced(lyrics.parse_lrc, text, duration)


def parse_synced_yrc(text, duration):
    return _synced(lyrics.parse_yrc, text, duration)


def parse_synced_krc(data, duration):
    return _synced(lyrics.parse_krc, data, duration)
