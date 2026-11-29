"""Normalize names and compare release, recording, and credit information."""

import re
import unicodedata

from opencc import OpenCC

from .. import lyrics
from .models import MatchEvidence


_simplified, _traditional = OpenCC("t2s"), OpenCC("s2t")
_feature = r"(?:feat(?:uring)?|ft)(?:\.\s*|\s+)"
_remaster = re.compile(r"\s*[\[(（][^\])）]*(?:remaster|重制|重製)[^\])）]*[\])）]|\s*[-–—]\s*(?:\d{4}\s*)?remaster(?:ed)?(?:\s*\d{4})?", re.I)
_embedded_reading = re.compile(r"(?<=[\u3400-\u9fff])\s*(?:\(([A-Za-z]{1,16})\)|\[([A-Za-z]{1,16})\])\s*(?=[\u3400-\u9fff0-9])")
_recording_labels = {"live", "remix", "mix", "rmx", "dj", "cover", "instrumental", "karaoke", "demo",
                     "edit", "acoustic", "clean", "explicit", "mono", "stereo", "version", "ver", "extended",
                     "short", "spedup", "slowed", "sloweddown", "radio", "piano", "acapella", "reprise",
                     "rework", "remake", "unplugged", "studio", "original", "alternate", "bonus", "vip", "inst", "instr"}
_album_versions = {"live", "remix", "instrumental", "karaoke", "cover", "acoustic", "dj"}


def normalize(text):
    value = lyrics._simplified.convert(unicodedata.normalize("NFKC", str(text or ""))).casefold()
    value = unicodedata.normalize("NFKD", value).replace("ı", "i")
    # Keep kana voicing while still folding Latin accents.
    return "".join(c for c in value if (c.isalnum() and not unicodedata.combining(c)) or c in "\u3099\u309a")


def title_name(text):
    value = _remaster.sub("", unicodedata.normalize("NFKC", str(text or "")))
    # Only attached, internal readings are optional; standalone bilingual titles still need verified aliases.
    def keep_version(match):
        return match[0] if (match[1] or match[2]).casefold() in _recording_labels else ""
    return normalize(_embedded_reading.sub(keep_version, value))


def has_chinese(text):
    return any("\u3400" <= char <= "\u9fff" for char in text)


def has_korean(text):
    return any("\uac00" <= char <= "\ud7af" or "\u1100" <= char <= "\u11ff" for char in text)


def has_japanese(text):
    return any("\u3040" <= char <= "\u309f" or "\u30a0" <= char <= "\u30ff" for char in text)


def split_credit(text):
    text = _remaster.sub("", unicodedata.normalize("NFKC", str(text or ""))).strip()
    match = re.search(r"\s*([\[(])\s*(?:" + _feature + r"|with\s+)", text, re.I)
    if match:
        brackets = {"(": ")", "[": "]"}
        stack = [brackets[match[1]]]
        for index in range(match.end(), len(text)):
            char = text[index]
            if char in brackets:
                stack.append(brackets[char])
            elif char in ")]":
                if char != stack.pop():
                    break
                if not stack:
                    guests = text[match.end():index].strip()
                    if guests:
                        return (text[:match.start()] + " " + text[index + 1:]).strip(), guests
                    break
        return text, ""
    match = re.search(r"\s+" + _feature + r"(.+)$", text, re.I)
    if match:
        return text[:match.start()].strip(), match[1].strip()
    return text, ""


def bilingual_parts(text):
    value = unicodedata.normalize("NFKC", text).strip()
    match = (re.fullmatch(r"(.+?)\s*[\[(]([^\[\]()]+)[\])]", value)
             or re.fullmatch(r"([^:]+):([^:]+)", value))
    if match:
        left, right = match[1].strip(), match[2].strip()
        script = lambda value: (has_chinese(value), has_korean(value), has_japanese(value),
                                bool(re.search(r"[A-Za-z]", value)))
        if (script(left) != script(right) and any(script(left)) and any(script(right))
                and normalize(right) not in ("live", "remix", "cover", "instrumental", "karaoke")):
            return left, right
    return ()


def artist_parts(value, *, affiliations=False):
    parts = []
    for part in re.split(r"\s*(?:[,&、，;；]|\b" + _feature + r")\s*",
                         unicodedata.normalize("NFKC", value), flags=re.I):
        keys = {normalize(name) for name in (part, *bilingual_parts(part)) if normalize(name)}
        if affiliations:
            credit = re.fullmatch(r"(.+?)\s+of\s+\S.*", part, re.I)
            if credit:
                keys.update(normalize(name) for name in (credit[1], *bilingual_parts(credit[1])) if normalize(name))
        if keys and not any(keys & known for known in parts):
            parts.append(keys)
    return parts


def same_artists(left, right):
    return same_artist_groups(artist_parts(left), artist_parts(right))


def same_artist_groups(left_parts, right_parts):
    remaining = list(right_parts)
    if not left_parts or len(left_parts) != len(remaining) or len(left_parts) > 16:
        return False
    for part in left_parts:
        matches = [index for index, other in enumerate(remaining) if part & other]
        if len(matches) != 1:
            return False
        remaining.pop(matches[0])
    return True


def recording_rosters(aliases):
    """Verified recording locales may translate the lead and guest blocks independently."""
    if not aliases:
        return []
    count = max(len(artist_parts(alias.artist + " & " + split_credit(alias.title)[1])) for alias in aliases)
    rosters = []
    for lead in aliases:
        for guest in aliases:
            parts = artist_parts(lead.artist + " & " + split_credit(guest.title)[1])
            if 0 < len(parts) == count <= 16 and parts not in rosters:
                rosters.append(parts)
    return rosters


def catalog_names(record):
    """Only structured, bounded names from the same catalog object are aliases."""
    names = []
    for key in ("name", "title", "trans", "foreign_name", "alias", "alia", "transNames", "tns"):
        values = record.get(key) or []
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (tuple, list)) or len(values) > 32:
            continue
        names.extend(value.strip() for value in values
                     if isinstance(value, str) and 0 < len(value.strip()) <= 256)
    return tuple(dict.fromkeys(names))


def name_forms(value, *, album=False):
    value = unicodedata.normalize("NFKC", str(value or "")).strip()
    if album:
        value = re.sub(r"\s*[-–—]\s*(?:single|ep)$", "", value, flags=re.I).strip()
    parts = list(bilingual_parts(value))
    for space in re.finditer(r"\s+", value):
        left, right = value[:space.start()], value[space.end():]
        if normalize(left) in _recording_labels or normalize(right) in _recording_labels:
            continue
        native = lambda text: has_chinese(text) or has_korean(text) or has_japanese(text)
        latin = lambda text: bool(re.search(r"[A-Za-z]", text))
        if (native(left) and not latin(left) and latin(right) and not native(right)
                or native(right) and not latin(right) and latin(left) and not native(left)):
            parts.extend((left, right))
    return {title_name(part) for part in (value, *parts) if title_name(part)}


def recording_evidence(candidate, aliases):
    gap = min((abs(candidate.duration - alias.duration) for alias in aliases if alias.duration > 0), default=float("inf"))
    title = split_credit(candidate.title)[0]
    fragment = any(name_forms(title) & name_forms(split_credit(alias.title)[0]) for alias in aliases)
    album = bool(candidate.album) and any(alias.album and name_forms(candidate.album, album=True)
                                         & name_forms(alias.album, album=True) for alias in aliases)
    conflict = (candidate.duration <= 0 or gap > 5 or not any(
        recording_version(candidate.title) == recording_version(alias.title)
        and recording_version(candidate.album) & _album_versions == recording_version(alias.album) & _album_versions
        for alias in aliases))
    return MatchEvidence(metadata_rank(candidate, aliases) is not None, fragment, album, gap, conflict)


def recording_version(title):
    title = split_credit(title)[0]
    blocks = re.findall(r"[\[(（]([^\])）]+)[\])）]|\s[-–—]\s(.+)$", title)
    labels = set()
    for block in blocks:
        text = " ".join(block).casefold()
        labels.update(word for word in re.findall(r"[a-z]+", text) if word in _recording_labels)
        labels.update(word for word in ("现场", "現場", "伴奏", "翻唱", "纯音乐", "純音樂") if word in text)
    equivalents = {"inst": "instrumental", "instr": "instrumental", "rmx": "remix", "现场": "live", "現場": "live",
                   "伴奏": "instrumental", "翻唱": "cover", "纯音乐": "instrumental", "純音樂": "instrumental"}
    return {equivalents.get(label, label) for label in labels}


def related_artist_name(left, right):
    """A Chinese name plus a Latin stage name is a candidate, never proof by itself."""
    if re.search(r"[、,，&/+＋;；|]", str(left) + str(right)):
        return False
    left, right = normalize(left), normalize(right)
    chinese = lambda value: "".join(c for c in value if "\u3400" <= c <= "\u9fff")
    base = chinese(left)
    if left == right or len(base) < 2 or base != chinese(right) or base not in (left, right):
        return False
    if any(marker in left + right for marker in ("cover", "remix", "karaoke", "instrumental", "tribute", "翻唱", "粉丝", "原唱", "feat")):
        return False
    return bool(re.fullmatch(r"[a-z0-9\u3400-\u9fff]+", left) and re.fullmatch(r"[a-z0-9\u3400-\u9fff]+", right))


def metadata_rank(candidate, aliases, tolerance=5):
    """Prequalify the recording before spending requests on performer identities."""
    ranks = []
    if not candidate.title or not candidate.artist:
        return None
    title = split_credit(candidate.title)[0]
    known_titles = {title_name(split_credit(alias.title)[0]) for alias in aliases}
    if title_name(title) not in known_titles:
        bilingual = bilingual_parts(title)
        translated = any(title_name(split_credit(name)[0]) in known_titles
                         and any(recording_version(candidate.title) == recording_version(alias.title) for alias in aliases)
                         for name in candidate.title_aliases)
        if not translated and (not bilingual or not all(title_name(part) in known_titles for part in bilingual)):
            return None
    for expected in aliases:
        if recording_version(candidate.album) & _album_versions != recording_version(expected.album) & _album_versions:
            continue
        difference = abs(candidate.duration - expected.duration)
        if expected.duration > 0 and (candidate.duration <= 0 or difference > tolerance):
            continue
        ranks.append((normalize(candidate.album) != normalize(expected.album), difference))
    return min(ranks) if ranks else None


def match_rank(candidate, aliases, tolerance=5):
    """Title AND the complete performer roster must agree; duration rejects versions."""
    # Wider search recall must not adopt same-named language versions a few seconds apart.
    rank = metadata_rank(candidate, aliases, min(tolerance, 1.5))
    if rank is not None:
        parts = artist_parts(candidate.artist + " & " + split_credit(candidate.title)[1])
        rosters = [parts]
        guests = artist_parts(split_credit(candidate.title)[1])
        primary = artist_parts(candidate.artist)
        for guest in guests:
            matches = [index for index, part in enumerate(primary) if part & guest]
            if len(matches) == 1:
                primary.pop(matches[0])
        # A catalog's translated title can translate the complete featured block as well as the song name.
        for title in candidate.title_aliases:
            translated = artist_parts(split_credit(title)[1], affiliations=True)
            if (guests and len(translated) == len(guests)
                    and recording_version(title) == recording_version(candidate.title)):
                rosters.append(primary + translated)
        if any(same_artist_groups(parts, roster) for parts in rosters for roster in recording_rosters(aliases)):
            return rank
    return None
