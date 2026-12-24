# -*- coding: utf-8 -*-
"""SPW-Lyrics 核心逻辑的 Python 移植（模型 / 归一化 / 录音匹配 / 歌词质量排序 / 解码器）。

来源：https://github.com/GaBoron/SPW-Lyrics （MIT）。
本模块不含任何网络请求，只负责「拿到文本后怎么解析、怎么比、怎么排」：

- TextNormalizer     标题/艺人归一化（繁→简、去括号、去版本噪声、切分多艺人、相似度）
- MatchEngine        录音匹配硬门槛（版本冲突 / 艺人冲突 / ISRC / 平台 ID / 时长 / 分数阈值）
- LyricsQualityRanking  按解析后的歌词实际质量排序（逐字 > 逐行 > 纯文本、时间轴健康度、
                        正文完整度、结构丰富度、翻译/音译覆盖）
- 解码器：LRC / YRC(网易云逐字) / QRC(QQ 逐字, 含 QQ 魔改 DES) / KRC(酷狗逐字) /
          Kuwo LRCX(酷我逐字) / TTML(Apple/lrc.red/AMLL/Unison) / Lyricsfile(LRCLIB) /
          Soda(汽水) / PetitLyrics WSY
"""

import base64
import json
import math
import re
import struct
import unicodedata
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

try:  # 繁→简；缺失时退化为原样，仍可正常工作
    import zhconv as _zhconv
except Exception:  # pragma: no cover
    _zhconv = None


# ---------------------------------------------------------------------------
# 来源与优先级（priority 越小，平局时越优先；search_priority 是渐进搜索派发顺序）
# ---------------------------------------------------------------------------

SOURCE_DISPLAY = {
    'AMLL': 'AMLL TTML DB',
    'LUNABEAT': 'LunaBeat',
    'UNISON': 'Unison',
    'APPLE': 'Apple Music / lrc.red',
    'QQ': 'QQ音乐',
    'SODA': '汽水音乐',
    'KUGOU': '酷狗音乐',
    'NETEASE': '网易云音乐',
    'KUWO': '酷我音乐',
    'PETITLYRICS': 'PetitLyrics',
    'LRCLIB': 'LRCLIB',
    'LRCSHARE': 'LrcShare',
    'MUSICBRAINZ': 'MusicBrainz',
    'LOCAL': '本地歌词',
}
SOURCE_PRIORITY = {
    'AMLL': 0, 'LUNABEAT': 1, 'UNISON': 2, 'APPLE': 3, 'QQ': 4, 'SODA': 5,
    'KUGOU': 6, 'NETEASE': 7, 'KUWO': 8, 'PETITLYRICS': 9, 'LRCLIB': 10,
    'LRCSHARE': 11, 'MUSICBRAINZ': 12, 'LOCAL': 13,
}
SEARCH_DISPATCH_ORDER = [
    'AMLL', 'QQ', 'KUGOU', 'NETEASE', 'LUNABEAT', 'UNISON', 'LRCLIB', 'SODA',
    'KUWO', 'APPLE', 'PETITLYRICS', 'LRCSHARE', 'MUSICBRAINZ', 'LOCAL',
]


def search_priority(source: str) -> int:
    try:
        return SEARCH_DISPATCH_ORDER.index(source)
    except ValueError:
        return 10 ** 6


# 歌词粒度质量
QUALITY_PLAIN = 0
QUALITY_LINE_SYNCED = 1
QUALITY_KARAOKE_SYNCED = 2


# ---------------------------------------------------------------------------
# 文本归一化
# ---------------------------------------------------------------------------

_VERSION_RE = re.compile(
    r"(?i)(?:\bofficial\s*(?:video|audio|mv)\b|\blyrics?\s*video\b|\blive\b|现场版?|\bremix\b|"
    r"\bremaster(?:ed)?\b|\bacoustic\b|\borganic\s*version\b|\bcover\b|\binstrumental\b|"
    r"\binst\.?(?=\s|$|[\])）】])|\boff\s*vocal\b|\bkaraoke\b|纯?伴奏|和声伴奏|纯音乐|无人声|消音|翻唱|"
    r"完整版|\bradio\s*edit\b|\bsped\s*up\b|\bslowed\b|\bdemo\b|\btv\s*(?:size|ver\.?)\b|"
    r"\ba\s*cappella\b|\bacapella\b|清唱|\bunplugged\b|钢琴版|交响版|\bdj版?|\bpiano\s*ver(?:sion)?\b|"
    r"\borchestral\b|加速版|慢放|变速|升调|降调|\breprise\b)"
)
_BRACKET_RE = re.compile(r"[\[【(（].*?[\]】)）]")
_ARTIST_SPLIT_RE = re.compile(
    r"(?i)\s*(?:/|、|,|，|;|；|&|＆|\+|×|\||\bfeat(?:\.|\b)|\bft(?:\.| \b)|\bwith\b)\s*"
)


def _nfkc(value: str) -> str:
    return unicodedata.normalize('NFKC', value)


def _punct_to_space(value: str) -> str:
    out = []
    for ch in value:
        out.append(ch if ch.isalnum() else ' ')
    return ''.join(out)


def normalize(value: str) -> str:
    if value is None:
        return ''
    s = _nfkc(str(value))
    if _zhconv is not None:
        try:
            s = _zhconv.convert(s, 'zh-cn')
        except Exception:
            pass
    s = s.lower().replace('\u2019', "'")
    s = _BRACKET_RE.sub(' ', s)
    s = _punct_to_space(s)
    s = ' '.join(s.split())
    return s


def compact(value: str) -> str:
    return normalize(value).replace(' ', '')


def remove_version_noise(value: str) -> str:
    s = _VERSION_RE.sub(' ', value or '')
    return ' '.join(s.split())


def _canonical_version_token(raw: str) -> str:
    token = ' '.join(raw.split()).strip().rstrip('.')
    table = {
        'live': 'live', '现场': 'live', '现场版': 'live',
        'cover': 'cover', '翻唱': 'cover',
        'instrumental': 'instrumental', 'inst': 'instrumental', 'off vocal': 'instrumental',
        'karaoke': 'instrumental', '伴奏': 'instrumental', '纯伴奏': 'instrumental',
        '和声伴奏': 'instrumental', '纯音乐': 'instrumental', '无人声': 'instrumental', '消音': 'instrumental',
        'remaster': 'remaster', 'remastered': 'remaster',
        'a cappella': 'acapella', 'acapella': 'acapella', '清唱': 'acapella',
        'piano ver': 'piano', 'piano version': 'piano', '钢琴版': 'piano',
        'orchestral': 'orchestral', '交响版': 'orchestral',
        'tv size': 'tv_size', 'tv ver': 'tv_size',
        'dj': 'dj', 'dj版': 'dj',
        'sped up': 'sped_up', '加速版': 'sped_up',
        'slowed': 'slowed', '慢放': 'slowed',
    }
    return table.get(token, token)


def version_tokens(value: str) -> frozenset:
    if not value:
        return frozenset()
    s = _nfkc(str(value)).lower()
    return frozenset(_canonical_version_token(m.group(0)) for m in _VERSION_RE.finditer(s))


def split_artists(value: str) -> List[str]:
    if not value:
        return []
    parts = [p.strip() for p in _ARTIST_SPLIT_RE.split(str(value))]
    seen = set()
    out = []
    for p in parts:
        if not p:
            continue
        k = compact(p)
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


class PreparedText:
    __slots__ = ('normalized', 'compact', 'tokens')

    def __init__(self, value: str):
        self.normalized = normalize(value)
        self.compact = self.normalized.replace(' ', '')
        self.tokens = frozenset(t for t in self.normalized.split(' ') if t)


def _levenshtein(a: str, b: str) -> int:
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a):
        current = [i + 1]
        for j, cb in enumerate(b):
            current.append(min(current[j] + 1, previous[j + 1] + 1,
                               previous[j] + (0 if ca == cb else 1)))
        previous = current
    return previous[-1]


def _dice(left: frozenset, right: frozenset) -> float:
    if not left or not right:
        return 0.0
    inter = len(left & right)
    return 2.0 * inter / (len(left) + len(right))


def similarity_prepared(left: PreparedText, right: PreparedText) -> float:
    if left.normalized == right.normalized or left.compact == right.compact:
        return 1.0
    if not left.compact or not right.compact:
        return 0.0
    a, b = left.compact, right.compact
    edit = 1.0 - _levenshtein(a, b) / float(max(len(a), len(b)))
    token_dice = _dice(left.tokens, right.tokens)
    contains = 0.0
    if a in b or b in a:
        contains = 0.78 + 0.22 * min(len(a), len(b)) / float(max(len(a), len(b)))
    value = max(contains, edit * 0.75 + token_dice * 0.25)
    return max(0.0, min(1.0, value))


def similarity(left: Optional[str], right: Optional[str]) -> float:
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    return similarity_prepared(PreparedText(left), PreparedText(right))


# ---------------------------------------------------------------------------
# 模型
# ---------------------------------------------------------------------------

@dataclass
class LyricWord:
    start_ms: int
    end_ms: int
    text: str


@dataclass
class LyricLine:
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    text: str = ''
    words: List[LyricWord] = field(default_factory=list)
    translation: Optional[str] = None
    romanization: Optional[str] = None
    background: bool = False
    agent: Optional[str] = None
    source_credit: bool = False

    def effective_end_ms(self) -> Optional[int]:
        if self.end_ms is not None:
            return self.end_ms
        if self.words:
            return max(w.end_ms for w in self.words)
        return None


@dataclass
class LyricsDocument:
    source: str
    format: str  # TTML / QRC / KRC / YRC / LRC / PLAIN
    lines: List[LyricLine]
    metadata: Dict[str, List[str]] = field(default_factory=dict)
    raw_ttml: Optional[str] = None

    @property
    def is_instrumental(self) -> bool:
        return is_instrumental_lines(self.lines)

    @property
    def quality(self) -> int:
        return classify_granularity(self.lines)


@dataclass
class LyricsCandidate:
    source: str
    remote_id: str
    title: str
    artists: List[str] = field(default_factory=list)
    album: str = ''
    duration_ms: Optional[int] = None
    quality_hint: Optional[int] = None
    external_ids: Dict[str, str] = field(default_factory=dict)
    context: Dict[str, str] = field(default_factory=dict)
    metadata: Dict[str, List[str]] = field(default_factory=dict)
    cover_url: str = ''


@dataclass
class TrackQuery:
    title: str
    artists: List[str] = field(default_factory=list)
    album: str = ''
    album_artists: List[str] = field(default_factory=list)
    duration_ms: Optional[int] = None
    external_ids: Dict[str, str] = field(default_factory=dict)

    def search_queries(self) -> List[str]:
        clean_title = remove_version_noise(self.title).strip()
        artist_text = ' '.join(a for a in self.artists if a)
        candidates = [
            ' '.join(x for x in (self.title, artist_text, self.album) if x),
            ' '.join(x for x in (self.title, artist_text) if x),
            ' '.join(x for x in (clean_title, artist_text) if x),
            ' '.join(x for x in (clean_title, self.album) if x),
            clean_title,
        ]
        seen = []
        for c in candidates:
            c = c.strip()
            if c and c not in seen:
                seen.append(c)
        return seen


# ---------------------------------------------------------------------------
# 粒度 / 纯音乐分类
# ---------------------------------------------------------------------------

_INSTRUMENTAL_NOTICES = {
    '纯音乐', '纯音乐请欣赏', '纯音乐敬请欣赏', '此歌曲为纯音乐', '本歌曲为纯音乐',
    '此歌曲为纯音乐请欣赏', '本歌曲为纯音乐请欣赏',
    '此歌曲为没有填词的纯音乐请您欣赏', '此歌曲为没有填词的纯音乐请欣赏',
    '没有填词的纯音乐请欣赏', 'instrumental', 'instrumentalmusic', 'instrumentalpleaseenjoy',
    'instrumentalmusicpleaseenjoy', 'thisisaninstrumental', 'thisisaninstrumentalpleaseenjoy',
}


def _instrumental_normalize(text: str) -> str:
    s = _nfkc(text).lower()
    for a, b in (('純', '纯'), ('樂', '乐'), ('賞', '赏'), ('為', '为'), ('詞', '词'),
                 ('沒', '没'), ('請', '请')):
        s = s.replace(a, b)
    return ''.join(ch for ch in s if ch.isalnum())


def is_instrumental_lines(lines: List[LyricLine]) -> bool:
    texts = []
    for line in lines:
        if line.source_credit:
            continue
        for t in (line.text, line.translation, line.romanization):
            if t:
                texts.append(t)
    if not texts:
        return False
    return all(_instrumental_normalize(t) in _INSTRUMENTAL_NOTICES for t in texts)


def has_valid_word_timing(line: LyricLine) -> bool:
    if not line.words:
        return False
    for w in line.words:
        if w.start_ms > w.end_ms:
            return False
    for a, b in zip(line.words, line.words[1:]):
        if a.start_ms > b.start_ms or a.end_ms > b.end_ms:
            return False
    return True


def classify_granularity(lines: List[LyricLine]) -> int:
    primary = [l for l in lines if not l.background and not l.source_credit and l.text.strip()]
    if not primary:
        return QUALITY_PLAIN
    timed = [l for l in primary if l.start_ms is not None]
    if not timed:
        return QUALITY_PLAIN
    word_timed = [l for l in timed if has_valid_word_timing(l)]
    if len(word_timed) * 10 < len(timed) * 8:
        return QUALITY_LINE_SYNCED
    return QUALITY_KARAOKE_SYNCED


# ---------------------------------------------------------------------------
# 录音匹配（MatchEngine）
# ---------------------------------------------------------------------------

RELAXED_TITLE = 0.78
MIN_TITLE = 0.84
STRONG_TITLE = 0.90
MIN_ARTIST = 0.72
STRONG_ARTIST = 0.88
MIN_ALBUM = 0.78
STRONG_ALBUM = 0.82
MIN_TOTAL = 0.80
MIN_TITLE_ALBUM_TOTAL = 0.82
MIN_DURATION = 0.60
MIN_GAP = 0.04
SAME_RECORDING_DURATION_TOLERANCE_MS = 3000

_ISRC_RE = re.compile(r'^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$')

_OWN_PLATFORM_KEYS = {
    'NETEASE': {'ncmmusicid', 'neteaseid'},
    'QQ': {'qqmusicid', 'qqmusicmid'},
    'KUGOU': {'kugouhash'},
    'KUWO': {'kuwoid'},
    'APPLE': {'applemusicid'},
}


@dataclass
class CandidateScore:
    candidate: LyricsCandidate
    score: float
    title_score: float
    artist_score: Optional[float]
    album_score: Optional[float]
    duration_score: Optional[float]
    version_conflict: bool
    artist_conflict: bool = False
    same_recording: bool = False
    isrc_match: bool = False
    isrc_conflict: bool = False
    platform_id_match: bool = False
    platform_id_conflict: bool = False

    @property
    def passes_automatic_gate(self) -> bool:
        if self.version_conflict or self.isrc_conflict or self.platform_id_conflict:
            return False
        if self.duration_score is not None and self.duration_score < MIN_DURATION:
            return False
        if self.same_recording and self.title_score >= STRONG_TITLE:
            return True
        if self.artist_conflict:
            return False
        title_and_artist = (self.title_score >= MIN_TITLE and self.artist_score is not None
                            and self.artist_score >= MIN_ARTIST and self.score >= MIN_TOTAL)
        title_and_album = (self.title_score >= STRONG_TITLE and self.album_score is not None
                           and self.album_score >= MIN_ALBUM and self.score >= MIN_TITLE_ALBUM_TOTAL)
        corroborated = (self.title_score >= RELAXED_TITLE and self.artist_score is not None
                        and self.artist_score >= STRONG_ARTIST and self.album_score is not None
                        and self.album_score >= STRONG_ALBUM and self.score >= MIN_TOTAL)
        return title_and_artist or title_and_album or corroborated


@dataclass
class MatchDecision:
    winner: Optional[CandidateScore]
    ranked: List[CandidateScore]
    ambiguous: bool


def _normalize_isrc(ids: Dict[str, str]) -> Optional[str]:
    for k, v in (ids or {}).items():
        if k.lower() == 'isrc' and v:
            s = re.sub(r'[\s-]+', '', str(v)).upper()
            if _ISRC_RE.match(s):
                return s
    return None


def _duration_similarity(local: Optional[int], remote: Optional[int]) -> Optional[float]:
    if local is None or remote is None or local <= 0 or remote <= 0:
        return None
    diff = abs(int(local) - int(remote))
    if diff <= 1500:
        return 1.0
    if diff <= 3000:
        return 0.85
    if diff <= 5000:
        return 0.60
    if diff <= 8000:
        return 0.30
    return 0.0


def _artist_similarity(query: TrackQuery, candidate: LyricsCandidate) -> Optional[float]:
    local = []
    seen = set()
    for a in list(query.artists) + list(query.album_artists):
        k = compact(a)
        if k and k not in seen:
            seen.add(k)
            local.append(PreparedText(a))
    remote = [PreparedText(a) for a in candidate.artists if a]
    if not local or not remote:
        return None
    local_coverage = sum(max(similarity_prepared(l, r) for r in remote) for l in local) / len(local)
    remote_coverage = sum(max(similarity_prepared(l, r) for l in local) for r in remote) / len(remote)
    strongest = max(similarity_prepared(l, r) for l in local for r in remote)
    balanced = min(local_coverage, remote_coverage) * 0.35 + max(local_coverage, remote_coverage) * 0.65
    return max(0.0, min(1.0, max(strongest * 0.85, balanced)))


def _same_metadata(left: LyricsCandidate, right: LyricsCandidate) -> bool:
    same_title_artists = (
        compact(left.title) == compact(right.title)
        and {compact(a) for a in left.artists} == {compact(a) for a in right.artists}
    )
    same_album = compact(left.album) == compact(right.album)
    same_duration = (left.duration_ms is not None and right.duration_ms is not None
                     and abs(left.duration_ms - right.duration_ms) <= SAME_RECORDING_DURATION_TOLERANCE_MS)
    return same_title_artists and (same_album or same_duration)


def score_candidate(query: TrackQuery, candidate: LyricsCandidate) -> CandidateScore:
    title = similarity(query.title, candidate.title)
    artist = _artist_similarity(query, candidate)
    album = None
    if query.album and candidate.album:
        album = similarity(query.album, candidate.album)
    duration = _duration_similarity(query.duration_ms, candidate.duration_ms)

    components = [(title, 0.55)]
    if artist is not None:
        components.append((artist, 0.30))
    if album is not None:
        components.append((album, 0.10))
    if duration is not None:
        components.append((duration, 0.20))
    total_weight = sum(w for _, w in components)
    raw = sum(v * w for v, w in components) / total_weight

    local_versions = set(version_tokens(query.title)) | set(version_tokens(query.album))
    remote_versions = set(version_tokens(candidate.title)) | set(version_tokens(candidate.album))
    version_conflict = local_versions != remote_versions and bool(local_versions or remote_versions)

    artist_conflict = False
    if len(query.artists) >= 2 and len(candidate.artists) >= 2:
        for local in query.artists:
            if not any(similarity(local, remote) >= MIN_ARTIST for remote in candidate.artists):
                artist_conflict = True
                break

    local_isrc = _normalize_isrc(query.external_ids)
    remote_isrc = _normalize_isrc(candidate.external_ids)
    isrc_match = bool(local_isrc and remote_isrc and local_isrc == remote_isrc)
    isrc_conflict = bool(local_isrc and remote_isrc and local_isrc != remote_isrc)

    platform_id_match = False
    for platform, ident in (query.external_ids or {}).items():
        if platform.lower() == 'isrc' or not ident:
            continue
        for key, remote_id in (candidate.external_ids or {}).items():
            if key.lower() == platform.lower() and remote_id == ident:
                platform_id_match = True
                break
        if platform_id_match:
            break

    strict_keys = set(_OWN_PLATFORM_KEYS.get(candidate.source, set())) | {'serviceid'}
    platform_id_conflict = False
    for platform, ident in (query.external_ids or {}).items():
        key = platform.lower()
        if key in strict_keys and ident:
            for remote_key, remote_id in (candidate.external_ids or {}).items():
                if remote_key.lower() == key and remote_id and remote_id != ident:
                    platform_id_conflict = True
                    break
        if platform_id_conflict:
            break

    same_recording = (not isrc_conflict and not platform_id_conflict
                      and (platform_id_match or isrc_match))
    penalized = version_conflict or artist_conflict or isrc_conflict or platform_id_conflict

    return CandidateScore(
        candidate=candidate,
        score=(raw - 0.25) if penalized else raw,
        title_score=title,
        artist_score=artist,
        album_score=album,
        duration_score=duration,
        version_conflict=version_conflict,
        artist_conflict=artist_conflict,
        same_recording=same_recording,
        isrc_match=isrc_match,
        isrc_conflict=isrc_conflict,
        platform_id_match=platform_id_match,
        platform_id_conflict=platform_id_conflict,
    )


def _rank_key(cs: CandidateScore):
    return (not cs.same_recording, -cs.score, cs.candidate.remote_id)


def decide(query: TrackQuery, candidates: List[LyricsCandidate],
           accepts=None) -> MatchDecision:
    if accepts is None:
        accepts = lambda cs: cs.passes_automatic_gate  # noqa: E731
    if not query.title or (not query.artists and not query.album):
        return MatchDecision(None, [], False)
    scored = [score_candidate(query, c) for c in candidates]
    eligible = sorted([s for s in scored if accepts(s)], key=_rank_key)
    rejected = sorted([s for s in scored if not accepts(s)], key=_rank_key)
    ranked = eligible + rejected
    if not eligible:
        return MatchDecision(None, ranked, False)
    best = eligible[0]
    second = None
    for s in eligible[1:]:
        if not _same_metadata(best.candidate, s.candidate):
            second = s
            break
    ambiguous = bool(second is not None and not best.same_recording
                     and (best.score - second.score) < MIN_GAP)
    return MatchDecision(None if ambiguous else best, ranked, ambiguous)


# ---------------------------------------------------------------------------
# 歌词质量画像与排序（LyricsQualityRanking）
# ---------------------------------------------------------------------------

DURATION_OVERRUN_TOLERANCE_MS = 15000
MIN_COMPLETE_DURATION_MS = 60000
MIN_COMPLETE_LINES = 4
MIN_COMPLETE_CHARS = 20
MIN_COMPLETE_SPAN_RATIO = 0.30
HEALTHY_SPAN_RATIO = 0.55
MAX_HEALTHY_ANOMALY_RATE = 0.10
MATCH_SCORE_TIE_EPSILON = 0.01

_RUBY_ROLE_RE = re.compile(r"""(?i)(?:^|[\s:])role\s*=\s*["']x-rt(?:-(?:before|after))?["']""")


@dataclass
class LyricsQualityProfile:
    quality: int
    has_real_lyrics: bool
    timeline_healthy: bool
    body_complete: bool
    span_healthy: bool
    timing_coverage_bucket: int
    end_timing_coverage_bucket: int
    anomaly_bucket: int
    structural_richness: int
    secondary_richness: int
    secondary_coverage_bucket: int
    has_background_vocals: bool
    has_duet: bool
    has_ruby: bool
    has_translation: bool
    has_romanization: bool
    needs_translation: bool
    needs_romanization: bool
    timing_anomaly_count: int
    timing_coverage: float
    end_timing_coverage: float
    line_count: int
    char_count: int
    span_ratio: Optional[float]

    @property
    def secondary_satisfied(self) -> bool:
        return ((not self.needs_translation or self.has_translation)
                and (not self.needs_romanization or self.has_romanization))

    @property
    def is_sufficiently_good(self) -> bool:
        return (self.has_real_lyrics
                and self.quality == QUALITY_KARAOKE_SYNCED
                and self.timeline_healthy
                and self.body_complete
                and self.span_healthy
                and self.timing_anomaly_count == 0
                and self.timing_coverage >= 0.95
                and self.end_timing_coverage >= 0.90
                and self.secondary_satisfied)

    @property
    def is_absolute_ceiling(self) -> bool:
        return (self.is_sufficiently_good
                and self.timing_coverage_bucket == 20
                and self.end_timing_coverage_bucket == 10
                and self.structural_richness == 3
                and self.secondary_richness == 2
                and self.secondary_coverage_bucket == 4)


@dataclass
class RankedLyric:
    profile: LyricsQualityProfile
    match_score: float
    same_recording: bool
    source: str


def _covers_line_text(line: LyricLine) -> bool:
    line_chars = sum(1 for ch in line.text if not ch.isspace())
    if line_chars == 0:
        return True
    word_chars = sum(sum(1 for ch in w.text if not ch.isspace()) for w in line.words)
    return word_chars * 10 >= line_chars * 8


def _script_needs(lines: List[LyricLine]) -> Tuple[bool, bool]:
    han = kana_hangul = latin = 0
    for line in lines:
        for ch in line.text:
            cp = ord(ch)
            if 0x3040 <= cp <= 0x30FF or 0x31F0 <= cp <= 0x31FF or 0xAC00 <= cp <= 0xD7AF \
                    or 0x1100 <= cp <= 0x11FF or 0x3130 <= cp <= 0x318F:
                kana_hangul += 1
            elif 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF:
                han += 1
            elif ('A' <= ch <= 'Z') or ('a' <= ch <= 'z'):
                latin += 1
    total = han + kana_hangul + latin
    if total == 0:
        return (False, False)
    if kana_hangul >= 3 and kana_hangul * 10 >= total:
        return (True, True)
    if latin * 2 > total and han * 4 < total:
        return (True, False)
    return (False, False)


def quality_profile(document: LyricsDocument, track_duration_ms: Optional[int] = None) -> LyricsQualityProfile:
    lines = document.lines
    primary = [l for l in lines if not l.background and not l.source_credit and l.text.strip()]
    quality = document.quality
    has_real_lyrics = bool(primary) and not document.is_instrumental
    line_count = len(primary)
    char_count = sum(sum(1 for ch in l.text if not ch.isspace()) for l in primary)
    timed_primary = [l for l in primary if l.start_ms is not None]
    valid_duration = track_duration_ms if (track_duration_ms and track_duration_ms > 0) else None

    anomaly_count = 0
    has_severe_anomaly = False
    previous_start = None
    total_words = 0
    positive_duration_words = 0
    valid_karaoke_lines = 0
    valid_line_timed_lines = 0
    valid_end_lines = 0

    for line in primary:
        start = line.start_ms
        end = line.effective_end_ms()
        if start is not None:
            if start < 0:
                anomaly_count += 1
                has_severe_anomaly = True
            else:
                valid_line_timed_lines += 1
            if previous_start is not None and start < previous_start:
                anomaly_count += 1
                has_severe_anomaly = True
            previous_start = max(previous_start if previous_start is not None else start, start)
            if valid_duration is not None and start > valid_duration + DURATION_OVERRUN_TOLERANCE_MS:
                anomaly_count += 1
                has_severe_anomaly = True
        if end is not None:
            if end < 0:
                anomaly_count += 1
                has_severe_anomaly = True
            elif start is not None and end < start:
                anomaly_count += 1
                has_severe_anomaly = True
            elif start is not None and end >= start:
                valid_end_lines += 1
            if valid_duration is not None and end > valid_duration + DURATION_OVERRUN_TOLERANCE_MS:
                anomaly_count += 1
                has_severe_anomaly = True
        if line.words:
            words_valid = has_valid_word_timing(line)
            negative_word = any(w.start_ms < 0 or w.end_ms < 0 for w in line.words)
            overrun_word = valid_duration is not None and any(
                w.end_ms > valid_duration + DURATION_OVERRUN_TOLERANCE_MS for w in line.words)
            if (not words_valid) or negative_word or overrun_word:
                anomaly_count += 1
                if negative_word or overrun_word:
                    has_severe_anomaly = True
            for w in line.words:
                total_words += 1
                if w.end_ms > w.start_ms:
                    positive_duration_words += 1
            if words_valid and not negative_word and not overrun_word and _covers_line_text(line):
                valid_karaoke_lines += 1

    degenerate_karaoke = (quality == QUALITY_KARAOKE_SYNCED and total_words >= 4
                          and positive_duration_words * 2 < total_words)
    if degenerate_karaoke:
        anomaly_count += 1
        has_severe_anomaly = True

    if line_count == 0 or quality == QUALITY_PLAIN:
        timing_coverage = 0.0
    elif quality == QUALITY_KARAOKE_SYNCED:
        timing_coverage = valid_karaoke_lines / float(line_count)
    else:
        timing_coverage = valid_line_timed_lines / float(line_count)
    timing_coverage = max(0.0, min(1.0, timing_coverage))

    if not timed_primary or quality == QUALITY_PLAIN:
        end_timing_coverage = 0.0
    else:
        end_timing_coverage = valid_end_lines / float(len(timed_primary))
    end_timing_coverage = max(0.0, min(1.0, end_timing_coverage))

    if valid_duration is not None and timed_primary:
        first_start = max(0, min(l.start_ms for l in timed_primary))
        last_end = max(max((l.effective_end_ms() if l.effective_end_ms() is not None else l.start_ms)
                           for l in timed_primary), first_start)
        span_ratio = max(0.0, min(1.2, (last_end - first_start) / float(valid_duration)))
    else:
        span_ratio = None

    anomaly_rate = 0.0 if line_count == 0 else anomaly_count / float(line_count)
    timeline_healthy = (not has_severe_anomaly) and anomaly_rate <= MAX_HEALTHY_ANOMALY_RATE
    if valid_duration is not None and valid_duration >= MIN_COMPLETE_DURATION_MS:
        body_complete = (line_count >= MIN_COMPLETE_LINES and char_count >= MIN_COMPLETE_CHARS
                         and (span_ratio is None or span_ratio >= MIN_COMPLETE_SPAN_RATIO))
    else:
        body_complete = line_count >= 1 and char_count >= 1
    span_healthy = span_ratio is None or span_ratio >= HEALTHY_SPAN_RATIO

    has_background_vocals = any(l.background and not l.source_credit and l.text.strip() for l in lines)
    agents = {l.agent.strip() for l in primary if l.agent and l.agent.strip()}
    has_duet = len(agents) >= 2
    has_ruby = bool(document.raw_ttml and _RUBY_ROLE_RE.search(document.raw_ttml))
    structural_richness = int(has_background_vocals) + int(has_duet) + int(has_ruby)

    secondary_threshold = 1 if line_count == 0 else min(line_count, max(1, (line_count + 3) // 4))
    translation_count = sum(1 for l in primary if l.translation and l.translation.strip())
    romanization_count = sum(1 for l in primary if l.romanization and l.romanization.strip())
    has_translation = translation_count >= secondary_threshold
    has_romanization = romanization_count >= secondary_threshold
    secondary_richness = int(has_translation) + int(has_romanization)
    if line_count == 0 or secondary_richness == 0:
        secondary_coverage = 0.0
    else:
        s = (translation_count / float(line_count) if has_translation else 0.0) + \
            (romanization_count / float(line_count) if has_romanization else 0.0)
        secondary_coverage = max(0.0, min(1.0, s / secondary_richness))

    needs_translation, needs_romanization = _script_needs(primary)

    return LyricsQualityProfile(
        quality=quality,
        has_real_lyrics=has_real_lyrics,
        timeline_healthy=timeline_healthy,
        body_complete=body_complete,
        span_healthy=span_healthy,
        timing_coverage_bucket=max(0, min(20, int(timing_coverage * 20))),
        end_timing_coverage_bucket=max(0, min(10, int(end_timing_coverage * 10))),
        anomaly_bucket=(0 if anomaly_count == 0 else 1 if anomaly_rate <= 0.05
                        else 2 if anomaly_rate <= MAX_HEALTHY_ANOMALY_RATE else 3),
        structural_richness=structural_richness,
        secondary_richness=secondary_richness,
        secondary_coverage_bucket=max(0, min(4, int(secondary_coverage * 4))),
        has_background_vocals=has_background_vocals,
        has_duet=has_duet,
        has_ruby=has_ruby,
        has_translation=has_translation,
        has_romanization=has_romanization,
        needs_translation=needs_translation,
        needs_romanization=needs_romanization,
        timing_anomaly_count=anomaly_count,
        timing_coverage=timing_coverage,
        end_timing_coverage=end_timing_coverage,
        line_count=line_count,
        char_count=char_count,
        span_ratio=span_ratio,
    )


def _cmp_int(a, b):
    return (a > b) - (a < b)


def compare_quality(left: LyricsQualityProfile, right: LyricsQualityProfile) -> int:
    """返回负数表示 left 更好。"""
    keys = [
        (_cmp_int(int(right.has_real_lyrics), int(left.has_real_lyrics))),
        (_cmp_int(int(right.timeline_healthy), int(left.timeline_healthy))),
        (_cmp_int(int(right.body_complete), int(left.body_complete))),
        (_cmp_int(right.quality, left.quality)),
        (_cmp_int(right.timing_coverage_bucket, left.timing_coverage_bucket)),
        (_cmp_int(right.end_timing_coverage_bucket, left.end_timing_coverage_bucket)),
        (_cmp_int(left.anomaly_bucket, right.anomaly_bucket)),
        (_cmp_int(int(right.span_healthy), int(left.span_healthy))),
        (_cmp_int(right.structural_richness, left.structural_richness)),
        (_cmp_int(right.secondary_richness, left.secondary_richness)),
        (_cmp_int(right.secondary_coverage_bucket, left.secondary_coverage_bucket)),
    ]
    for k in keys:
        if k != 0:
            return k
    return 0


def compare_ranked(left: RankedLyric, right: RankedLyric) -> int:
    """返回负数表示 left 排名更靠前。"""
    q = compare_quality(left.profile, right.profile)
    if q != 0:
        return q
    s = _cmp_int(int(right.same_recording), int(left.same_recording))
    if s != 0:
        return s
    diff = right.match_score - left.match_score
    if abs(diff) >= MATCH_SCORE_TIE_EPSILON:
        return 1 if diff > 0 else -1
    return _cmp_int(SOURCE_PRIORITY.get(left.source, 99), SOURCE_PRIORITY.get(right.source, 99))


# ---------------------------------------------------------------------------
# 解码器：LRC
# ---------------------------------------------------------------------------

_LRC_LINE_TIME = re.compile(r'\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]')
_LRC_INLINE_TIME = re.compile(r'<(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?>')
_LRC_META = re.compile(r'^\[([A-Za-z][\w-]*):(.*)\]$')


def _credit_text(value: str) -> Optional[str]:
    """结构化行（JSON {"c":[{"tx":"..."}]}）里提取制作信息。"""
    s = (value or '').strip()
    if not (s.startswith('{') and s.endswith('}')):
        return None
    try:
        root = json.loads(s)
        if not isinstance(root, dict):
            return None
        parts = root.get('c')
        if not isinstance(parts, list):
            return None
        text = ''.join(str(p.get('tx') or '') for p in parts if isinstance(p, dict))
        return text if text.strip() else None
    except Exception:
        return None


def _ms_from_match(m) -> int:
    minutes = int(m.group(1))
    seconds = int(m.group(2))
    frac = (m.group(3) or '').ljust(3, '0')[:3]
    return minutes * 60000 + seconds * 1000 + int(frac)


def parse_lrc(raw: str, source: str) -> LyricsDocument:
    offset = 0
    attributes: Dict[str, List[str]] = {}
    parsed: List[LyricLine] = []
    for raw_line in (raw or '').lstrip('\ufeff').splitlines():
        line = raw_line.rstrip('\r')
        m = _LRC_META.match(line)
        if m:
            key = m.group(1).lower()
            value = m.group(2).strip()
            if key == 'offset':
                try:
                    offset = int(value)
                except ValueError:
                    offset = 0
            attributes.setdefault(key, []).append(value)
            continue
        credit = _credit_text(line)
        if credit:
            attributes.setdefault('credits', []).append(credit)
            continue
        stamps = list(_LRC_LINE_TIME.finditer(line))
        if not stamps:
            if line.strip() and not line.startswith('['):
                parsed.append(LyricLine(text=line))
            continue
        content = line[stamps[-1].end():]
        credit = _credit_text(content)
        if credit:
            attributes.setdefault('credits', []).append(credit)
            continue
        for st in stamps:
            start = _ms_from_match(st) + offset
            words = _parse_inline_words(content, start, offset)
            text = _LRC_INLINE_TIME.sub('', content)
            parsed.append(LyricLine(start_ms=max(0, start), text=text, words=words))

    parsed.sort(key=lambda l: l.start_ms if l.start_ms is not None else 1 << 62)
    completed: List[LyricLine] = []
    for idx, line in enumerate(parsed):
        if line.start_ms is None or line.end_ms is not None:
            completed.append(line)
            continue
        end_ms = None
        if line.words:
            end_ms = max(w.end_ms for w in line.words)
        if end_ms is None:
            for nxt in parsed[idx + 1:]:
                if nxt.start_ms is not None:
                    end_ms = nxt.start_ms
                    break
        completed.append(LyricLine(start_ms=line.start_ms, end_ms=end_ms, text=line.text,
                                   words=line.words, translation=line.translation,
                                   romanization=line.romanization, background=line.background,
                                   agent=line.agent, source_credit=line.source_credit))
    return LyricsDocument(source=source, format='LRC', lines=completed, metadata=attributes)


def _parse_inline_words(content: str, line_start: int, offset: int) -> List[LyricWord]:
    markers = list(_LRC_INLINE_TIME.finditer(content))
    if not markers:
        return []
    pieces: List[Tuple[int, str]] = []
    cursor = 0
    current_start = line_start
    for mk in markers:
        if mk.start() > cursor:
            text = content[cursor:mk.start()]
            if text:
                pieces.append((current_start, text))
        current_start = _ms_from_match(mk) + offset
        cursor = mk.end()
    if cursor < len(content):
        pieces.append((current_start, content[cursor:]))
    words: List[LyricWord] = []
    for idx, (start, text) in enumerate(pieces):
        if not text:
            continue
        end = pieces[idx + 1][0] if idx + 1 < len(pieces) else start + 300
        words.append(LyricWord(max(0, start), max(start, end), text))
    return words


# ---------------------------------------------------------------------------
# 解码器：YRC（网易云逐字）
# ---------------------------------------------------------------------------

_YRC_LINE = re.compile(r'^\[(\d+),(\d+)](.*)$')
_YRC_WORD = re.compile(r'\((\d+),(\d+),\d+\)(.*?)(?=\(\d+,\d+,\d+\)|$)')


def parse_yrc(raw: str, source: str) -> LyricsDocument:
    lines: List[LyricLine] = []
    credits: List[str] = []
    for input_line in (raw or '').splitlines():
        m = _YRC_LINE.match(input_line.strip().lstrip('\ufeff'))
        if not m:
            continue
        start = int(m.group(1))
        duration = int(m.group(2))
        body = m.group(3)
        credit = _credit_text(body.strip())
        if credit:
            credits.append(credit)
            continue
        words = [LyricWord(int(wm.group(1)), int(wm.group(1)) + int(wm.group(2)), wm.group(3))
                 for wm in _YRC_WORD.finditer(body)]
        text = ''.join(w.text for w in words) if words else body
        if text.strip():
            lines.append(LyricLine(start_ms=start, end_ms=start + duration, text=text, words=words))
    meta = {'credits': list(dict.fromkeys(credits))} if credits else {}
    return LyricsDocument(source=source, format='YRC', lines=lines, metadata=meta)


# ---------------------------------------------------------------------------
# 解码器：QRC（QQ 逐字，含 QQ 魔改 DES 解密）
# ---------------------------------------------------------------------------

_QRC_KEY = b'!@#)(*$%123ZXC!@!@#)(NHL'
_QRC_LINE = re.compile(r'^\[(\d+),(\d+)](.*)$')
_QRC_WORD = re.compile(r'(.*?)\((\d+),(\d+)\)')

_QQ_SHIFTS = [1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1]
_QQ_KEY_PERM_C = [56, 48, 40, 32, 24, 16, 8, 0, 57, 49, 41, 33, 25, 17, 9, 1, 58, 50, 42, 34, 26, 18, 10, 2,
                  59, 51, 43, 35]
_QQ_KEY_PERM_D = [62, 54, 46, 38, 30, 22, 14, 6, 61, 53, 45, 37, 29, 21, 13, 5, 60, 52, 44, 36, 28, 20, 12, 4,
                  27, 19, 11, 3]
_QQ_COMPRESSION = [13, 16, 10, 23, 0, 4, 2, 27, 14, 5, 20, 9, 22, 18, 11, 3, 25, 7, 15, 6, 26, 19, 12, 1,
                   40, 51, 30, 36, 46, 54, 29, 39, 50, 44, 32, 47, 43, 48, 38, 55, 33, 52, 45, 41, 49, 35, 28, 31]
_QQ_LEFT_POS = [57, 49, 41, 33, 25, 17, 9, 1, 59, 51, 43, 35, 27, 19, 11, 3, 61, 53, 45, 37, 29, 21, 13, 5,
                63, 55, 47, 39, 31, 23, 15, 7]
_QQ_RIGHT_POS = [56, 48, 40, 32, 24, 16, 8, 0, 58, 50, 42, 34, 26, 18, 10, 2, 60, 52, 44, 36, 28, 20, 12, 4,
                 62, 54, 46, 38, 30, 22, 14, 6]
_QQ_BYTE_ORDER = [3, 2, 1, 0, 7, 6, 5, 4]
_QQ_SBOX = [
    [14, 4, 13, 1, 2, 15, 11, 8, 3, 10, 6, 12, 5, 9, 0, 7, 0, 15, 7, 4, 14, 2, 13, 1, 10, 6, 12, 11, 9, 5, 3, 8,
     4, 1, 14, 8, 13, 6, 2, 11, 15, 12, 9, 7, 3, 10, 5, 0, 15, 12, 8, 2, 4, 9, 1, 7, 5, 11, 3, 14, 10, 0, 6, 13],
    [15, 1, 8, 14, 6, 11, 3, 4, 9, 7, 2, 13, 12, 0, 5, 10, 3, 13, 4, 7, 15, 2, 8, 15, 12, 0, 1, 10, 6, 9, 11, 5,
     0, 14, 7, 11, 10, 4, 13, 1, 5, 8, 12, 6, 9, 3, 2, 15, 13, 8, 10, 1, 3, 15, 4, 2, 11, 6, 7, 12, 0, 5, 14, 9],
    [10, 0, 9, 14, 6, 3, 15, 5, 1, 13, 12, 7, 11, 4, 2, 8, 13, 7, 0, 9, 3, 4, 6, 10, 2, 8, 5, 14, 12, 11, 15, 1,
     13, 6, 4, 9, 8, 15, 3, 0, 11, 1, 2, 12, 5, 10, 14, 7, 1, 10, 13, 0, 6, 9, 8, 7, 4, 15, 14, 3, 11, 5, 2, 12],
    [7, 13, 14, 3, 0, 6, 9, 10, 1, 2, 8, 5, 11, 12, 4, 15, 13, 8, 11, 5, 6, 15, 0, 3, 4, 7, 2, 12, 1, 10, 14, 9,
     10, 6, 9, 0, 12, 11, 7, 13, 15, 1, 3, 14, 5, 2, 8, 4, 3, 15, 0, 6, 10, 10, 13, 8, 9, 4, 5, 11, 12, 7, 2, 14],
    [2, 12, 4, 1, 7, 10, 11, 6, 8, 5, 3, 15, 13, 0, 14, 9, 14, 11, 2, 12, 4, 7, 13, 1, 5, 0, 15, 10, 3, 9, 8, 6,
     4, 2, 1, 11, 10, 13, 7, 8, 15, 9, 12, 5, 6, 3, 0, 14, 11, 8, 12, 7, 1, 14, 2, 13, 6, 15, 0, 9, 10, 4, 5, 3],
    [12, 1, 10, 15, 9, 2, 6, 8, 0, 13, 3, 4, 14, 7, 5, 11, 10, 15, 4, 2, 7, 12, 9, 5, 6, 1, 13, 14, 0, 11, 3, 8,
     9, 14, 15, 5, 2, 8, 12, 3, 7, 0, 4, 10, 1, 13, 11, 6, 4, 3, 2, 12, 9, 5, 15, 10, 11, 14, 1, 7, 6, 0, 8, 13],
    [4, 11, 2, 14, 15, 0, 8, 13, 3, 12, 9, 7, 5, 10, 6, 1, 13, 0, 11, 7, 4, 9, 1, 10, 14, 3, 5, 12, 2, 15, 8, 6,
     1, 4, 11, 13, 12, 3, 7, 14, 10, 15, 6, 8, 0, 5, 9, 2, 6, 11, 13, 8, 1, 4, 10, 7, 9, 5, 0, 15, 14, 2, 3, 12],
    [13, 2, 8, 4, 6, 15, 11, 1, 10, 9, 3, 14, 5, 0, 12, 7, 1, 15, 13, 8, 10, 3, 7, 4, 12, 5, 6, 11, 0, 14, 9, 2,
     7, 11, 4, 1, 9, 12, 14, 2, 0, 6, 10, 13, 15, 3, 5, 8, 2, 1, 14, 7, 4, 10, 8, 13, 15, 12, 9, 0, 3, 5, 6, 11],
]
_QQ_PERM_POS = [15, 6, 19, 20, 28, 11, 27, 16, 0, 14, 22, 25, 4, 17, 30, 9,
                1, 7, 23, 13, 31, 26, 2, 8, 18, 12, 29, 5, 21, 10, 3, 24]
_M32 = 0xFFFFFFFF


def _qq_bit_num(data: bytes, bit: int, shift: int) -> int:
    index = bit // 32 * 4 + 3 - (bit % 32) // 8
    return ((((data[index] & 0xFF) >> (7 - bit % 8)) & 1) << shift) & _M32


def _qq_bit_intr(value: int, bit: int, shift: int) -> int:
    return (((value >> (31 - bit)) & 1) << shift) & 0xFF


def _qq_bit_int_l(value: int, bit: int, shift: int) -> int:
    return (((value << bit) & 0x80000000) >> shift) & _M32


def _qq_sbox_bit(value: int) -> int:
    return (value & 0x20) | ((value & 0x1F) >> 1) | ((value & 1) << 4)


def _qq_function(inp: int, key: List[int]) -> int:
    t1 = (_qq_bit_int_l(inp, 31, 0) | ((inp & 0xF0000000) >> 1) | _qq_bit_int_l(inp, 4, 5)
          | _qq_bit_int_l(inp, 3, 6) | ((inp & 0x0F000000) >> 3) | _qq_bit_int_l(inp, 8, 11)
          | _qq_bit_int_l(inp, 7, 12) | ((inp & 0x00F00000) >> 5) | _qq_bit_int_l(inp, 12, 17)
          | _qq_bit_int_l(inp, 11, 18) | ((inp & 0x000F0000) >> 7) | _qq_bit_int_l(inp, 16, 23)) & _M32
    t2 = (_qq_bit_int_l(inp, 15, 0) | ((inp & 0x0000F000) << 15) | _qq_bit_int_l(inp, 20, 5)
          | _qq_bit_int_l(inp, 19, 6) | ((inp & 0x00000F00) << 13) | _qq_bit_int_l(inp, 24, 11)
          | _qq_bit_int_l(inp, 23, 12) | ((inp & 0x000000F0) << 11) | _qq_bit_int_l(inp, 28, 17)
          | _qq_bit_int_l(inp, 27, 18) | ((inp & 0x0000000F) << 9) | _qq_bit_int_l(inp, 0, 23)) & _M32
    large = [(t1 >> 24) & 0xFF, (t1 >> 16) & 0xFF, (t1 >> 8) & 0xFF,
             (t2 >> 24) & 0xFF, (t2 >> 16) & 0xFF, (t2 >> 8) & 0xFF]
    for i in range(6):
        large[i] ^= key[i]

    def val(box: int, six: int) -> int:
        return _QQ_SBOX[box][_qq_sbox_bit(six) & 0x3F]

    state = ((val(0, large[0] >> 2) << 28)
             | (val(1, ((large[0] & 3) << 4) | (large[1] >> 4)) << 24)
             | (val(2, ((large[1] & 15) << 2) | (large[2] >> 6)) << 20)
             | (val(3, large[2] & 63) << 16)
             | (val(4, (large[3] & 0xFF) >> 2) << 12)
             | (val(5, ((large[3] & 3) << 4) | (large[4] >> 4)) << 8)
             | (val(6, ((large[4] & 15) << 2) | (large[5] >> 6)) << 4)
             | val(7, large[5] & 63)) & _M32
    permuted = 0
    for index, position in enumerate(_QQ_PERM_POS):
        permuted |= _qq_bit_int_l(state, position, index)
    return permuted & _M32


def _qq_key_schedule(key8: bytes, schedule: List[List[int]], decrypt: bool) -> None:
    c = 0
    d = 0
    for index in range(28):
        c |= _qq_bit_num(key8, _QQ_KEY_PERM_C[index], 31 - index)
        d |= _qq_bit_num(key8, _QQ_KEY_PERM_D[index], 31 - index)
    for rnd in range(16):
        shift = _QQ_SHIFTS[rnd]
        c = (((c << shift) & _M32) | (c >> (28 - shift))) & 0xFFFFFFF0
        d = (((d << shift) & _M32) | (d >> (28 - shift))) & 0xFFFFFFF0
        target = 15 - rnd if decrypt else rnd
        row = [0] * 6
        for index in range(24):
            row[index // 8] |= _qq_bit_intr(c, _QQ_COMPRESSION[index], 7 - index % 8)
        for index in range(24, 48):
            row[index // 8] |= _qq_bit_intr(d, _QQ_COMPRESSION[index] - 27, 7 - index % 8)
        schedule[target] = row


def _qq_crypt(block: bytes, key: List[List[int]]) -> bytes:
    left = 0
    right = 0
    for index in range(32):
        left |= _qq_bit_num(block, _QQ_LEFT_POS[index], 31 - index)
        right |= _qq_bit_num(block, _QQ_RIGHT_POS[index], 31 - index)
    state = [left & _M32, right & _M32]
    for rnd in range(15):
        tmp = state[1]
        state[1] = _qq_function(state[1], key[rnd]) ^ state[0]
        state[0] = tmp
    state[0] = _qq_function(state[1], key[15]) ^ state[0]
    out = bytearray(8)
    for group in range(8):
        base = 7 - group
        value = 0
        for pair in range(4):
            value |= _qq_bit_intr(state[1], base + pair * 8, 7 - pair * 2)
            value |= _qq_bit_intr(state[0], base + pair * 8, 6 - pair * 2)
        out[_QQ_BYTE_ORDER[group]] = value & 0xFF
    return bytes(out)


def qq_des_decrypt(data: bytes, key: bytes = _QRC_KEY) -> bytes:
    if len(data) % 8 != 0 or len(key) != 24:
        raise ValueError('invalid QQ DES input')
    schedule = [[[0] * 6 for _ in range(16)] for _ in range(3)]
    _qq_key_schedule(key[0:8], schedule[2], True)
    _qq_key_schedule(key[8:16], schedule[1], False)
    _qq_key_schedule(key[16:24], schedule[0], True)
    out = bytearray()
    for offset in range(0, len(data), 8):
        block = bytes(data[offset:offset + 8])
        block = _qq_crypt(block, schedule[0])
        block = _qq_crypt(block, schedule[1])
        block = _qq_crypt(block, schedule[2])
        out += block
    return bytes(out)


def qrc_decrypt_hex(content: str) -> str:
    encrypted = bytes.fromhex(content.strip())
    if len(encrypted) % 8 != 0:
        raise ValueError('Invalid QRC block length')
    decrypted = qq_des_decrypt(encrypted, _QRC_KEY)
    try:
        text = zlib.decompress(decrypted).decode('utf-8', 'replace')
    except Exception:
        text = zlib.decompress(decrypted, -15).decode('utf-8', 'replace')
    return text.lstrip('\ufeff')


def _qrc_extract(raw: str) -> str:
    s = raw or ''
    if '<?xml' not in s and not s.lstrip().startswith('<Qrc'):
        return s
    m = re.search(r'\bLyricContent="(.*)"\s*/>\s*</LyricInfo>', s, re.S)
    if m:
        return _xml_unescape(m.group(1))
    try:
        root = ET.fromstring(s)
        for node in root.iter():
            if node.tag.endswith('Lyric_1') and node.attrib.get('LyricContent'):
                return node.attrib['LyricContent']
    except Exception:
        pass
    return s


def _xml_unescape(value: str) -> str:
    def hexrep(m):
        return chr(int(m.group(1), 16))
    def decrep(m):
        return chr(int(m.group(1)))
    value = re.sub(r'&#x([0-9a-fA-F]+);', hexrep, value)
    value = re.sub(r'&#(\d+);', decrep, value)
    return (value.replace('&quot;', '"').replace('&apos;', "'")
            .replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&'))


def parse_qrc(raw: str, source: str) -> LyricsDocument:
    content = _qrc_extract(raw)
    lines: List[LyricLine] = []
    for input_line in content.splitlines():
        m = _QRC_LINE.match(input_line.strip())
        if not m:
            continue
        line_start = int(m.group(1))
        line_duration = int(m.group(2))
        body = m.group(3)
        words = []
        for wm in _QRC_WORD.finditer(body):
            st = int(wm.group(2))
            words.append(LyricWord(st, st + int(wm.group(3)), wm.group(1)))
        text = ''.join(w.text for w in words) if words else body
        lines.append(LyricLine(start_ms=line_start, end_ms=line_start + line_duration, text=text, words=words))
    if lines:
        return LyricsDocument(source=source, format='QRC', lines=lines)
    doc = parse_lrc(content, source)
    doc.format = 'QRC'
    return doc


# ---------------------------------------------------------------------------
# 解码器：KRC（酷狗逐字）
# ---------------------------------------------------------------------------

_KRC_KEY = bytes([0x40, 0x47, 0x61, 0x77, 0x5E, 0x32, 0x74, 0x47,
                  0x51, 0x36, 0x31, 0x2D, 0xCE, 0xD2, 0x6E, 0x69])
_KRC_LINE = re.compile(r'^\[(\d+),(\d+)](.*)$')
_KRC_WORD = re.compile(r'<(\d+),(\d+),\d+>(.*?)(?=<\d+,\d+,\d+>|$)', re.S)
_KRC_LANG = re.compile(r'\[language:([^\]]+)]')


def krc_decrypt_base64(content: str) -> str:
    encrypted = base64.b64decode(content)
    if len(encrypted) <= 4 or encrypted[:4] != b'krc1':
        raise ValueError('Invalid KRC header')
    compressed = bytearray(encrypted[4:])
    for i in range(len(compressed)):
        compressed[i] ^= _KRC_KEY[i % len(_KRC_KEY)]
    text = zlib.decompress(bytes(compressed), -15).decode('utf-8', 'replace')
    return text.lstrip('\ufeff')


def _krc_language_track(raw: str, kind: int) -> List[str]:
    m = _KRC_LANG.search(raw)
    if not m:
        return []
    try:
        data = json.loads(base64.b64decode(m.group(1)).decode('utf-8', 'replace'))
        content = data.get('content') or []
        track = next((c for c in content if isinstance(c, dict) and c.get('type') == kind), None)
        if not track:
            return []
        out = []
        for row in track.get('lyricContent') or []:
            if isinstance(row, list):
                out.append(''.join(str(x) for x in row if x is not None))
            elif isinstance(row, str):
                out.append(row)
            else:
                out.append('')
        return out
    except Exception:
        return []


def parse_krc(raw: str, source: str) -> LyricsDocument:
    translations = _krc_language_track(raw, 1)
    romanizations = _krc_language_track(raw, 0)
    lines: List[LyricLine] = []
    for input_line in raw.splitlines():
        m = _KRC_LINE.match(input_line.strip())
        if not m:
            continue
        line_start = int(m.group(1))
        line_duration = int(m.group(2))
        words = []
        for wm in _KRC_WORD.finditer(m.group(3)):
            off = int(wm.group(1))
            dur = int(wm.group(2))
            words.append(LyricWord(line_start + off, line_start + off + dur, wm.group(3)))
        text = ''.join(w.text for w in words) if words else m.group(3)
        idx = len(lines)
        tr = translations[idx] if idx < len(translations) else None
        ro = romanizations[idx] if idx < len(romanizations) else None
        lines.append(LyricLine(start_ms=line_start, end_ms=line_start + line_duration, text=text, words=words,
                               translation=tr if (tr and tr.strip()) else None,
                               romanization=ro if (ro and ro.strip()) else None))
    return LyricsDocument(source=source, format='KRC', lines=lines)


# ---------------------------------------------------------------------------
# 解码器：酷我 LRCX / LRC（newlyric.kuwo.cn）
# ---------------------------------------------------------------------------

_KUWO_XOR = b'yeelion'
_KUWO_KEY_RE = re.compile(r'^\[kuwo:(\d+)]', re.I)
_KUWO_OFFSET_RE = re.compile(r'^\[offset:(-?\d+)]', re.I)
_KUWO_LINE_RE = re.compile(r'^\[(\d+):(\d{2})(?:\.(\d{1,3}))?](.*)$')
_KUWO_WORD_RE = re.compile(r'<(-?\d+),(-?\d+)>([^<]*)')


def kuwo_encrypt_params(params: str) -> str:
    raw = params.encode('utf-8')
    xored = bytes(b ^ _KUWO_XOR[i % len(_KUWO_XOR)] for i, b in enumerate(raw))
    return base64.b64encode(xored).decode('ascii')


def kuwo_decrypt_payload(response: bytes) -> Optional[str]:
    if not response:
        return None
    head = response[:256].decode('iso-8859-1', 'ignore')
    if not head.lower().startswith('tp=content'):
        return None
    sep = response.find(b'\r\n\r\n')
    if sep < 0:
        return None
    compressed = response[sep + 4:]
    try:
        inflated = zlib.decompress(compressed, 47)  # 自动识别 zlib/gzip 头
    except Exception:
        try:
            inflated = zlib.decompress(compressed, -15)
        except Exception:
            return None
    try:
        text = inflated.decode('gb18030', 'replace')
    except Exception:
        text = inflated.decode('utf-8', 'replace')
    first = text.splitlines()[0] if text.splitlines() else ''
    if '[kuwo:' in text.lower() or _KUWO_LINE_RE.match(first.strip()):
        return text
    compact_text = text.strip().replace('\r', '').replace('\n', '')
    try:
        decoded = base64.b64decode(compact_text)
    except Exception:
        return text
    plain = bytes(b ^ _KUWO_XOR[i % len(_KUWO_XOR)] for i, b in enumerate(decoded))
    return plain.decode('gb18030', 'replace')


def parse_kuwo(text: str, source: str = 'KUWO') -> Optional[LyricsDocument]:
    normalized = (text or '').replace('\r\n', '\n').replace('\r', '\n')
    k1 = 0
    k2 = 0
    offset_ms = 0
    lines: List[LyricLine] = []
    for raw_line in normalized.split('\n'):
        trimmed = raw_line.strip()
        if not trimmed:
            continue
        m = _KUWO_KEY_RE.match(trimmed)
        if m:
            try:
                key_value = int(m.group(1), 8)
            except ValueError:
                key_value = 0
            k1 = key_value // 10
            k2 = key_value % 10
            continue
        m = _KUWO_OFFSET_RE.match(trimmed)
        if m:
            try:
                offset_ms = int(m.group(1))
            except ValueError:
                offset_ms = 0
            continue
        m = _KUWO_LINE_RE.match(trimmed)
        if not m:
            continue
        minutes = int(m.group(1))
        seconds = int(m.group(2))
        frac = m.group(3) or ''
        millis = 0 if not frac else (int(frac) * 100 if len(frac) == 1 else int(frac) * 10 if len(frac) == 2 else int(frac[:3]))
        start_ms = max(0, minutes * 60000 + seconds * 1000 + millis + offset_ms)
        body = m.group(4)
        word_matches = list(_KUWO_WORD_RE.finditer(body))
        if word_matches:
            full_text = ''.join(wm.group(3) for wm in word_matches)
            if not full_text.strip():
                continue
            words: List[LyricWord] = []
            if k1 > 0 and k2 > 0:
                raw_words: List[LyricWord] = []
                for wm in word_matches:
                    token = wm.group(3)
                    if not token:
                        continue
                    p1 = int(wm.group(1))
                    p2 = int(wm.group(2))
                    word_offset = (p1 + p2) // (2 * k1)
                    word_duration = (p1 - p2) // (2 * k2)
                    word_start = max(0, start_ms + word_offset)
                    word_end = max(word_start, word_start + max(0, word_duration))
                    raw_words.append(LyricWord(word_start, word_end, token))
                if raw_words and all(a.start_ms <= b.start_ms for a, b in zip(raw_words, raw_words[1:])):
                    words = raw_words
            end_ms = words[-1].end_ms if words else None
            lines.append(LyricLine(start_ms=start_ms, end_ms=end_ms, text=full_text, words=words))
        elif body.strip():
            lines.append(LyricLine(start_ms=start_ms, end_ms=None, text=body.strip()))
    if not lines:
        return None
    return LyricsDocument(source=source, format='LRC', lines=lines)


# ---------------------------------------------------------------------------
# 解码器：TTML（Apple Music / lrc.red / AMLL / Unison / LunaBeat）
# ---------------------------------------------------------------------------

def _local(tag: str) -> str:
    if '}' in tag:
        return tag.split('}', 1)[1]
    return tag


def _attr(elem: ET.Element, name: str) -> str:
    for k, v in elem.attrib.items():
        if _local(k) == name:
            return v or ''
    return ''


def _role(elem: ET.Element) -> str:
    return _attr(elem, 'role').lower()


def _parse_ttml_time(value: str) -> Optional[int]:
    if not value:
        return None
    s = value.strip()
    m = re.match(r'^(\d+):(\d{1,2}):(\d{1,2})(?:[.,](\d+))?$', s)
    if m:
        frac = (m.group(4) or '').ljust(3, '0')[:3]
        return int(m.group(1)) * 3600000 + int(m.group(2)) * 60000 + int(m.group(3)) * 1000 + int(frac)
    m = re.match(r'^(\d+):(\d{1,2})(?:[.,](\d+))?$', s)
    if m:
        frac = (m.group(3) or '').ljust(3, '0')[:3]
        return int(m.group(1)) * 60000 + int(m.group(2)) * 1000 + int(frac)
    m = re.match(r'^([0-9.]+)(ms|s|m|h)$', s)
    if m:
        mult = {'ms': 1.0, 's': 1000.0, 'm': 60000.0, 'h': 3600000.0}[m.group(2)]
        return int(float(m.group(1)) * mult)
    m = re.match(r'^(\d+(?:[.,]\d+)?)$', s)
    if m:
        return int(float(m.group(1).replace(',', '.')) * 1000)
    return None


_TTML_BG_ROLES = {'x-bg', 'background'}
_TTML_SECONDARY_ROLES = {'translation', 'x-translation', 'x-rt', 'x-rt-before', 'x-rt-after',
                         'romanization', 'transliteration', 'x-roman'}


def _ttml_text_of(elem: ET.Element) -> str:
    """抓取元素文本（跳过背景行、换行转 \n）。"""
    parts = []
    if elem.text:
        parts.append(elem.text)
    for child in elem:
        r = _role(child)
        if _local(child.tag) == 'br':
            parts.append('\n')
        elif r in _TTML_BG_ROLES:
            pass
        else:
            parts.append(_ttml_text_of(child))
        if child.tail:
            parts.append(child.tail)
    return ''.join(parts)


def _ttml_inline_secondary(elem: ET.Element, roles: set) -> str:
    found = []

    def visit(parent: ET.Element):
        for child in parent:
            r = _role(child)
            if r in roles:
                found.append(_ttml_text_of(child).strip())
            elif r not in _TTML_SECONDARY_ROLES and r not in _TTML_BG_ROLES:
                visit(child)
    visit(elem)
    return '\n'.join(x for x in dict.fromkeys(found) if x)


def parse_ttml(raw: str, source: str) -> LyricsDocument:
    text = (raw or '').lstrip('\ufeff').strip()
    root = ET.fromstring(text)
    if _local(root.tag) != 'tt':
        raise ValueError('XML 歌词必须使用 TTML 的 tt 根元素。')

    # 外链翻译/音译：<iTunesMetadata><translations><translation><text for="key">…</text>
    linked_trans: Dict[str, str] = {}
    linked_roman: Dict[str, str] = {}
    for elem in root.iter():
        local = _local(elem.tag)
        if local not in ('translation', 'transliteration'):
            continue
        ns = elem.tag.split('}')[0][1:] if elem.tag.startswith('{') else ''
        if 'apple.com' not in ns and 'lrc.red' not in ns:
            continue
        kind = 'trans' if local == 'translation' else 'roman'
        for sub in elem.iter():
            if _local(sub.tag) == 'text':
                key = _attr(sub, 'for')
                t = ''.join(sub.itertext()).strip()
                if key and t:
                    target = linked_trans if kind == 'trans' else linked_roman
                    target.setdefault(key, t)

    primary: List[LyricLine] = []
    backgrounds: List[LyricLine] = []
    translations: List[LyricLine] = []
    romanizations: List[LyricLine] = []

    def parse_line(elem: ET.Element, background: bool, inherited_agent: Optional[str],
                   bg_sink: List[LyricLine]) -> Optional[LyricLine]:
        line_start = _parse_ttml_time(_attr(elem, 'begin'))
        line_end = _parse_ttml_time(_attr(elem, 'end'))
        if line_end is None:
            dur = _parse_ttml_time(_attr(elem, 'dur'))
            if dur is not None and line_start is not None:
                line_end = line_start + dur
        words: List[LyricWord] = []
        text_parts: List[str] = []
        agent = _attr(elem, 'agent') or inherited_agent

        def walk(node: ET.Element):
            if node.text:
                text_parts.append(node.text)
            for child in node:
                local = _local(child.tag)
                if local == 'br':
                    text_parts.append('\n')
                else:
                    r = _role(child)
                    if r in _TTML_SECONDARY_ROLES:
                        pass
                    elif r in _TTML_BG_ROLES:
                        sub = parse_line(child, True, agent, bg_sink)
                        if sub:
                            bg_sink.append(sub)
                    else:
                        child_text = ''.join(child.itertext())
                        st = _parse_ttml_time(_attr(child, 'begin'))
                        en = _parse_ttml_time(_attr(child, 'end'))
                        if en is None:
                            cdur = _parse_ttml_time(_attr(child, 'dur'))
                            if cdur is not None and st is not None:
                                en = st + cdur
                        has_elem_children = len(list(child)) > 0
                        if local == 'span' and not has_elem_children and st is not None and en is not None and child_text:
                            words.append(LyricWord(st, max(st, en), child_text))
                            text_parts.append(child_text)
                        else:
                            walk(child)
                if child.tail:
                    text_parts.append(child.tail)

        walk(elem)
        normalized_text = re.sub(r'[\t\r ]+', ' ', ''.join(text_parts)).strip()
        if not normalized_text:
            return None
        words.sort(key=lambda w: w.start_ms)
        key = _attr(elem, 'key')
        translation = _ttml_inline_secondary(elem, {'translation', 'x-translation'}) or None
        romanization = _ttml_inline_secondary(elem, {'romanization', 'transliteration', 'x-roman'}) or None
        if not translation and key and key in linked_trans:
            translation = linked_trans[key]
        if not romanization and key and key in linked_roman:
            romanization = linked_roman[key]
        return LyricLine(
            start_ms=line_start if line_start is not None else (words[0].start_ms if words else None),
            end_ms=line_end if line_end is not None else (words[-1].end_ms if words else None),
            text=normalized_text, words=words, translation=translation, romanization=romanization,
            background=background, agent=agent if (agent and agent.strip()) else None,
            source_credit=(_role(elem) == 'x-credit'),
        )

    for elem in root.iter():
        if _local(elem.tag) != 'p':
            continue
        # 跳过作为背景行嵌套在其它 <p> 里的 <p>（已被父行递归收集）
        role = _role(elem)
        bg = role in _TTML_BG_ROLES
        bg_sink: List[LyricLine] = []
        line = parse_line(elem, bg, _attr(elem, 'agent') or None, bg_sink)
        if role in ('translation', 'x-translation'):
            if line:
                translations.append(line)
        elif role in ('romanization', 'transliteration', 'x-roman'):
            if line:
                romanizations.append(line)
        elif bg:
            if line:
                backgrounds.append(line)
            backgrounds.extend(bg_sink)
        else:
            if line:
                primary.append(line)
            backgrounds.extend(bg_sink)

    doc = merge_tracks(LyricsDocument(source=source, format='TTML', lines=primary), translations, romanizations)
    combined = sorted(doc.lines + backgrounds,
                      key=lambda l: (l.start_ms if l.start_ms is not None else 1 << 62, l.background))
    doc.lines = combined
    doc.raw_ttml = raw
    return doc


# ---------------------------------------------------------------------------
# 解码器：Lyricsfile 1.0（LRCLIB 逐字 YAML）
# ---------------------------------------------------------------------------

def _lf_scalar(value: str) -> str:
    v = value.strip()
    if v in ('', 'null', '~'):
        return ''
    if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
        return v[1:-1].replace("''", "'")
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        try:
            return json.loads(v)
        except Exception:
            return v[1:-1]
    return v


def _lf_long(value: str) -> Optional[int]:
    v = value.strip()
    if v in ('', 'null', '~'):
        return None
    try:
        return int(v)
    except ValueError:
        return None


def parse_lyricsfile(raw: str, source: str) -> Optional[LyricsDocument]:
    normalized = (raw or '').replace('\r\n', '\n').replace('\r', '\n')
    if not normalized.strip():
        return None
    lines = normalized.split('\n')
    section = 'ROOT'
    instrumental = False
    plain_buffer: List[str] = []
    plain_indent = -1
    plain_mode = None
    cur_line: Optional[dict] = None
    line_indent = -1
    cur_word: Optional[dict] = None
    words_indent = -1
    in_words = False
    parsed: List[dict] = []

    def flush_word():
        nonlocal cur_word
        if cur_word is None:
            return
        if cur_line is not None and cur_word.get('start_ms') is not None and cur_word['start_ms'] >= 0 \
                and cur_word.get('text') is not None:
            cur_line['words'].append(cur_word)
        cur_word = None

    def flush_line():
        nonlocal cur_line, line_indent, words_indent, in_words
        flush_word()
        if cur_line is not None:
            if cur_line.get('start_ms') is not None and cur_line['start_ms'] >= 0 and (cur_line.get('text') or '').strip():
                parsed.append(cur_line)
        cur_line = None
        line_indent = -1
        words_indent = -1
        in_words = False

    def indent_of(s: str) -> int:
        return len(s) - len(s.lstrip(' '))

    def assign_line(target: dict, pair: str):
        if ':' not in pair:
            return
        key, _, value = pair.partition(':')
        key = key.strip()
        if key == 'text':
            target['text'] = _lf_scalar(value)
        elif key == 'start_ms':
            target['start_ms'] = _lf_long(value)
        elif key == 'end_ms':
            target['end_ms'] = _lf_long(value)

    def assign_word(target: dict, pair: str):
        if ':' not in pair:
            return
        key, _, value = pair.partition(':')
        key = key.strip()
        if key == 'text':
            target['text'] = _lf_scalar(value)
        elif key == 'start_ms':
            target['start_ms'] = _lf_long(value)
        elif key == 'end_ms':
            target['end_ms'] = _lf_long(value)

    for raw_line in lines:
        if section == 'PLAIN_BLOCK':
            if not raw_line.strip():
                plain_buffer.append('\n')
                continue
            ind = indent_of(raw_line)
            if plain_indent < 0:
                if ind > 0:
                    plain_indent = ind
                else:
                    section = 'ROOT'
            if section == 'PLAIN_BLOCK' and ind >= plain_indent:
                content = raw_line[plain_indent:]
                plain_buffer.append((' ' if plain_mode == '>' else '\n') if plain_buffer else '')
                plain_buffer.append(content)
                continue
            section = 'ROOT'
        trimmed = raw_line.strip()
        if not trimmed or trimmed.startswith('#'):
            continue
        ind = indent_of(raw_line)
        if ind == 0 and not (section == 'LINES' and trimmed.startswith('-')):
            flush_line()
            key = trimmed.partition(':')[0].strip()
            value = trimmed.partition(':')[2].strip() if ':' in trimmed else ''
            if key == 'metadata':
                section = 'METADATA'
            elif key == 'lines':
                section = 'LINES'
            elif key == 'plain':
                if value.startswith('|'):
                    plain_indent = -1
                    plain_mode = '|'
                    section = 'PLAIN_BLOCK'
                elif value.startswith('>'):
                    plain_indent = -1
                    plain_mode = '>'
                    section = 'PLAIN_BLOCK'
                elif value and value not in ('null', '~'):
                    plain_buffer.append(_lf_scalar(value))
                    section = 'ROOT'
                else:
                    section = 'ROOT'
            else:
                section = 'ROOT'
            continue

        if section == 'METADATA':
            key = trimmed.partition(':')[0].strip()
            value = trimmed.partition(':')[2].strip()
            if key == 'instrumental':
                instrumental = value.lower() == 'true'
        elif section == 'LINES':
            if trimmed.startswith('-') and (line_indent < 0 or ind <= line_indent):
                flush_line()
                cur_line = {'text': None, 'start_ms': None, 'end_ms': None, 'words': []}
                line_indent = ind
                rest = trimmed[1:].strip()
                if rest:
                    assign_line(cur_line, rest)
            elif in_words and trimmed.startswith('-') and ind > line_indent:
                flush_word()
                cur_word = {'text': None, 'start_ms': None, 'end_ms': None}
                if words_indent < 0:
                    words_indent = ind
                rest = trimmed[1:].strip()
                if rest:
                    assign_word(cur_word, rest)
            elif in_words and cur_word is not None and ind > words_indent:
                assign_word(cur_word, trimmed)
            elif cur_line is not None:
                key = trimmed.partition(':')[0].strip()
                if key == 'words':
                    in_words = True
                    words_indent = -1
                else:
                    in_words = False
                    words_indent = -1
                    flush_word()
                    assign_line(cur_line, trimmed)
    flush_line()

    if parsed:
        out_lines: List[LyricLine] = []
        for ln in parsed:
            start = ln['start_ms']
            end = ln['end_ms'] if (ln.get('end_ms') is not None and ln['end_ms'] >= start) else None
            out_lines.append(LyricLine(start_ms=start, end_ms=end, text=ln.get('text') or '',
                                       words=_lf_build_words(ln['words'], start, end)))
        return LyricsDocument(source=source, format='LRC', lines=out_lines)

    if instrumental:
        return LyricsDocument(source=source, format='PLAIN', lines=[LyricLine(text='纯音乐，请欣赏')])

    plain_lines = [LyricLine(text=x.rstrip()) for x in ''.join(plain_buffer).split('\n') if x.strip()]
    if plain_lines:
        return LyricsDocument(source=source, format='PLAIN', lines=plain_lines)
    return None


def _lf_build_words(raw_words: List[dict], line_start: int, line_end: Optional[int]) -> List[LyricWord]:
    if not raw_words:
        return []
    ordered = sorted(raw_words, key=lambda w: w.get('start_ms') or 0)
    out: List[LyricWord] = []
    for idx, w in enumerate(ordered):
        start = w.get('start_ms')
        text = w.get('text')
        if start is None or text is None or start < 0 or text == '':
            continue
        next_start = ordered[idx + 1].get('start_ms') if idx + 1 < len(ordered) else None
        if w.get('end_ms') is not None and w['end_ms'] >= start:
            inferred_end = w['end_ms']
        elif next_start is not None and next_start >= start:
            inferred_end = next_start
        elif line_end is not None and line_end >= start:
            inferred_end = line_end
        else:
            inferred_end = start
        out.append(LyricWord(max(line_start, start) if (next_start is None or max(line_start, start) <= next_start) else start,
                             max(start, inferred_end), text))
    return out


# ---------------------------------------------------------------------------
# 解码器：汽水 / 通用在线歌词
# ---------------------------------------------------------------------------

def parse_soda(raw: str, source: str) -> LyricsDocument:
    lines: List[LyricLine] = []
    for input_line in (raw or '').splitlines():
        m = re.match(r'^\[(\d+),(\d+)](.*)$', input_line.strip())
        if not m:
            continue
        start = int(m.group(1))
        end = start + int(m.group(2))
        content = m.group(3)
        words: List[LyricWord] = []
        for wm in re.finditer(r'<(\d+),(\d+),\d+>([^<]*)', content):
            text = wm.group(3)
            if not text:
                continue
            frm = start + int(wm.group(1))
            words.append(LyricWord(frm, frm + int(wm.group(2)), text))
        if words:
            text = ''.join(w.text for w in words)
            end = max(end, max(w.end_ms for w in words))
        else:
            text = re.sub(r'<\d+,\d+,\d+>', '', content)
        if text.strip():
            lines.append(LyricLine(start_ms=start, end_ms=end, text=text, words=words))
    return LyricsDocument(source=source, format='LRC', lines=lines)


def parse_online(text: str, source: str) -> LyricsDocument:
    raw = (text or '').strip()
    if '<tt' in raw or ':tt ' in raw:
        return parse_ttml(text, source)
    if re.search(r'(?m)^\[\d+,\d+]', raw):
        return parse_soda(text, source)
    return parse_lrc(text, source)


# ---------------------------------------------------------------------------
# 次级歌词对齐 / 合并 / 内容过滤
# ---------------------------------------------------------------------------

def align_secondary(originals: List[LyricLine], secondary: List[LyricLine], tolerance_ms: int = 1200) -> List[Optional[LyricLine]]:
    usable = [l for l in secondary if l.text.strip()]
    if not usable:
        return [None] * len(originals)
    timed = sorted([l for l in usable if l.start_ms is not None], key=lambda l: l.start_ms)
    if not timed:
        if len(usable) == len(originals):
            return list(usable)
        return [None] * len(originals)
    cursor = 0
    out: List[Optional[LyricLine]] = []
    for orig in originals:
        start = orig.start_ms
        if start is None:
            out.append(None)
            continue
        while cursor < len(timed) and timed[cursor].start_ms < start - tolerance_ms:
            cursor += 1
        best_idx = -1
        best_dist = None
        idx = cursor
        while idx < len(timed):
            cand_start = timed[idx].start_ms
            if cand_start > start + tolerance_ms:
                break
            dist = abs(cand_start - start)
            if best_dist is None or dist < best_dist:
                best_dist = dist
                best_idx = idx
            idx += 1
        if best_idx < 0:
            out.append(None)
        else:
            out.append(timed[best_idx])
            cursor = best_idx + 1
    return out


def merge_tracks(original: LyricsDocument, translations: List[LyricLine], romanizations: List[LyricLine],
                 tolerance_ms: int = 1200) -> LyricsDocument:
    at = align_secondary(original.lines, translations, tolerance_ms)
    ar = align_secondary(original.lines, romanizations, tolerance_ms)
    merged: List[LyricLine] = []
    for i, line in enumerate(original.lines):
        tr = at[i].text if at[i] is not None else line.translation
        ro = ar[i].text if ar[i] is not None else line.romanization
        merged.append(LyricLine(start_ms=line.start_ms, end_ms=line.end_ms, text=line.text, words=line.words,
                                translation=tr, romanization=ro, background=line.background,
                                agent=line.agent, source_credit=line.source_credit))
    return LyricsDocument(source=original.source, format=original.format, lines=merged,
                          metadata=original.metadata, raw_ttml=original.raw_ttml)


# 署名/制作信息行前缀（简体+繁体）
_CN_CREDIT_PREFIXES = (
    "作词", "作詞", "作曲", "词曲", "詞曲", "编曲", "編曲", "改编", "改編", "制作", "製作", "监制", "監製",
    "音乐总监", "音樂總監", "音乐设计", "音樂設計", "音乐发行", "音樂發行", "音乐监制", "音樂監製",
    "音乐制作", "音樂製作", "音乐营销", "音樂營銷", "音响", "音響", "舞台总监", "舞台總監", "录音", "錄音",
    "混音", "母带", "母帶", "和声", "和聲", "和音", "人声", "人聲", "配唱", "吉他", "电吉他", "電吉他",
    "贝斯", "貝斯", "电贝司", "電貝司", "键盘", "鍵盤", "鼓录音", "鼓錄音", "鼓手", "架子鼓", "鼓组",
    "打击乐", "打擊樂", "弦乐", "弦樂", "第一小提琴", "第二小提琴", "小提琴", "中提琴", "大提琴", "琵琶",
    "二胡", "古筝", "古箏", "乐队", "樂隊", "乐团", "樂團", "乐器", "樂器", "制谱", "製譜", "原唱", "原曲",
    "演唱", "合唱", "出品", "发行", "發行", "版权", "版權", "统筹", "統籌", "策划", "策劃", "总策划",
    "總策劃", "企划", "企劃", "企 划", "执行制作", "執行製作", "封面", "插画", "插畫", "推广", "推廣",
    "音频", "音頻", "民乐", "民樂", "翻唱", "项目监制", "項目監製", "歌词", "歌詞", "萨克斯", "薩克斯",
    "长笛", "長笛", "后期", "後期", "出品人", "监制人", "制作人", "製作人", "母带工程师", "母帶工程師",
    "混音师", "混音師", "录音师", "錄音師", "词", "曲",
)
_EN_CREDIT_PREFIXES = (
    "lyrics", "lyricist", "music", "composer", "composed", "written", "songwriter", "arranged",
    "arrangement", "arranger", "producer", "produced", "produce", "executive produce", "sound produce",
    "vocal", "vocals", "recording", "recorded", "mixing", "mixed", "mastering", "mastered", "guitar",
    "electric guitar", "bass", "drums", "keyboard", "strings", "drum", "piano", "backing vocal",
    "backing vocals", "background vocals", "percussion", "violin", "viola", "cello", "saxophone",
    "all instruments", "pgm", "program", "programmer", "video", "publisher", "copyright", "label", "op", "sp",
)
_CREDIT_LABELS = {
    "词": "作词", "作词": "作词", "歌词": "作词", "lyrics": "作词", "lyrics by": "作词", "lyricist": "作词",
    "曲": "作曲", "作曲": "作曲", "music": "作曲", "music by": "作曲", "composer": "作曲", "composed by": "作曲",
    "词曲": "词曲", "词曲作者": "词曲", "词/曲": "词曲", "曲/词": "词曲", "作词/作曲": "词曲",
    "作曲/作词": "词曲", "作词作曲": "词曲", "songwriter": "词曲", "arranger": "编曲", "arranged by": "编曲",
    "arrangement": "编曲", "guitar": "吉他", "electric guitar": "电吉他", "bass": "贝斯", "贝司": "贝斯",
    "drum": "鼓", "drums": "鼓", "架子鼓": "鼓", "鼓手": "鼓", "backing vocal": "和声",
    "backing vocals": "和声", "background vocals": "和声", "percussion": "打击乐", "keyboard": "键盘",
    "piano": "钢琴", "violin": "小提琴", "viola": "中提琴", "cello": "大提琴",
}


def parse_credit(value: str):
    text = (value or '').strip()
    colon = -1
    for i, ch in enumerate(text):
        if ch in (':', '：'):
            colon = i
            break
    if colon < 1 or colon > 48:
        return None
    display_label = text[:colon].strip()
    label = _nfkc(display_label).strip('【[( ').lower()
    label = re.sub(r'\s*/\s*', '/', label)
    is_credit = (label in _CREDIT_LABELS
                 or any(label.startswith(p) for p in _CN_CREDIT_PREFIXES)
                 or any(label == p or label.startswith(p + ' ') or label.startswith(p + '/')
                        for p in _EN_CREDIT_PREFIXES)
                 or (label[:2] in ('op', 'sp') and label.startswith(label[:2] + '-')))
    names = text[colon + 1:].strip()
    if not is_credit or not names:
        return None
    return _CREDIT_LABELS.get(label, display_label), names


_TITLE_SEP_RE = re.compile(r'\s+[-–—]\s+')


def _is_title_card(text: str, title: str, artists: set) -> bool:
    if not title or not artists:
        return False
    for m in _TITLE_SEP_RE.finditer(text):
        left = compact(text[:m.start()])
        right = {compact(a) for a in split_artists(text[m.end():]) if compact(a)}
        if left == title and right == artists:
            return True
    return False


def clean_document(document: LyricsDocument, candidate: LyricsCandidate) -> Optional[LyricsDocument]:
    title = compact(candidate.title)
    artists = {compact(a) for a in candidate.artists if compact(a)}
    credits: List[str] = []

    def collect(text: Optional[str]) -> bool:
        parsed = parse_credit(text or '')
        if not parsed:
            return False
        credits.append('%s：%s' % parsed)
        return True

    for c in document.metadata.get('credits', []):
        collect(c)
    before_lyrics = True
    out_lines: List[LyricLine] = []
    changed = False
    for line in document.lines:
        if collect(line.text) or (before_lyrics and _is_title_card(line.text, title, artists)):
            changed = True
            continue
        if line.text.strip():
            before_lyrics = False
        tr = line.translation
        ro = line.romanization
        if tr and collect(tr):
            tr = None
            changed = True
        if ro and collect(ro):
            ro = None
            changed = True
        out_lines.append(LyricLine(start_ms=line.start_ms, end_ms=line.end_ms, text=line.text, words=line.words,
                                   translation=tr, romanization=ro, background=line.background,
                                   agent=line.agent, source_credit=line.source_credit))
    if not any(l.text.strip() for l in out_lines):
        return None
    if not changed and not credits:
        return document
    meta = dict(document.metadata)
    if credits:
        meta['credits'] = credits
    elif 'credits' in meta:
        meta.pop('credits')
    return LyricsDocument(source=document.source, format=document.format, lines=out_lines,
                          metadata=meta, raw_ttml=document.raw_ttml)


# ---------------------------------------------------------------------------
# 文档 → song-keeper 写入用的 LRC 文本（行级时间轴，双语合并为「原文 / 译文」）
# ---------------------------------------------------------------------------

def _fmt_ts(ms: int) -> str:
    ms = max(0, int(round(ms)))
    total_cs = (ms + 5) // 10
    mm, rem = divmod(total_cs, 6000)
    ss, cs = divmod(rem, 100)
    return '[%02d:%02d.%02d]' % (mm, ss, cs)


def document_to_lrc(document: LyricsDocument, merge_translation: bool = True) -> str:
    """把任意来源的歌词文档转成 song-keeper 可写的标准 LRC 文本。

    - 只输出主歌词行（背景人声/制作信息行剔除）；
    - 逐字时间轴取首字时间作为行起始时间（行级 LRC 更稳）；
    - 译文并入同一行：``原文 / 译文``，避免同时间戳重复行。
    """
    rows: List[Tuple[int, str]] = []
    for line in document.lines:
        if line.background or line.source_credit:
            continue
        text = (line.text or '').strip()
        if not text:
            continue
        if line.start_ms is not None:
            start = line.start_ms
        elif line.words:
            start = line.words[0].start_ms
        else:
            continue
        tr = (line.translation or '').strip() if merge_translation else ''
        if tr and tr != text and tr not in text:
            text = text + ' / ' + tr
        rows.append((max(0, int(start)), text.replace('\n', ' ')))
    if not rows:
        return ''
    rows.sort(key=lambda r: r[0])
    # 去掉相邻完全重复（同时间同文本）
    dedup: List[Tuple[int, str]] = []
    for r in rows:
        if dedup and dedup[-1][0] == r[0] and dedup[-1][1] == r[1]:
            continue
        dedup.append(r)
    return '\n'.join(_fmt_ts(start) + text for start, text in dedup)