"""Data passed between playback, matching, and lyric storage."""

from bisect import bisect_right
from dataclasses import dataclass


@dataclass(frozen=True)
class Track:
    title: str
    artist: str
    album: str = ""
    duration: float = 0.
    title_aliases: tuple = ()


@dataclass(frozen=True)
class MatchEvidence:
    title: bool
    fragment: bool
    album: bool
    gap: float
    conflict: bool


@dataclass
class LyricCandidate:
    provider: str
    identifier: object
    track: Track
    records: tuple
    payload: dict
    proof: str = ""


@dataclass(frozen=True)
class CandidateChoice:
    provider: str
    provider_label: str
    identifier: int | str | tuple
    title: str
    artist: str
    album: str
    duration: float
    reason: str
    payload: tuple = ()


@dataclass(frozen=True)
class LyricWord:
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class LyricLine:
    time: float
    text: str
    words: tuple[LyricWord, ...] = ()

    def word_end(self, index):
        end = self.words[index].end
        return min(end, self.words[index + 1].start) if index + 1 < len(self.words) else end


@dataclass(frozen=True)
class Lyrics:
    lines: tuple
    source: str = ""
    title: str = ""
    artist: str = ""

    def index_at(self, position):
        return bisect_right(self.lines, position, key=lambda line: line.time) - 1

    def word_animation_delay(self, index, position):
        if index < 0:
            return None
        line = self.lines[index]
        for index, word in enumerate(line.words):
            if position < word.start:
                return word.start - position
            if position < line.word_end(index):
                return 0.
        return None

    def scroll_span(self, index):
        if index >= len(self.lines) - 1:
            return 0.
        if index < 0:
            return .65
        return min(.65, (self.lines[index + 1].time - self.lines[index].time) * .6)

    def scroll_at(self, position):
        """Ease into the next line before its cue, arriving exactly on time."""
        index = self.index_at(position)
        if index >= len(self.lines) - 1:
            return float(index)
        cue = self.lines[index + 1].time
        span = self.scroll_span(index)
        if span <= 0:
            return float(index)
        fraction = max(0., min(1., (position - cue + span) / span))
        eased = fraction ** 3 * (10 + fraction * (-15 + 6 * fraction))
        return index + eased


class SearchCancelled(Exception):
    pass


class StageExpired(Exception):
    pass
