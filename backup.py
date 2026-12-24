# -*- coding: utf-8 -*-
"""联网兜底补全歌词 / 封面。

本地标签清洗、同目录 .lrc / 图片都无法补齐时，按「标题 + 艺人」走 musicdl
检索，取回匹配曲目的带时间轴 LRC 歌词与封面图，交回写回标签。检索失败 / 网络
不通时返回空结果，由上层标记为兜底失败，不污染已有标签。

四源（咪咕 / 网易云 / 酷我 / QQ）逐源隔离：单源网络挂起只阻塞限时窗口，超时即
跳过该源，不拖垮整首；歌词 / 封面跨候选互补，优先标题与艺人一致的曲目。
"""

import re
import difflib
import threading
import time

import requests

from dedup import norm_text
import lrc_time
import lyric_norm

# 国内音源，按顺序自动切换兜底；只用于在线检索歌词与封面，不下载音频。
DEFAULT_SOURCES = [
    'MiguMusicClient', 'NeteaseMusicClient', 'KuwoMusicClient', 'QQMusicClient',
    'KugouMusicClient', 'QianqianMusicClient', 'FiveSingMusicClient', 'JooxMusicClient',
]
SOURCE_LABEL = {
    'MiguMusicClient': '咪咕', 'NeteaseMusicClient': '网易云',
    'KuwoMusicClient': '酷我', 'QQMusicClient': 'QQ音乐',
    'KugouMusicClient': '酷狗', 'QianqianMusicClient': '千千',
    'FiveSingMusicClient': '五sing', 'JooxMusicClient': 'JOOX',
}
SEARCH_SIZE = 4
SOURCE_TIMEOUT = 7      # 单源检索限时（秒），超时跳过该源
COVER_TIMEOUT = 10
HTTP_TIMEOUT = (5, 10)  # (连接, 读取) 网络超时

_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
       '(KHTML, like Gecko) Chrome/124.0 Safari/537.36')

_TS_LINE = re.compile(r'^\s*\[\d{1,2}:\d{2}[.:]\d{1,2}\]')
# 源特定的非时间轴头部标签，写回前剥离。
_META_LINE = re.compile(
    r'^\s*\[\s*(ti|ar|al|by|offset|ver|kuwo|ml|re|length|total|hash|id|qmusic|qqmusic)\s*:',
    re.I)
_INSTRUMENTAL_HINT = re.compile(r'纯音乐|伴奏|instrumental|karaoke|伴奏版', re.I)
# 版本类关键词：与目标音频不是同一录音的概率高，有时长基准时降权
_VERSION_HINT = re.compile(
    r'live|现场|演唱会|remix|dj|改编|翻唱|cover|伴奏|钢琴版|吉他版|'
    r'加长|剪辑|片段|纯音乐|instrumental|karaoke|慢速|加速|sped up|slowed',
    re.I)


def _duration_penalty(seconds, target) -> int:
    """候选时长的接近度打分：越接近目标音频时长得分越高。"""
    if not target or not seconds:
        return 0
    diff = abs(float(seconds) - float(target))
    if diff <= 2:
        return 3
    if diff <= 5:
        return 1
    if diff <= 10:
        return -2
    if diff <= 20:
        return -5
    return -9


def _title_match(a: str, b: str) -> bool:
    """宽松标题匹配：归一化相等 / 互相包含 / 高相似即视为同一首。"""
    na, nb = norm_text(a), norm_text(b)
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.8


class _NullProgress:
    def add_task(self, *a, **k): return 0
    def update(self, *a, **k): pass
    def advance(self, *a, **k): pass
    def __getattr__(self, _): return lambda *a, **k: None


def _clean_lrc(lyric: str) -> str:
    """归一时间轴并剥离源特定头部标签，保留别名与 offset 头。

    时间戳小数位按「1 位百毫秒 / 2 位十毫秒 / 3 位毫秒」重新换算（源里 ``[mm:ss:xx]``
    与 ``[mm:ss.xx]`` 混用，按毫秒硬解会整首偏早数百毫秒），offset 头保留给上层，
    待拿到音频时长后再决定符号并内联。
    """
    if not lyric:
        return ''
    return lrc_time.normalize(lyric)


def _is_instrumental(lyric: str) -> bool:
    if not lyric:
        return True
    if _INSTRUMENTAL_HINT.search(lyric):
        return True
    return lyric_norm.is_instrumental(lyric)


def _sniff_image(data: bytes):
    """按文件魔数判定图片 MIME；防盗链常返回 200 但 body 是 HTML，必须识别并判废。
    返回 (mime, is_image)，非图片返回 (None, False)。"""
    if not data or len(data) < 12:
        return None, False
    head = data[:16]
    if head[:3] == b'\xff\xd8\xff':
        return 'image/jpeg', True
    if head[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png', True
    if head[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif', True
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return 'image/webp', True
    if head[:4] == b'ftyp' and (b'avif' in head or b'avis' in head):
        return 'image/avif', True
    # HTML / JSON 错误页
    if head.lstrip()[:1] in (b'<', b'{'):
        return None, False
    return None, False


class FallbackProvider:
    """懒加载 musicdl 客户端，逐源隔离检索。"""

    def __init__(self, sources=None):
        self._lock = threading.Lock()
        self._mc = None
        self._sources = sources or DEFAULT_SOURCES

    def _build(self):
        from musicdl import musicdl
        cfg = {s: {'search_size_per_source': SEARCH_SIZE, 'disable_print': True}
               for s in self._sources}
        mc = musicdl.MusicClient(music_sources=self._sources,
                                 init_music_clients_cfg=cfg)
        for client in mc.music_clients.values():
            self._patch(client)
        return mc

    @staticmethod
    def _patch(client):
        """固定会话复用并给 session 注入网络超时，避免请求无限挂起。"""
        client.maintain_session = True
        session = client.session
        orig_get, orig_post = session.get, session.post

        def _get(url, **kwargs):
            kwargs.setdefault('timeout', HTTP_TIMEOUT)
            return orig_get(url, **kwargs)

        def _post(url, **kwargs):
            kwargs.setdefault('timeout', HTTP_TIMEOUT)
            return orig_post(url, **kwargs)

        session.get, session.post = _get, _post

    def _client(self, source):
        with self._lock:
            if self._mc is None:
                self._mc = self._build()
        return self._mc.music_clients.get(source)

    def _search(self, keyword: str, cancel_event=None) -> list:
        # 四源并行检索，统一限时窗口；单源挂起只占满窗口，不串行累加。
        boxes = [{} for _ in self._sources]
        threads = []

        def run(src, sink):
            try:
                client = self._client(src)
                if client is None:
                    return
                urls = client._constructsearchurls(
                    keyword=keyword, rule={}, request_overrides={})
                collected = sink.setdefault('infos', [])
                for url in urls:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    client._search(keyword=keyword, search_url=url,
                                   request_overrides={},
                                   song_infos=collected,
                                   progress=_NullProgress())
            except Exception as e:
                # 单源失败自动顺延下一源；记录异常类型便于诊断真机网络/SSL 问题。
                sink['error'] = f"{type(e).__name__}: {str(e)[:160]}"
                return

        for source, box in zip(self._sources, boxes):
            t = threading.Thread(target=run, args=(source, box), daemon=True)
            t.start()
            threads.append(t)

        deadline = time.time() + SOURCE_TIMEOUT
        for t in threads:
            t.join(max(0.1, deadline - time.time()))

        infos = []
        for box in boxes:
            if box.get('infos'):
                infos.extend(box['infos'])
        errors = [b.get('error') for b in boxes if b.get('error')]
        return infos, errors

    def _score(self, si, target_title: str, target_artist: str,
               duration=None) -> int:
        """匹配分：歌名优先——歌名一致得分最高，其次艺人、时长吻合；版本类降权。"""
        name = str(getattr(si, 'song_name', '') or '')
        singer = str(getattr(si, 'singers', '') or '')
        score = 0
        na, nb, ns = norm_text(name), norm_text(target_title), norm_text(singer)
        # 歌名权重最高：完全相等 5，互相包含 2，高相似 1。
        if na == nb:
            score += 5
        elif na and nb and (na in nb or nb in na):
            score += 2
        elif difflib.SequenceMatcher(None, na, nb).ratio() >= 0.8:
            score += 1
        # 艺人次之：相等 2，包含 1。
        if ns and norm_text(target_artist) and ns == norm_text(target_artist):
            score += 2
        elif target_artist and ns and ns in norm_text(target_artist):
            score += 1
        lyric = str(getattr(si, 'lyric', '') or '')
        if _is_instrumental(lyric):
            score -= 3
        elif lyric_norm.has_timestamp(lyric):
            score += 1
        if duration:
            # 时长接近 = 同一录音版本，权重仅次于歌名
            score += _duration_penalty(getattr(si, 'duration_s', None), duration)
            if _VERSION_HINT.search(name):
                score -= 6
        return score

    def _fetch_cover(self, cover_url: str, headers=None):
        """下载封面。返回 (bytes, mime, reason)；成功时 reason 为空。
        防盗链 / 错误页 / 空体 / 非图片都判废并给出可诊断原因。弱网重试一次。"""
        if not cover_url:
            return None, '', '无封面地址'
        hdrs = {'User-Agent': _UA, 'Accept': 'image/*,*/*;q=0.8'}
        if headers:
            hdrs.update(headers)
        last = ''
        for _ in range(2):
            try:
                resp = requests.get(cover_url, headers=hdrs, timeout=COVER_TIMEOUT,
                                     allow_redirects=True)
                if resp.status_code != 200:
                    last = f'HTTP {resp.status_code}'
                    continue
                data = resp.content
                mime, ok = _sniff_image(data)
                if not ok:
                    last = '封面非图片（防盗链/错误页）'
                    continue
                return data, mime, ''
            except requests.RequestException as e:
                last = f'网络异常：{type(e).__name__}'
            except Exception as e:
                last = f'解析异常：{type(e).__name__}'
        return None, '', last

    @staticmethod
    def _pick_lyric(infos: list, title: str, artist: str, need_timeline: bool,
                    duration=None, audio_score=None) -> str:
        """从候选中挑最佳歌词：标题宽松匹配 + 艺人一致 + 时轴与音频时长吻合。

        时轴末行与目标音频时长差超过 45s 判为不同版本，优先排除；若全部候选都不吻合，
        退而取差值最小的一份（上层还会按其时长再对齐一次）。标题不符的候选不写词，
        避免把同艺人他歌歌词错配进来。时间轴专项只取带轴 LRC。
        """
        provider = FallbackProvider()
        best = None       # (score, lyric)
        loose = None      # (gap, score, lyric) 兜底：全部不吻合时用
        for si in infos:
            if not _title_match(getattr(si, 'song_name', '') or '', title):
                continue
            lyric = str(getattr(si, 'lyric', '') or '')
            if not lyric or _is_instrumental(lyric):
                continue
            if need_timeline and not lyric_norm.has_timestamp(lyric):
                continue
            score = provider._score(si, title, artist, duration)
            cleaned = _clean_lrc(lyric)
            # 采样比对：候选词轴落在真实演唱上的比例越高越可信（同一把尺子比相对优劣）
            if audio_score is not None and lyric_norm.has_timestamp(cleaned):
                try:
                    score += 6.0 * float(audio_score(cleaned))
                except Exception:
                    pass
            gap = None
            if duration:
                last = lrc_time.last_seconds(cleaned)
                if last > 0:
                    gap = abs(last - float(duration))
                    score += 3 if gap <= 2 else (0 if gap <= 6 else
                                                 (-3 if gap <= 15 else -8))
                    if loose is None or gap < loose[0]:
                        loose = (gap, score, cleaned)
                    if gap > 45:
                        continue
            if best is None or score > best[0]:
                best = (score, cleaned)
        if best:
            return best[1]
        return loose[2] if loose else ''

    def _spw(self, title: str, artist: str, need_timeline: bool, cancel_event,
             duration, want_lyric: bool):
        """SPW 多源歌词（AMLL/QQ/酷狗/网易云/LUNABEAT/… 并发检索）。失败返回 {}。"""
        try:
            import re as _re
            import spw_lyrics as _L
            import spw_sources as _S
            arts = [a.strip() for a in _re.split(r'[/、,&×;]| feat\.? | ft\.? ', artist or '',
                                                   flags=_re.I) if a and a.strip()]
            if not arts:
                arts = [artist or '']
            q = _L.TrackQuery(title=title, artists=arts,
                              duration_ms=int(duration * 1000) if duration else None)
            r = _S.resolve(q, need_timeline=need_timeline, cancel_event=cancel_event,
                           total_budget=16.0)
            if not r or not r.get('lyric'):
                return {}
            return r
        except Exception:
            return {}

    def fetch(self, title: str, artist: str, want_lyric=True, want_cover=True,
              need_timeline=False, cancel_event=None, duration=None,
              audio_score=None) -> dict:
        """返回 {'lyric','cover_bytes','cover_mime','source','matched_name','matched_artist'}。

        取不到的字段给空值。整体失败时 lyric='' 且 cover_bytes=None。
        need_timeline=True 时只接受带时间轴 LRC（时间轴专项）。
        duration 为目标音频时长（秒），用于按时长筛掉不同版本的歌词与封面候选。
        """
        result = {'lyric': '', 'cover_bytes': None, 'cover_mime': '',
                  'source': '', 'matched_name': '', 'matched_artist': '',
                  'matched_duration': 0, 'cover_fail': '', 'search_fail': '',
                  'cover_url': ''}
        keyword = f"{title} {artist}".strip()
        if not keyword or not title:
            return result

        spw = {}
        if want_lyric and (cancel_event is None or not cancel_event.is_set()):
            spw = self._spw(title, artist, need_timeline, cancel_event, duration, want_lyric)
            if spw.get('lyric'):
                result['lyric'] = _clean_lrc(spw['lyric'])
                result['source'] = spw.get('source') or 'SPW'
                result['matched_name'] = str(spw.get('matched_name') or '')
                result['matched_artist'] = str(spw.get('matched_artist') or '')
                result['matched_duration'] = int(spw.get('matched_duration') or 0)
                result['spw_detail'] = str(spw.get('detail') or '')

        need_search = want_cover or (want_lyric and not result['lyric'])
        if need_search and (cancel_event is None or not cancel_event.is_set()):
            infos, errors = self._search(keyword, cancel_event)
        else:
            infos, errors = [], []
        if errors:
            result['search_fail'] = errors[0]
        if not infos or (cancel_event is not None and cancel_event.is_set()):
            return result

        infos.sort(key=lambda si: self._score(si, title, artist, duration),
                   reverse=True)
        si = infos[0]

        if not result['source']:
            result['matched_name'] = str(getattr(si, 'song_name', '') or '')
            result['matched_artist'] = str(getattr(si, 'singers', '') or '')
            result['matched_duration'] = int(getattr(si, 'duration_s', 0) or 0)
            result['source'] = SOURCE_LABEL.get(getattr(si, 'source', ''), '在线')

        if want_lyric and not result['lyric']:
            result['lyric'] = self._pick_lyric(infos, title, artist,
                                               need_timeline, duration,
                                               audio_score=audio_score)

        if want_cover:
            # 遍历候选，取第一张可成功下载的封面；各源封面地址域名不同。
            last_reason = ''
            last_url = ''
            cover_url_ok = ''
            for cand in infos:
                if cancel_event is not None and cancel_event.is_set():
                    break
                cover_url = str(getattr(cand, 'cover_url', '') or '')
                if not cover_url:
                    continue
                last_url = cover_url
                headers = dict(getattr(cand, 'default_download_headers', {}) or {})
                data, mime, reason = self._fetch_cover(cover_url, headers)
                if data:
                    result['cover_bytes'], result['cover_mime'] = data, mime
                    cover_url_ok = cover_url
                    break
                last_reason = reason
            result['cover_fail'] = last_reason
            result['cover_url'] = cover_url_ok or last_url

        return result


# 全局单例
PROVIDER = FallbackProvider()
