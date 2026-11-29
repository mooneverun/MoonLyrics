"""Synchronized lyrics and the original imports and patch points for callers."""

# The implementation reads patchable dependencies here at call time.
import base64
from bisect import bisect_right
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import html
import json
from itertools import islice
import logging
import math
from pathlib import Path
import re
import sqlite3
import time
import unicodedata

from opencc import OpenCC
import requests

from .. import __version__
from ..playback import finite
from ..styles import normalized_source_order
from .cache import CACHE_AGE, CACHE_BYTES, CACHE_LIMIT, MATCHER_CACHE_VERSION
from .finder import LyricsFinder, lyrics_probe
from .models import CandidateChoice, LyricCandidate, LyricLine, LyricWord, Lyrics, MatchEvidence, SearchCancelled, StageExpired, Track
from .normalize import (
    _album_versions, _embedded_reading, _feature, _recording_labels, _remaster, _simplified, _traditional,
    artist_parts, bilingual_parts, catalog_names, has_chinese, has_japanese, has_korean, match_rank, metadata_rank, name_forms,
    normalize, recording_evidence, recording_rosters, recording_version, related_artist_name, same_artist_groups,
    same_artists, split_credit, title_name,
)
from .parser import _stamp, _word_stamp, decode_krc, parse_krc, parse_lrc, parse_synced_krc, parse_synced_lrc, parse_synced_yrc, parse_yrc

LOG = logging.getLogger("moonlyrics.lyrics")
