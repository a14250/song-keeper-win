# -*- coding: utf-8 -*-
"""SPW-Lyrics 多源在线歌词检索（Python 移植版）。

来源：https://github.com/GaBoron/SPW-Lyrics （MIT）的 provider/ 与 codec/ 目录。
已移植的歌词源（按 SPW 渐进派发顺序）：
    AMLL TTML DB（jsdelivr 镜像）→ QQ音乐(QRC) → 酷狗(KRC) → 网易云(YRC) → LunaBeat(TTML Hub)
    → Unison → LRCLIB → 汽水音乐 → 酷我(LRCX) → Apple Music / lrc.red(TTML) → PetitLyrics
未移植：LrcShare（需要插件内嵌凭据）、MusicBrainz（仅元数据，不提供歌词）。

对外主入口：
    resolve(query, need_timeline=False, cancel_event=None, logger=None) -> dict
返回 {'lyric', 'source', 'matched_name', 'matched_artist', 'matched_duration', 'cover_urls', 'detail'}
"""

import base64
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import dataclass
from typing import Dict, List, Optional

import requests
from Crypto.Cipher import AES

import spw_lyrics as L

try:
    import xml.etree.ElementTree as ET
except Exception:  # pragma: no cover
    ET = None


UA_DESKTOP = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/124.0 Safari/537.36')
UA_IPHONE = ('Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 '
             '(Version/16.6 Mobile/15E148 Safari/604.1)')
SPW_UA = 'SPW-Lyrics/5.0.0 (https://github.com/GaBoron/SPW-Lyrics; gaboron081@gmail.com)'

HTTP_TIMEOUT = (5, 9)
_THREAD_LOCAL = threading.local()
_CACHE_DIR = os.path.join(os.environ.get('LOCALAPPDATA') or tempfile.gettempdir(), 'song-keeper-spw')
_CACHE_LOCK = threading.Lock()


def _session() -> requests.Session:
    sess = getattr(_THREAD_LOCAL, 'session', None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update({'User-Agent': UA_DESKTOP, 'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8'})
        _THREAD_LOCAL.session = sess
    return sess


def _get(url: str, headers: Optional[dict] = None, timeout=HTTP_TIMEOUT, params=None) -> requests.Response:
    resp = _session().get(url, headers=headers, timeout=timeout, params=params, allow_redirects=True)
    return resp


def _post(url: str, headers: Optional[dict] = None, data=None, json_body=None, timeout=HTTP_TIMEOUT) -> requests.Response:
    return _session().post(url, headers=headers, data=data, json=json_body, timeout=timeout)


def _md5_hex(value: str) -> str:
    return hashlib.md5(value.encode('utf-8')).hexdigest()


def _log(logger, msg: str):
    if logger is not None:
        try:
            logger(msg)
        except Exception:
            pass


def _encode(value: str) -> str:
    from urllib.parse import quote
    return quote(str(value), safe='')


# ===========================================================================
# 各歌词源 Provider
# ===========================================================================

class Provider:
    source = ''
    budget = 10.0

    def search_queries(self, query: L.TrackQuery) -> List[str]:
        return query.search_queries()

    def search(self, query: L.TrackQuery, keywords: str, limit: int = 20) -> List[L.LyricsCandidate]:
        raise NotImplementedError

    def fetch(self, candidate: L.LyricsCandidate) -> Optional[L.LyricsDocument]:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# 网易云音乐：cloudsearch/pc 搜索 + eapi 取 YRC（逐字）/ LRC，失败回退 /api/song/lyric
# ---------------------------------------------------------------------------

_NETEASE_HEADERS = {'Referer': 'https://music.163.com/', 'User-Agent': UA_DESKTOP}


def _netease_eapi_params(url: str, data: dict) -> dict:
    key = b'e82ckenh8dichen8'
    api_path = url.replace('https://interface3.music.163.com/e', '/').replace('https://interface.music.163.com/e', '/')
    payload = json.dumps(data, separators=(',', ':'), ensure_ascii=False)
    digest = _md5_hex('nobody' + api_path + 'use' + payload + 'md5forencrypt')
    message = api_path + '-36cd479b6b5-' + payload + '-36cd479b6b5-' + digest
    cipher = AES.new(key, AES.MODE_ECB)
    pad_len = 16 - (len(message.encode('utf-8')) % 16)
    padded = message.encode('utf-8') + bytes([pad_len]) * pad_len
    encrypted = cipher.encrypt(padded)
    return {'params': encrypted.hex().upper()}


class NeteaseProvider(Provider):
    source = 'NETEASE'
    budget = 10.0
    SEARCH_URLS = [
        'https://music.163.com/api/cloudsearch/pc',
        'https://music.163.com/api/search/get',
    ]
    LYRIC_URL = 'https://interface3.music.163.com/eapi/song/lyric/v1'
    FALLBACK_LYRIC_URL = 'https://music.163.com/api/song/lyric'

    def search(self, query, keywords, limit=20):
        last_err = None
        valid_response = False
        for base in self.SEARCH_URLS:
            try:
                url = '%s?s=%s&type=1&offset=0&total=true&limit=%d' % (base, _encode(keywords), limit)
                resp = _get(url, _NETEASE_HEADERS)
                root = resp.json()
                if root.get('code') != 200:
                    raise RuntimeError('网易云搜索接口返回错误 code=%s' % root.get('code'))
                result = root.get('result') or {}
                songs = result.get('songs')
                if songs is None:
                    if result.get('songCount') in (0, None):
                        songs = []
                    else:
                        raise RuntimeError('网易云搜索响应缺少候选列表')
                valid_response = True
                out = []
                for song in songs:
                    sid = song.get('id')
                    if sid is None:
                        continue
                    artists = song.get('artists') or song.get('ar') or []
                    album = song.get('album') or song.get('al') or {}
                    dur = song.get('duration') if song.get('duration') is not None else song.get('dt')
                    out.append(L.LyricsCandidate(
                        source='NETEASE', remote_id=str(sid),
                        title=str(song.get('name') or ''),
                        artists=[str(a.get('name')) for a in artists if isinstance(a, dict) and a.get('name')],
                        album=str(album.get('name') or ''),
                        duration_ms=int(dur) if dur else None,
                        quality_hint=L.QUALITY_KARAOKE_SYNCED,
                        external_ids={'ncmMusicId': str(sid)},
                        context={'albumId': str(album.get('id') or '')},
                        cover_url=str(album.get('picUrl') or ''),
                    ))
                if out:
                    return out
            except Exception as exc:  # 换下一个端点
                last_err = exc
        if valid_response:
            return []
        if last_err:
            raise last_err
        return []

    def fetch(self, candidate):
        for fn in (self._fetch_eapi, self._fetch_fallback):
            try:
                doc = fn(candidate)
                if doc is not None and doc.lines:
                    return doc
            except Exception:
                continue
        return None

    def _parse_root(self, root: dict, candidate) -> Optional[L.LyricsDocument]:
        original = None
        yrc = (root.get('yrc') or {}).get('lyric')
        if yrc and str(yrc).strip():
            original = L.clean_document(L.parse_yrc(yrc, 'NETEASE'), candidate)
        if original is None:
            lrc = (root.get('lrc') or {}).get('lyric')
            if lrc and str(lrc).strip():
                original = L.clean_document(L.parse_lrc(lrc, 'NETEASE'), candidate)
        if original is None:
            return None
        translations = self._secondary(root, ('ytlrc', 'tlyric'))
        romanizations = self._secondary(root, ('yromalrc', 'romalrc'))
        return L.clean_document(L.merge_tracks(original, translations, romanizations), candidate)

    @staticmethod
    def _secondary(root: dict, keys):
        for key in keys:
            raw = (root.get(key) or {}).get('lyric')
            if raw and str(raw).strip():
                try:
                    if re.search(r'(?m)^\s*\[\d+,\d+]', raw):
                        doc = L.parse_yrc(raw, 'NETEASE')
                    else:
                        doc = L.parse_lrc(raw, 'NETEASE')
                    cleaned = L.clean_document(doc, L.LyricsCandidate(source='NETEASE', remote_id='', title=''))
                    return cleaned.lines if cleaned else []
                except Exception:
                    return []
        return []

    def _fetch_eapi(self, candidate):
        data = {
            'id': candidate.remote_id, 'cp': 'false', 'lv': '-1', 'kv': '-1', 'tv': '-1',
            'rv': '-1', 'yv': '-1', 'ytv': '-1', 'yrv': '-1', 'csrf_token': '',
        }
        header = {
            '__csrf': '', 'appver': '8.0.0', 'buildver': str(int(time.time())), 'channel': '',
            'deviceId': '', 'mobilename': '', 'resolution': '1920x1080', 'os': 'android', 'osver': '',
            'requestId': '%d_0001' % int(time.time() * 1000), 'versioncode': '140', 'MUSIC_U': '',
        }
        data['header'] = json.dumps(header, separators=(',', ':'), ensure_ascii=False)
        form = _netease_eapi_params(self.LYRIC_URL, data)
        resp = _post(self.LYRIC_URL, headers=dict(_NETEASE_HEADERS, **{'Content-Type': 'application/x-www-form-urlencoded'}),
                     data=form)
        root = resp.json()
        if root.get('code') not in (200, None) and not root.get('lrc') and not root.get('yrc'):
            raise RuntimeError('netease eapi code=%s' % root.get('code'))
        return self._parse_root(root, candidate)

    def _fetch_fallback(self, candidate):
        url = ('%s?id=%s&lv=-1&kv=-1&tv=-1&yv=-1&rv=-1&ytv=-1&yrv=-1'
               % (self.FALLBACK_LYRIC_URL, candidate.remote_id))
        root = _get(url, _NETEASE_HEADERS).json()
        return self._parse_root(root, candidate)


# ---------------------------------------------------------------------------
# QQ 音乐：musicu Lite 搜索 + lyric_download.fcg 取 QRC（QQ 魔改 DES 解密）
# ---------------------------------------------------------------------------

class QqProvider(Provider):
    source = 'QQ'
    budget = 10.0
    SEARCH_URL = 'https://u.y.qq.com/cgi-bin/musicu.fcg'
    LYRIC_URL = 'https://c.y.qq.com/qqmusic/fcgi-bin/lyric_download.fcg'
    _HEX_RE = re.compile(r'^[0-9a-fA-F]+$')

    def search(self, query, keywords, limit=20):
        last_err = None
        for variant in ('LITE', 'DESKTOP', 'LEGACY'):
            try:
                rows = self._search_variant(variant, keywords)
                if rows:
                    return rows[:limit]
            except Exception as exc:
                last_err = exc
        if last_err is not None:
            # 全部失败时抛出，便于诊断
            raise last_err
        return []

    def _search_variant(self, variant, keywords):
        q = json.dumps(keywords, ensure_ascii=False)
        headers = {'Referer': 'https://y.qq.com/', 'Origin': 'https://y.qq.com'}
        if variant == 'LITE':
            body = ('{"comm":{"ct":11,"cv":1003006,"v":1003006,"os_ver":"15","phonetype":"24122RKC7C",'
                    '"tmeAppID":"qqmusiclight","nettype":"NETWORK_WIFI"},"req_1":{"module":"music.search.SearchCgiService",'
                    '"method":"DoSearchForQQMusicLite","param":{"query":%s,"search_type":0,"num_per_page":30,"page_num":1}}}' % q)
            resp = _post(self.SEARCH_URL, headers=headers, data=body.encode('utf-8'),
                         timeout=HTTP_TIMEOUT)
            root = resp.json()
            result = root.get('req_1')
            songs = self._extract_songs(result, mobile=False)
        elif variant == 'DESKTOP':
            body = ('{"req_1":{"module":"music.search.SearchCgiService","method":"DoSearchForQQMusicDesktop",'
                    '"param":{"query":%s,"num_per_page":20,"page_num":1,"search_type":0}},"comm":{"ct":19,"cv":1873,"uin":0}}' % q)
            resp = _post('https://shu6.y.qq.com/cgi-bin/musicu.fcg', headers=headers, data=body.encode('utf-8'))
            root = resp.json()
            songs = self._extract_songs(root.get('req_1'), mobile=False)
        else:
            # client_search_cp 仅在 format=jsonp 时可用（format=json 会返回 500）
            url = ('https://c.y.qq.com/soso/fcgi-bin/client_search_cp?format=jsonp&cr=1&new_json=1'
                   '&w=%s&n=20&p=1' % _encode(keywords))
            text = _get(url, headers).text.strip()
            if text.startswith('callback'):
                text = text[text.index('(') + 1:text.rindex(')')]
            root = json.loads(text)
            if root.get('code') not in (0, None):
                raise RuntimeError('QQ 搜索接口返回错误 code=%s' % root.get('code'))
            songs = (((root.get('data') or {}).get('song') or {}).get('list')) or []
        out = []
        seen = set()
        for song in songs or []:
            if not isinstance(song, dict):
                continue
            cand = self._candidate(song)
            if cand and cand.remote_id not in seen:
                seen.add(cand.remote_id)
                out.append(cand)
        return out

    @staticmethod
    def _extract_songs(result, mobile):
        if not result:
            raise RuntimeError('QQ 搜索响应缺少请求结果')
        if result.get('code') not in (0, None):
            raise RuntimeError('QQ 搜索接口返回错误 code=%s' % result.get('code'))
        data = result.get('data') or {}
        if data.get('code') not in (0, None):
            raise RuntimeError('QQ 搜索接口返回错误 data.code=%s' % data.get('code'))
        body = data.get('body') or {}
        songs = body.get('item_song')
        if songs is None:
            songs = (body.get('song') or {}).get('list')
        if songs is None:
            raise RuntimeError('QQ 搜索响应缺少候选列表')
        return songs

    @staticmethod
    def _clean(value: str) -> str:
        return (value or '').replace('<em>', '').replace('</em>', '')

    def _candidate(self, song: dict) -> Optional[L.LyricsCandidate]:
        title = self._clean(str(song.get('title') or song.get('name') or song.get('songname') or ''))
        if not title.strip():
            return None
        music_id = song.get('id') or song.get('songid')
        try:
            music_id = int(music_id)
        except Exception:
            music_id = None
        if not music_id or music_id <= 0:
            return None
        mid = str(song.get('mid') or song.get('songmid') or '').strip()
        singers = song.get('singer') or []
        artists = []
        for s in singers:
            if isinstance(s, dict) and s.get('name'):
                name = self._clean(str(s['name'])).strip()
                if name:
                    artists.append(name)
        album = song.get('album') or {}
        album_name = self._clean(str(album.get('name') or song.get('albumname') or ''))
        interval = song.get('interval')
        duration_ms = int(interval) * 1000 if interval else None
        album_mid = str(album.get('mid') or song.get('albummid') or '')
        cover = ''
        if album_mid and re.match(r'^[A-Za-z0-9]+$', album_mid):
            cover = 'https://y.gtimg.cn/music/photo_new/T002R800x800M000%s.jpg' % album_mid
        return L.LyricsCandidate(
            source='QQ', remote_id=mid or str(music_id), title=title, artists=artists, album=album_name,
            duration_ms=duration_ms, quality_hint=L.QUALITY_KARAOKE_SYNCED,
            external_ids={'qqMusicId': str(music_id), **({'qqMusicMid': mid} if mid else {})},
            context={'musicId': str(music_id), 'albumMid': album_mid},
            cover_url=cover,
        )

    def fetch(self, candidate):
        music_id = candidate.context.get('musicId') or candidate.remote_id
        if not music_id or not str(music_id).isdigit():
            return None
        url = '%s?version=15&miniversion=82&lrctype=4&musicid=%s' % (self.LYRIC_URL, music_id)
        xml = _get(url, {'Referer': 'https://y.qq.com/', 'User-Agent': UA_DESKTOP}).text
        values = self._extract_values(xml)
        content = values.get('content')
        if not content or not content.strip():
            return None
        original = self._decode_track(content, candidate)
        if original is None:
            return None
        translations = []
        if values.get('contentts'):
            doc = self._decode_track(values['contentts'], None)
            translations = doc.lines if doc else []
        romanizations = []
        if values.get('contentroma'):
            doc = self._decode_track(values['contentroma'], None)
            romanizations = doc.lines if doc else []
        return L.clean_document(L.merge_tracks(original, translations, romanizations), candidate)

    @staticmethod
    def _extract_values(xml: str) -> Dict[str, str]:
        out = {}
        for m in re.finditer(r'<(content|contentts|contentroma)\b[^>]*>(.*?)</\1>', xml, re.S):
            val = m.group(2).strip()
            if val.startswith('<![CDATA['):
                val = val[9:]
            if val.endswith(']]>'):
                val = val[:-3]
            out[m.group(1)] = val.strip()
        return out

    def _decode_track(self, content: str, candidate) -> Optional[L.LyricsDocument]:
        raw = content.strip()
        try:
            decoded = raw
            if len(raw) % 2 == 0 and self._HEX_RE.match(raw):
                decoded = L.qrc_decrypt_hex(raw)
            doc = L.parse_qrc(decoded, 'QQ')
            if candidate is not None:
                doc = L.clean_document(doc, candidate)
            return doc
        except Exception:
            return None


# ---------------------------------------------------------------------------
# 酷狗音乐：complexsearch 签名搜索 + lyrics.kugou.com 取 KRC（逐字）
# ---------------------------------------------------------------------------

class KugouProvider(Provider):
    source = 'KUGOU'
    budget = 10.0
    SEARCH_URL = 'https://songsearch.kugou.com/song_search_v2'
    LYRIC_SEARCH = 'https://lyrics.kugou.com/search'
    LYRIC_DOWNLOAD = 'https://lyrics.kugou.com/download'
    SEARCH_SALT = 'LnT6xpN3khm36zse0QzvmgTZ3waWdRSA'

    def search(self, query, keywords, limit=20):
        primary_err = None
        try:
            rows = self._search_complex(keywords, limit)
            if rows:
                return rows[:limit]
        except Exception as exc:
            primary_err = exc
        try:
            rows = self._search_legacy(keywords, limit)
            if rows:
                return rows[:limit]
        except Exception as exc:
            if primary_err is not None:
                raise primary_err
            raise exc
        if primary_err is not None:
            raise primary_err
        return []

    def _search_complex(self, keywords, limit):
        now = str(int(time.time()))
        params = {
            'userid': '0', 'appid': '3116', 'token': '', 'clienttime': now, 'iscorrection': '1',
            'uuid': '-', 'mid': _md5_hex(now), 'dfid': '-', 'clientver': '11070',
            'platform': 'AndroidFilter', 'keyword': keywords, 'page': '1', 'pagesize': str(limit),
        }
        sign_src = self.SEARCH_SALT + ''.join('%s=%s' % (k, params[k]) for k in sorted(params)) + self.SEARCH_SALT
        params['signature'] = _md5_hex(sign_src)
        query = '&'.join('%s=%s' % (k, _encode(v)) for k, v in params.items())
        url = 'https://complexsearch.kugou.com/v2/search/song?' + query
        headers = {'User-Agent': 'Android14-1070-11070-201-0-SearchSong-wifi', 'x-router': 'complexsearch.kugou.com'}
        resp = _get(url, headers)
        return self._decode(resp.text)

    def _search_legacy(self, keywords, limit):
        url = '%s?keyword=%s&page=1&pagesize=%d' % (self.SEARCH_URL, _encode(keywords), limit)
        resp = _get(url, {'User-Agent': UA_DESKTOP})
        return self._decode(resp.text)

    def _decode(self, raw: str) -> List[L.LyricsCandidate]:
        root = json.loads(raw)
        status = root.get('status')
        if status not in (1, None) or root.get('error_code', 0) not in (0, None):
            raise RuntimeError('酷狗搜索接口返回错误 status=%s' % status)
        data = root.get('data') or {}
        rows = data.get('lists')
        if rows is None and data.get('info'):
            rows = data['info']
        rows = rows or []

        def flatten(song):
            out = [song]
            for key in ('Grp', 'grp', 'group'):
                grp = song.get(key)
                if isinstance(grp, list):
                    for g in grp:
                        if isinstance(g, dict):
                            out.extend(flatten(g))
            return out

        out = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            for song in flatten(row):
                h = str(song.get('FileHash') or '').strip()
                if not h or h in seen:
                    continue
                seen.add(h)
                artists = []
                singers = song.get('Singers')
                if isinstance(singers, list):
                    for s in singers:
                        if isinstance(s, dict):
                            for key in ('name', 'Name', 'singer_name', 'SingerName'):
                                if s.get(key):
                                    artists.append(str(s[key]))
                                    break
                if not artists:
                    artists = L.split_artists(str(song.get('SingerName') or ''))
                dur = song.get('Duration')
                cover = ''
                trans = song.get('trans_param') or {}
                if isinstance(trans, dict) and trans.get('union_cover'):
                    cover = str(trans['union_cover']).replace('{size}', '800')
                elif song.get('Image'):
                    cover = str(song['Image']).replace('{size}', '800')
                out.append(L.LyricsCandidate(
                    source='KUGOU', remote_id=h, title=str(song.get('SongName') or ''),
                    artists=artists, album=str(song.get('AlbumName') or ''),
                    duration_ms=int(dur) * 1000 if dur else None,
                    quality_hint=L.QUALITY_KARAOKE_SYNCED,
                    external_ids={'kugouHash': h},
                    context={'hash': h, 'albumAudioId': str(song.get('ID') or ''), 'albumId': str(song.get('AlbumID') or '')},
                    cover_url=cover,
                ))
        return out

    def fetch(self, candidate):
        h = candidate.context.get('hash') or candidate.remote_id
        if not h:
            return None
        duration = candidate.duration_ms or 0
        keyword = '%s - %s' % ('、'.join(candidate.artists), candidate.title)
        url = '%s?ver=1&man=yes&client=pc&keyword=%s&duration=%d&hash=%s' % (
            self.LYRIC_SEARCH, _encode(keyword), duration, _encode(h))
        root = _get(url, {'User-Agent': UA_DESKTOP}).json()
        cands = root.get('candidates') or []
        if not cands:
            return None
        lyric = cands[0]
        lid = lyric.get('id')
        key = lyric.get('accesskey')
        if not lid or not key:
            return None
        dl = '%s?ver=1&client=pc&id=%s&accesskey=%s&fmt=krc&charset=utf8' % (
            self.LYRIC_DOWNLOAD, lid, _encode(key))
        downloaded = _get(dl, {'User-Agent': UA_DESKTOP}).json()
        content = downloaded.get('content')
        if not content:
            return None
        decoded = L.krc_decrypt_base64(content)
        doc = L.parse_krc(decoded, 'KUGOU')
        return L.clean_document(doc, candidate)


# ---------------------------------------------------------------------------
# 酷我音乐：search.kuwo.cn/r.s 搜索 + newlyric.kuwo.cn LRCX（逐字），回退 H5 行级
# ---------------------------------------------------------------------------

_KUWO_HEADERS = {'Referer': 'https://www.kuwo.cn/', 'User-Agent': UA_DESKTOP}


def _normalize_single_quoted_json(text: str) -> str:
    out = []
    in_single = in_double = escaped = False
    for ch in text:
        if escaped:
            if in_single and ch == "'":
                out.append("'")
            else:
                out.append('\\' + ch)
            escaped = False
            continue
        if in_single:
            if ch == '\\':
                escaped = True
            elif ch == "'":
                out.append('"')
                in_single = False
            elif ch == '"':
                out.append('\\"')
            else:
                out.append(ch)
        elif in_double:
            out.append(ch)
            if ch == '\\':
                escaped = True
            elif ch == '"':
                in_double = False
        elif ch == "'":
            out.append('"')
            in_single = True
        elif ch == '"':
            out.append('"')
            in_double = True
        else:
            out.append(ch)
    return ''.join(out)


def _unescape_html(value: str) -> str:
    return (value.replace('&nbsp;', ' ').replace('&amp;', '&').replace('&lt;', '<')
            .replace('&gt;', '>').replace('&quot;', '"').replace('&#39;', "'"))


class KuwoProvider(Provider):
    source = 'KUWO'
    budget = 10.0
    SEARCH_URL = 'https://search.kuwo.cn/r.s'
    NEWLYRIC_URL = 'https://newlyric.kuwo.cn/newlyric.lrc'
    H5_LYRIC_URL = 'https://m.kuwo.cn/newh5/singles/songinfoandlrc'

    def search(self, query, keywords, limit=20):
        rn = max(1, min(30, limit))
        url = ('%s?all=%s&ft=music&rformat=json&encoding=utf8&rn=%d&pn=0&vipver=1'
               '&show_copyright_off=1&newsearch=1' % (self.SEARCH_URL, _encode(keywords), rn))
        raw = _get(url, _KUWO_HEADERS).text
        text = _normalize_single_quoted_json(raw)
        root = json.loads(text)
        items = root.get('abslist') or []
        out = []
        seen = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            cand = self._to_candidate(item)
            if cand and cand.remote_id not in seen:
                seen.add(cand.remote_id)
                out.append(cand)
        return out[:limit]

    def _to_candidate(self, item: dict) -> Optional[L.LyricsCandidate]:
        raw_id = str(item.get('MUSICRID') or item.get('DC_TARGETID') or '')
        rid = raw_id.replace('MUSIC_', '')
        if not rid.isdigit():
            return None
        title = _unescape_html(str(item.get('SONGNAME') or item.get('NAME') or '')).strip()
        if not title:
            return None
        artist = _unescape_html(str(item.get('ARTIST') or '')).strip()
        album = _unescape_html(str(item.get('ALBUM') or '')).strip()
        dur = item.get('DURATION')
        try:
            dur = int(str(dur))
        except Exception:
            dur = 0
        cover = str(item.get('hts_MVPIC') or '')
        if not cover:
            short = str(item.get('web_albumpic_short') or '')
            if short:
                cover = 'https://img1.kuwo.cn/star/albumcover/' + short.replace('120/', '500/', 1)
        return L.LyricsCandidate(
            source='KUWO', remote_id=rid, title=title, artists=L.split_artists(artist), album=album,
            duration_ms=dur * 1000 if dur > 0 else None, quality_hint=L.QUALITY_KARAOKE_SYNCED,
            external_ids={'kuwoId': rid}, cover_url=cover,
        )

    def fetch(self, candidate):
        rid = candidate.remote_id.replace('MUSIC_', '')
        if not rid.isdigit():
            return None
        try:
            doc = self._fetch_lrcx(rid)
            if doc is not None:
                cleaned = L.clean_document(doc, candidate)
                if cleaned is not None:
                    return cleaned
        except Exception:
            pass
        try:
            doc = self._fetch_h5(rid)
            if doc is not None:
                return L.clean_document(doc, candidate)
        except Exception:
            pass
        return None

    def _fetch_lrcx(self, rid):
        params = 'user=12345,web,web,web&requester=localhost&req=1&rid=MUSIC_%s&lrcx=1' % rid
        encrypted = L.kuwo_encrypt_params(params)
        resp = _get('%s?%s' % (self.NEWLYRIC_URL, encrypted), _KUWO_HEADERS)
        decrypted = L.kuwo_decrypt_payload(resp.content)
        if not decrypted:
            return None
        return L.parse_kuwo(decrypted, 'KUWO')

    def _fetch_h5(self, rid):
        root = _get('%s?musicId=%s&httpsStatus=1' % (self.H5_LYRIC_URL, rid), _KUWO_HEADERS).json()
        rows = ((root.get('data') or {}).get('lrclist')) or []
        lines = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            text = str(row.get('lineLyric') or '').strip()
            if not text:
                continue
            try:
                seconds = float(row.get('time'))
            except Exception:
                continue
            if seconds < 0:
                continue
            lines.append(L.LyricLine(start_ms=int(round(seconds * 1000)), text=_unescape_html(text)))
        if not lines:
            return None
        lines.sort(key=lambda l: l.start_ms)
        for i, line in enumerate(lines):
            line.end_ms = lines[i + 1].start_ms if i + 1 < len(lines) else None
        return L.LyricsDocument(source='KUWO', format='LRC', lines=lines)


# ---------------------------------------------------------------------------
# LRCLIB：/api/v2/search + /api/get/{id}（支持 Lyricsfile 逐字 / synced LRC / 纯文本）
# ---------------------------------------------------------------------------

class LrclibProvider(Provider):
    source = 'LRCLIB'
    budget = 12.0
    BASE = 'https://lrclib.net'
    MIN_INTERVAL = 0.3
    _throttle_lock = threading.Lock()
    _last_request = [0.0]

    def _polite_get(self, url: str):
        with self._throttle_lock:
            wait = self.MIN_INTERVAL - (time.time() - self._last_request[0])
            if wait > 0:
                time.sleep(wait)
            self._last_request[0] = time.time()
        headers = {'User-Agent': SPW_UA, 'Accept': 'application/json'}
        last = None
        for attempt in range(3):
            try:
                resp = _get(url, headers)
                if resp.status_code in (429, 503):
                    retry_after = resp.headers.get('Retry-After')
                    try:
                        delay = min(15.0, max(0.5, float(retry_after))) if retry_after else 1.0 * (2 ** attempt)
                    except Exception:
                        delay = 1.0 * (2 ** attempt)
                    time.sleep(delay)
                    last = RuntimeError('LRCLIB HTTP %s' % resp.status_code)
                    continue
                if resp.status_code != 200:
                    raise RuntimeError('LRCLIB HTTP %s' % resp.status_code)
                return resp.json()
            except Exception as exc:
                last = exc
                time.sleep(0.5 * (attempt + 1))
        if last:
            raise last
        return []

    def search(self, query, keywords, limit=20):
        data = self._polite_get('%s/api/v2/search?q=%s' % (self.BASE, _encode(keywords)))
        if not isinstance(data, list):
            return []
        out = []
        seen = set()
        for item in data:
            if not isinstance(item, dict):
                continue
            cid = item.get('id')
            title = item.get('trackName') or item.get('name')
            if cid is None or not title:
                continue
            dur = item.get('duration')
            try:
                dur_ms = int(round(float(dur) * 1000)) if dur and 0 < float(dur) < 86400 else None
            except Exception:
                dur_ms = None
            if str(cid) in seen:
                continue
            seen.add(str(cid))
            has_word = item.get('hasWordSync') is True
            has_synced = item.get('hasSyncedLyrics') is True or bool(item.get('syncedLyrics'))
            quality = L.QUALITY_KARAOKE_SYNCED if has_word else (L.QUALITY_LINE_SYNCED if has_synced else L.QUALITY_PLAIN)
            out.append(L.LyricsCandidate(
                source='LRCLIB', remote_id=str(cid), title=str(title),
                artists=L.split_artists(str(item.get('artistName') or '')),
                album=str(item.get('albumName') or ''), duration_ms=dur_ms, quality_hint=quality,
                metadata={'source': ['LRCLIB']},
            ))
        return out[:limit]

    def fetch(self, candidate):
        item = self._polite_get('%s/api/get/%s' % (self.BASE, candidate.remote_id))
        if not isinstance(item, dict):
            return None
        doc = self._decode_record(item)
        if doc is None:
            return None
        return L.clean_document(doc, candidate)

    def _decode_record(self, item: dict):
        lf_doc = None
        if item.get('lyricsfile'):
            try:
                lf_doc = L.parse_lyricsfile(item['lyricsfile'], 'LRCLIB')
            except Exception:
                lf_doc = None
        if lf_doc is not None and lf_doc.quality == L.QUALITY_KARAOKE_SYNCED:
            return lf_doc
        synced_doc = None
        if item.get('syncedLyrics'):
            try:
                synced_doc = L.parse_online(item['syncedLyrics'], 'LRCLIB')
            except Exception:
                synced_doc = None
        if synced_doc is not None and synced_doc.quality >= (lf_doc.quality if lf_doc else -1):
            return synced_doc
        if lf_doc is not None:
            return lf_doc
        if item.get('instrumental') is True:
            return L.LyricsDocument(source='LRCLIB', format='PLAIN', lines=[L.LyricLine(text='纯音乐，请欣赏')])
        plain = item.get('plainLyrics')
        if plain:
            lines = [L.LyricLine(text=x.rstrip()) for x in plain.replace('\r\n', '\n').replace('\r', '\n').split('\n') if x.strip()]
            if lines:
                return L.LyricsDocument(source='LRCLIB', format='PLAIN', lines=lines)
        return None


# ---------------------------------------------------------------------------
# 汽水音乐：qishui sug 联想 → track_v2 详情 → seo_track 歌词 / 分享页兜底
# ---------------------------------------------------------------------------

class SodaProvider(Provider):
    source = 'SODA'
    budget = 12.0

    def _headers(self):
        return {'User-Agent': UA_IPHONE, 'Accept': 'application/json'}

    def search(self, query, keywords, limit=20):
        url = ('https://api.qishui.com/luna/pc/sug?aid=386088&device_platform=web&channel=pc_web'
               '&q=%s&sug_scene=main&sug_search_id=%s' % (_encode(keywords), uuid.uuid4()))
        root = _get(url, self._headers()).json()
        self._check(root)
        sugs = root.get('sugs') or []
        ids = []
        for item in sugs:
            if not isinstance(item, dict) or item.get('content_type') != 'track':
                continue
            tid = (((item.get('entity') or {}).get('track') or {}).get('id')) or ''
            if tid and tid not in ids:
                ids.append(str(tid))
            if len(ids) >= min(limit, 8):
                break
        out = []
        for tid in ids:
            try:
                root = _get(self._track_url('track_v2', tid), self._headers()).json()
                self._check(root)
                track = root.get('track') or {}
                if str(track.get('id')) != tid:
                    continue
                cand = self._candidate(track)
                if cand:
                    out.append(cand)
            except Exception:
                continue
        return out

    @staticmethod
    def _track_url(path: str, tid: str) -> str:
        return 'https://beta-luna.douyin.com/luna/h5/%s?track_id=%s&device_platform=web' % (path, _encode(tid))

    @staticmethod
    def _check(root: dict):
        if not isinstance(root, dict):
            raise RuntimeError('汽水音乐接口返回无效响应')
        status = root.get('status_code')
        if status is None:
            status = (root.get('status_info') or {}).get('status_code', 0)
        if status not in (0, None):
            raise RuntimeError('汽水音乐接口返回错误（%s）' % status)

    @staticmethod
    def _candidate(track: dict) -> Optional[L.LyricsCandidate]:
        tid = track.get('id')
        name = track.get('name')
        if not tid or not name:
            return None
        album = track.get('album') or {}
        artists = []
        for a in track.get('artists') or []:
            if isinstance(a, dict) and a.get('name'):
                artists.append(str(a['name']))
        dur = track.get('duration')
        cover = ''
        cover_obj = album.get('url_cover') or {}
        if isinstance(cover_obj, dict):
            urls = cover_obj.get('urls') or []
            base = urls[0] if urls else ''
            if base:
                if not base.endswith('/'):
                    cover = base
                elif cover_obj.get('uri') and re.match(r'^[A-Za-z0-9-]+$', str(cover_obj.get('template_prefix') or '')):
                    cover = '%s%s~%s-image.image' % (base, cover_obj['uri'], cover_obj['template_prefix'])
        return L.LyricsCandidate(
            source='SODA', remote_id=str(tid), title=str(name), artists=artists,
            album=str(album.get('name') or ''), duration_ms=int(dur) if dur else None, cover_url=cover,
        )

    def fetch(self, candidate):
        try:
            root = _get(self._track_url('seo_track', candidate.remote_id), self._headers()).json()
            self._check(root)
            seo = root.get('seo_track') or {}
            lyric = seo.get('lyric') or root.get('lyric') or {}
            content = lyric.get('content')
            if content and content.strip():
                doc = L.parse_online(content, 'SODA')
                translations = []
                cn = (lyric.get('translations') or {}).get('cn')
                if cn and cn.strip():
                    translations = L.parse_online(cn, 'SODA').lines
                return L.clean_document(L.merge_tracks(doc, translations, []), candidate)
        except Exception:
            pass
        try:
            return self._share(candidate)
        except Exception:
            return None

    def _share(self, candidate):
        page = _get('https://music.douyin.com/qishui/share/track?track_id=%s' % _encode(candidate.remote_id),
                    {'User-Agent': UA_IPHONE}).text
        marker = page.find('_ROUTER_DATA')
        if marker < 0:
            return None
        start = page.find('{', marker)
        if start < 0:
            return None
        depth = 0
        quoted = escaped = False
        end = -1
        for i in range(start, len(page)):
            ch = page[i]
            if quoted:
                if escaped:
                    escaped = False
                elif ch == '\\':
                    escaped = True
                elif ch == '"':
                    quoted = False
            elif ch == '"':
                quoted = True
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end <= start:
            return None
        data = json.loads(page[start:end])
        rows = ((((data.get('loaderData') or {}).get('track_page') or {}).get('audioWithLyricsOption') or {})
                .get('lyrics') or {}).get('sentences') or []
        lines = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            text = ''.join(str(w.get('text') or '') for w in (row.get('words') or []) if isinstance(w, dict))
            if text.strip():
                lines.append(L.LyricLine(start_ms=row.get('startMs'), end_ms=row.get('endMs'), text=text))
        if not lines:
            return None
        return L.LyricsDocument(source='SODA', format='LRC', lines=lines)


# ---------------------------------------------------------------------------
# Apple Music / lrc.red：lrc.red 目录（ISRC）→ TTML；回退 iTunes 搜索 + paxsenix TTML
# ---------------------------------------------------------------------------

class AppleProvider(Provider):
    source = 'APPLE'
    budget = 12.0
    LRC_RED = 'https://lrc.red'
    ID_PREFIX = 'lrc.red:'
    ISRC_RE = re.compile(r'^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$')

    def _lrc_red_headers(self):
        return {'User-Agent': SPW_UA, 'Accept': 'application/json, application/ttml+xml, application/xml'}

    def search(self, query, keywords, limit=20):
        try:
            rows = self._search_lrc_red(keywords, limit)
            if rows:
                return rows
        except Exception:
            pass
        return self._search_itunes(keywords, limit)

    def _search_lrc_red(self, keywords, limit):
        root = _get('%s/search.json?q=%s' % (self.LRC_RED, _encode(keywords)), self._lrc_red_headers()).json()
        hits = root.get('hits') or []
        out = []
        seen = set()
        for song in hits:
            if not isinstance(song, dict):
                continue
            isrc = str(song.get('isrc') or '')
            title = str(song.get('title') or '')
            artist = str(song.get('artist') or '')
            if not self.ISRC_RE.match(isrc) or not title or not artist:
                continue
            rid = self.ID_PREFIX + isrc
            if rid in seen:
                continue
            seen.add(rid)
            dur = None
            try:
                d = float(song.get('duration'))
                if 0 < d < 86400:
                    dur = int(round(d * 1000))
            except Exception:
                pass
            out.append(L.LyricsCandidate(
                source='APPLE', remote_id=rid, title=title, artists=L.split_artists(artist),
                album=str(song.get('album') or ''), duration_ms=dur,
                external_ids={'isrc': isrc},
                metadata={'source': ['lrc.red'], 'source_url': ['%s/s/%s' % (self.LRC_RED, isrc)]},
                cover_url='%s/s/%s.webp' % (self.LRC_RED, isrc),
            ))
            if len(out) >= limit:
                break
        return out

    def _search_itunes(self, keywords, limit):
        url = ('https://itunes.apple.com/search?term=%s&entity=song&country=us&limit=%d'
               % (_encode(keywords), max(1, min(50, limit))))
        root = _get(url, {'User-Agent': UA_DESKTOP}).json()
        out = []
        for song in root.get('results') or []:
            if not isinstance(song, dict):
                continue
            tid = song.get('trackId')
            title = song.get('trackName')
            if not tid or not title:
                continue
            cover = str(song.get('artworkUrl100') or '').replace('/100x100bb.', '/1200x1200bb.')
            out.append(L.LyricsCandidate(
                source='APPLE', remote_id=str(tid), title=str(title),
                artists=L.split_artists(str(song.get('artistName') or '')),
                album=str(song.get('collectionName') or ''),
                duration_ms=song.get('trackTimeMillis'),
                external_ids={'appleMusicId': str(tid)}, cover_url=cover,
            ))
            if len(out) >= limit:
                break
        return out

    def fetch(self, candidate):
        rid = candidate.remote_id
        if rid.startswith(self.ID_PREFIX):
            isrc = rid[len(self.ID_PREFIX):]
            if not self.ISRC_RE.match(isrc):
                return None
            try:
                raw = _get('%s/s/%s.ttml' % (self.LRC_RED, isrc), self._lrc_red_headers()).text
                doc = L.parse_ttml(raw, 'APPLE')
                return L.clean_document(doc, candidate)
            except Exception:
                return None
        # iTunes 目录 ID：paxsenix（Apple Music TTML 公共缓存/转发）
        safe_id = _encode(rid)
        for path in ('cache/%s' % safe_id, 'lyrics?id=%s&ttml=true' % safe_id):
            try:
                resp = _get('https://lyrics.paxsenix.org/apple-music/%s' % path,
                            {'User-Agent': UA_DESKTOP, 'Accept': 'application/ttml+xml, application/xml, application/json'})
                if resp.status_code != 200:
                    continue
                raw = resp.text.strip().lstrip('\ufeff').strip()
                if raw.startswith('{'):
                    try:
                        j = json.loads(raw)
                    except Exception:
                        continue
                    if str(j.get('error')).lower() == 'true':
                        continue
                    raw = j.get('ttmlContent') or j.get('ttml') or ''
                if not raw.strip().startswith('<'):
                    continue
                doc = L.parse_ttml(raw, 'APPLE')
                return L.clean_document(doc, candidate)
            except Exception:
                continue
        return None


# ---------------------------------------------------------------------------
# Unison：众包歌词 API（TTML 或 LRC）
# ---------------------------------------------------------------------------

class UnisonProvider(Provider):
    source = 'UNISON'
    budget = 14.0
    BASE = 'https://unison.betterlyrics.org'

    def search(self, query, keywords, limit=20):
        root = _get('%s/lyrics/search?q=%s' % (self.BASE, _encode(keywords)),
                    {'Accept': 'application/json', 'User-Agent': UA_DESKTOP}).json()
        if str(root.get('success')).lower() == 'false':
            return []
        out = []
        seen = set()
        for item in root.get('data') or []:
            if not isinstance(item, dict):
                continue
            cid = item.get('id')
            title = item.get('song')
            if cid is None or not title or str(cid) in seen:
                continue
            seen.add(str(cid))
            sync = str(item.get('syncType') or '').lower()
            quality = (L.QUALITY_KARAOKE_SYNCED if sync in ('richsync', 'syllable', 'word')
                       else L.QUALITY_LINE_SYNCED if sync in ('linesync', 'line', 'synced') else L.QUALITY_PLAIN)
            dur = item.get('duration')
            dur_ms = int(round(float(dur) * 1000)) if dur else None
            video_id = str(item.get('videoId') or '')
            out.append(L.LyricsCandidate(
                source='UNISON', remote_id=str(cid), title=str(title),
                artists=L.split_artists(str(item.get('artist') or '')),
                album=str(item.get('album') or ''), duration_ms=dur_ms, quality_hint=quality,
                external_ids={'isrc': str(item.get('isrc'))} if item.get('isrc') else {},
                cover_url='%s/song/%s' % (self.BASE, video_id) if video_id else '',
            ))
        return out[:limit]

    def fetch(self, candidate):
        root = _get('%s/lyrics/%s' % (self.BASE, _encode(candidate.remote_id)),
                    {'Accept': 'application/json', 'User-Agent': UA_DESKTOP}).json()
        if str(root.get('success')).lower() == 'false':
            return None
        data = root.get('data') or {}
        raw = data.get('lyrics')
        if not raw or not str(raw).strip():
            return None
        fmt = str(data.get('format') or '').lower()
        if fmt == 'ttml' or str(raw).lstrip().startswith('<tt'):
            doc = L.parse_ttml(raw, 'UNISON')
        else:
            doc = L.parse_online(raw, 'UNISON')
        return L.clean_document(doc, candidate)


# ---------------------------------------------------------------------------
# PetitLyrics（日文歌词）：GetPetitLyricsData.php → WSY 逐字 / 纯文本
# ---------------------------------------------------------------------------

def _xml_child_text(parent: Optional[ET.Element], tag: str) -> str:
    if parent is None:
        return ''
    for child in parent:
        if L._local(child.tag) == tag:
            return ''.join(child.itertext()).strip()
    return ''


class PetitLyricsProvider(Provider):
    source = 'PETITLYRICS'
    budget = 12.0
    ENDPOINT = 'https://p1.petitlyrics.com/api/GetPetitLyricsData.php'
    CLIENT_APP_ID = 'p1110417'

    def _form(self, extra: dict) -> dict:
        form = {
            'sdkVer': '1.3.1', 'userId': '0', 'appName': 'petitlyrics_android',
            'pkgName': 'com.ca51.petitlyrics', 'clientAppId': self.CLIENT_APP_ID,
            'terminalType': '10', 'maxCount': '10', 'index': '0',
        }
        form.update(extra)
        return form

    def search(self, query, keywords, limit=20):
        form = self._form({
            'key_title': query.title or keywords,
            'key_artist': (query.artists[0] if query.artists else ''),
            'lyricsType': '1', 'maxCount': str(max(1, min(20, limit))),
        })
        resp = _post(self.ENDPOINT, headers={'User-Agent': UA_DESKTOP}, data=form)
        songs = self._parse_songs(resp.text)
        out = []
        seen = set()
        for song in songs:
            cand = self._to_candidate(song)
            if cand and cand.remote_id not in seen:
                seen.add(cand.remote_id)
                out.append(cand)
        return out[:limit]

    @staticmethod
    def _parse_songs(xml_text: str):
        if not xml_text or '<' not in xml_text:
            return []
        try:
            root = ET.fromstring(xml_text.strip().lstrip('\ufeff'))
        except Exception:
            return []
        songs = []
        for elem in root.iter():
            if L._local(elem.tag) != 'song':
                continue
            info = {
                'lyricsId': _xml_child_text(elem, 'lyricsId'),
                'title': _xml_child_text(elem, 'title'),
                'artist': _xml_child_text(elem, 'artist'),
                'album': _xml_child_text(elem, 'album'),
                'duration': _xml_child_text(elem, 'duration'),
                'isrc': _xml_child_text(elem, 'isrc'),
                'writer': _xml_child_text(elem, 'writer'),
                'composer': _xml_child_text(elem, 'composer'),
                'availableLyricsType': _xml_child_text(elem, 'availableLyricsType'),
                'lyricsData': _xml_child_text(elem, 'lyricsData'),
            }
            songs.append(info)
        return songs

    def _to_candidate(self, song: dict) -> Optional[L.LyricsCandidate]:
        lid = str(song.get('lyricsId') or '').strip()
        title = str(song.get('title') or '').strip()
        if not lid or not title:
            return None
        try:
            avail = int(song.get('availableLyricsType') or 1)
        except Exception:
            avail = 1
        quality = L.QUALITY_KARAOKE_SYNCED if avail == 3 else (L.QUALITY_LINE_SYNCED if avail == 2 else L.QUALITY_PLAIN)
        dur = None
        try:
            d = int(song.get('duration') or 0)
            dur = d if d > 0 else None
        except Exception:
            dur = None
        return L.LyricsCandidate(
            source='PETITLYRICS', remote_id=lid, title=title,
            artists=L.split_artists(str(song.get('artist') or '')),
            album=str(song.get('album') or ''), duration_ms=dur, quality_hint=quality,
            external_ids={'isrc': str(song.get('isrc'))} if song.get('isrc') else {},
        )

    def _request_by_id(self, lyrics_id: str, lyrics_type: str) -> Optional[dict]:
        form = self._form({'key_lyricsId': lyrics_id, 'lyricsType': lyrics_type, 'maxCount': '1'})
        resp = _post(self.ENDPOINT, headers={'User-Agent': UA_DESKTOP}, data=form)
        songs = self._parse_songs(resp.text)
        return songs[0] if songs else None

    @staticmethod
    def _decode_payload(b64: str) -> Optional[str]:
        if not b64:
            return None
        try:
            raw = base64.b64decode(b64.strip())
        except Exception:
            return None
        if len(raw) >= 8 and raw[:8] == b'MHDROBJT':
            return 'MHDROBJT'
        return raw.decode('utf-8', 'replace')

    def fetch(self, candidate):
        lid = candidate.remote_id
        if not lid.isdigit():
            return None
        try:
            song = self._request_by_id(lid, '3')
            if song:
                decoded = self._decode_payload(str(song.get('lyricsData') or ''))
                if decoded and decoded != 'MHDROBJT':
                    doc = self._parse_wsy_xml(decoded)
                    if doc is not None:
                        cleaned = L.clean_document(doc, candidate)
                        if cleaned is not None:
                            return cleaned
        except Exception:
            pass
        try:
            song = self._request_by_id(lid, '1')
            if song:
                text = self._decode_payload(str(song.get('lyricsData') or ''))
                if text and text != 'MHDROBJT' and '<' not in text[:1]:
                    lines = [L.LyricLine(text=x.rstrip()) for x in text.replace('\r\n', '\n').replace('\r', '\n').split('\n') if x.strip()]
                    if lines:
                        return L.clean_document(L.LyricsDocument(source='PETITLYRICS', format='PLAIN', lines=lines), candidate)
        except Exception:
            pass
        return None

    @staticmethod
    def _parse_time_ms(raw: str) -> Optional[int]:
        value = (raw or '').strip()
        if not value:
            return None
        if value.isdigit():
            return int(value)
        m = re.match(r'^(\d+):(\d{2})(?:\.(\d{1,3}))?$', value)
        if not m:
            return None
        frac = m.group(3) or ''
        millis = 0 if not frac else (int(frac) * 100 if len(frac) == 1 else int(frac) * 10 if len(frac) == 2 else int(frac[:3]))
        return int(m.group(1)) * 60000 + int(m.group(2)) * 1000 + millis

    def _parse_wsy_xml(self, xml_text: str) -> Optional[L.LyricsDocument]:
        trimmed = xml_text.strip().lstrip('\ufeff')
        if not trimmed.startswith('<'):
            return None
        try:
            root = ET.fromstring(trimmed)
        except Exception:
            return None
        lines: List[L.LyricLine] = []
        for line_el in root.iter():
            if L._local(line_el.tag) != 'line':
                continue
            words: List[L.LyricWord] = []
            for w_el in line_el.iter():
                if L._local(w_el.tag) != 'word':
                    continue
                st = self._parse_time_ms(L._attr(w_el, 'starttime') or _xml_child_text(w_el, 'starttime'))
                if st is None:
                    continue
                en = self._parse_time_ms(L._attr(w_el, 'endtime') or _xml_child_text(w_el, 'endtime'))
                if en is None:
                    en = st
                wtext = _xml_child_text(w_el, 'wordstring') or ''.join(w_el.itertext())
                if wtext and st >= 0:
                    words.append(L.LyricWord(st, max(st, en), wtext))
            line_text = _xml_child_text(line_el, 'linestring') or ''.join(w.text for w in words)
            if not line_text.strip():
                continue
            st = self._parse_time_ms(L._attr(line_el, 'starttime'))
            en = self._parse_time_ms(L._attr(line_el, 'endtime'))
            if st is None and words:
                st = words[0].start_ms
            if en is None and words:
                en = words[-1].end_ms
            lines.append(L.LyricLine(start_ms=st, end_ms=(en if (st is not None and en is not None and en >= st) else None),
                                     text=line_text, words=words))
        if not lines:
            return None
        return L.LyricsDocument(source='PETITLYRICS', format='LRC', lines=lines)


# ---------------------------------------------------------------------------
# 索引型歌词源：AMLL TTML DB（jsdelivr 镜像）/ LunaBeat TTML Hub
# ---------------------------------------------------------------------------

def _cache_path(name: str) -> str:
    os.makedirs(_CACHE_DIR, exist_ok=True)
    return os.path.join(_CACHE_DIR, name)


def _index_search_text(value: str) -> str:
    return L.normalize(re.sub(r'[\[\]【】()（）·・._-]', ' ', value or ''))


class AmllProvider(Provider):
    source = 'AMLL'
    budget = 12.0
    INDEX_URLS = [
        'https://cdn.jsdelivr.net/gh/amll-dev/amll-ttml-db@main/metadata/raw-lyrics-index.jsonl',
        'https://fastly.jsdelivr.net/gh/amll-dev/amll-ttml-db@main/metadata/raw-lyrics-index.jsonl',
    ]
    RAW_BASES = [
        'https://cdn.jsdelivr.net/gh/amll-dev/amll-ttml-db@main/raw-lyrics',
        'https://fastly.jsdelivr.net/gh/amll-dev/amll-ttml-db@main/raw-lyrics',
    ]
    LEGACY_BASES = [
        'https://cdn.jsdelivr.net/gh/amll-dev/amll-ttml-db@main/am-lyrics',
        'https://fastly.jsdelivr.net/gh/amll-dev/amll-ttml-db@main/am-lyrics',
    ]
    TTL = 6 * 3600
    _lock = threading.Lock()
    _entries = None
    _loaded_at = 0.0

    def _ensure_index(self):
        with self._lock:
            now = time.time()
            path = _cache_path('amll-index.jsonl')
            fresh_file = os.path.exists(path) and (now - os.path.getmtime(path) < self.TTL)
            if self._entries is not None and (now - self._loaded_at < self.TTL):
                return
            if fresh_file:
                try:
                    self._entries = self._load(path)
                    self._loaded_at = now
                except Exception:
                    self._entries = None
            if self._entries is not None and self._loaded_at > 0:
                return
            # 需要下载索引（try each mirror）
            for url in self.INDEX_URLS:
                try:
                    resp = _get(url, {'User-Agent': UA_DESKTOP}, timeout=(5, 25))
                    if resp.status_code != 200 or len(resp.content) < 1000:
                        continue
                    with open(path, 'w', encoding='utf-8') as fh:
                        fh.write(resp.text)
                    self._entries = self._load(path)
                    self._loaded_at = now
                    return
                except Exception:
                    continue
            # 下载失败：退回旧缓存
            if os.path.exists(path):
                try:
                    self._entries = self._load(path)
                    self._loaded_at = now
                except Exception:
                    self._entries = []

    @staticmethod
    def _load(path: str):
        entries = []
        with open(path, 'r', encoding='utf-8') as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    root = json.loads(line)
                except Exception:
                    continue
                meta = {}
                for pair in root.get('metadata') or []:
                    try:
                        meta[str(pair[0])] = [str(x) for x in pair[1]]
                    except Exception:
                        continue
                raw_file = str(root.get('rawLyricFile') or '').strip()
                rid = raw_file or str(root.get('id') or '').strip()
                titles = [t for t in meta.get('musicName', []) if t.strip()]
                if not titles:
                    continue
                artists = meta.get('artists', [])
                albums = meta.get('album', [])
                ids = {k: v for k, v in meta.items() if k.lower().endswith('id')}
                title_norm = [_index_search_text(t) for t in titles]
                fields = []
                for s in titles + artists + albums:
                    t = _index_search_text(s)
                    fields.append(t)
                    fields.append(t.replace(' ', ''))
                entries.append({'id': rid, 'titles': titles, 'artists': artists, 'albums': albums,
                                'ids': ids, 'raw_file': raw_file, 'title_norm': title_norm,
                                'fields': list(dict.fromkeys(fields))})
        return entries

    def search(self, query, keywords, limit=20):
        self._ensure_index()
        entries = self._entries or []
        if not entries:
            return []
        text = _index_search_text(keywords)
        compact = text.replace(' ', '')
        tokens = [t for t in text.split(' ') if t]
        if not tokens:
            return []
        matched = []
        for e in entries:
            if not all(any(tok in f for f in e['fields']) for tok in tokens):
                continue
            rank = 1
            if any(t.replace(' ', '') == compact for t in e['title_norm']):
                rank = 3
            elif any(text in t or compact in t.replace(' ', '') for t in e['title_norm']):
                rank = 2
            score = max((L.similarity(query.title, t) for t in e['titles']), default=0.0) * 0.7 + \
                L.similarity(' '.join(query.artists), ' '.join(e['artists'])) * 0.3
            matched.append((rank, score, e))
        matched.sort(key=lambda x: (-x[0], -x[1]))
        out = []
        seen = set()
        for rank, score, e in matched:
            if e['id'] in seen:
                continue
            seen.add(e['id'])
            title = max(e['titles'], key=lambda t: L.similarity(query.title, t)) if e['titles'] else ''
            album = max(e['albums'], key=lambda t: L.similarity(query.album, t)) if e['albums'] else ''
            url = (self.RAW_BASES[0] + '/' + e['raw_file']) if e['raw_file'] else (self.LEGACY_BASES[0] + '/' + e['id'] + '.ttml')
            out.append(L.LyricsCandidate(
                source='AMLL', remote_id=e['id'], title=title, artists=list(e['artists']), album=album,
                quality_hint=L.QUALITY_KARAOKE_SYNCED,
                external_ids={k: (v[0] if v else '') for k, v in e['ids'].items()},
                context={'url': url, 'raw_file': e['raw_file']},
            ))
            if len(out) >= limit:
                break
        return out

    def fetch(self, candidate):
        raw_file = candidate.context.get('raw_file')
        urls = []
        if raw_file:
            urls += [b + '/' + raw_file for b in self.RAW_BASES]
        else:
            urls += [b + '/' + candidate.remote_id + '.ttml' for b in self.LEGACY_BASES]
        for url in urls:
            try:
                resp = _get(url, {'User-Agent': UA_DESKTOP})
                if resp.status_code != 200 or '<' not in resp.text[:200]:
                    continue
                doc = L.parse_ttml(resp.text, 'AMLL')
                return L.clean_document(doc, candidate)
            except Exception:
                continue
        return None


class LunaBeatProvider(Provider):
    source = 'LUNABEAT'
    budget = 14.0
    BASE = 'https://2755337087.github.io/ttml-hub'
    API = BASE + '/api/v1'
    MANIFEST = API + '/manifest.json'
    TTL = 6 * 3600
    _lock = threading.Lock()
    _entries = None
    _revision = None
    _loaded_at = 0.0

    def _ensure_index(self):
        with self._lock:
            now = time.time()
            if self._entries is not None and (now - self._loaded_at < self.TTL):
                return
            cache_index = _cache_path('lunabeat-index.json')
            if os.path.exists(cache_index):
                try:
                    if now - os.path.getmtime(cache_index) < self.TTL:
                        self._entries = self._load(cache_index)
                        self._loaded_at = now
                        return
                except Exception:
                    pass
            try:
                manifest = _get(self.MANIFEST, {'User-Agent': UA_DESKTOP}, timeout=(5, 20)).json()
                index_file = str(manifest.get('index') or '')
                if not index_file or '..' in index_file or index_file.startswith('/'):
                    raise RuntimeError('LunaBeat manifest 缺少 index')
                resp = _get('%s/%s' % (self.API, index_file), {'User-Agent': UA_DESKTOP}, timeout=(5, 30))
                if resp.status_code != 200:
                    raise RuntimeError('LunaBeat 索引下载失败')
                raw_bytes = resp.content
                expected_sha = str(manifest.get('indexSha256') or '').lower()
                if expected_sha and hashlib.sha256(raw_bytes).hexdigest() != expected_sha:
                    raise RuntimeError('LunaBeat 索引校验失败')
                tmp = cache_index + '.tmp'
                with open(tmp, 'wb') as fh:
                    fh.write(raw_bytes)
                os.replace(tmp, cache_index)
                self._entries = self._load(cache_index)
                self._loaded_at = now
            except Exception:
                if os.path.exists(cache_index):
                    try:
                        self._entries = self._load(cache_index)
                        self._loaded_at = now
                    except Exception:
                        self._entries = []
                elif self._entries is None:
                    self._entries = []

    @staticmethod
    def _load(path: str):
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        entries = []
        for s in data.get('songs') or []:
            if not isinstance(s, dict):
                continue
            sid = str(s.get('id') or '').strip()
            title = str(s.get('title') or '').strip()
            if not sid or not title:
                continue
            artists = [str(a) for a in (s.get('artists') or []) if a]
            album_primary = str(s.get('album') or '')
            albums = list(dict.fromkeys([x for x in [album_primary] + [str(a) for a in (s.get('albums') or [])] if x]))
            source_ids = {}
            for k, v in (s.get('sourceIds') or {}).items():
                if isinstance(v, list):
                    source_ids[k] = [str(x) for x in v if x]
                elif v:
                    source_ids[k] = [str(v)]
            title_norm = _index_search_text(title)
            fields = []
            for x in [title] + artists + albums:
                t = _index_search_text(x)
                fields.append(t)
                fields.append(t.replace(' ', ''))
            entries.append({'id': sid, 'title': title, 'artists': artists, 'albums': albums,
                            'source_ids': source_ids, 'path': str(s.get('path') or ''),
                            'sha256': str(s.get('sha256') or '').lower(), 'title_norm': title_norm,
                            'fields': list(dict.fromkeys(fields))})
        return entries

    def search(self, query, keywords, limit=20):
        self._ensure_index()
        entries = self._entries or []
        if not entries:
            return []
        text = _index_search_text(keywords)
        compact = text.replace(' ', '')
        tokens = [t for t in text.split(' ') if t]
        if not tokens:
            return []
        matched = []
        for e in entries:
            if not all(any(tok in f for f in e['fields']) for tok in tokens):
                continue
            if e['title_norm'].replace(' ', '') == compact:
                rank = 3
            elif text in e['title_norm'] or compact in e['title_norm'].replace(' ', ''):
                rank = 2
            else:
                rank = 1
            score = L.similarity(query.title, e['title']) * 0.7 + \
                L.similarity(' '.join(query.artists), ' '.join(e['artists'])) * 0.3
            matched.append((rank, score, e))
        matched.sort(key=lambda x: (-x[0], -x[1]))
        out = []
        seen = set()
        for _, _, e in matched:
            if e['id'] in seen:
                continue
            seen.add(e['id'])
            album = max(e['albums'], key=lambda a: L.similarity(query.album, a)) if e['albums'] else ''
            ctx = {'url': '%s/%s' % (self.BASE, e['path'])}
            if e['sha256']:
                ctx['sha256'] = e['sha256']
            out.append(L.LyricsCandidate(
                source='LUNABEAT', remote_id=e['id'], title=e['title'], artists=list(e['artists']),
                album=album, quality_hint=L.QUALITY_KARAOKE_SYNCED,
                external_ids={k: (v[0] if v else '') for k, v in e['source_ids'].items()},
                context=ctx,
            ))
            if len(out) >= limit:
                break
        return out

    def fetch(self, candidate):
        url = candidate.context.get('url') or ''
        if not url.startswith(self.BASE + '/'):
            return None
        try:
            resp = _get(url, {'User-Agent': UA_DESKTOP})
            if resp.status_code != 200:
                return None
            data = resp.content
            expected = candidate.context.get('sha256')
            if expected and hashlib.sha256(data).hexdigest() != expected:
                return None
            doc = L.parse_ttml(data.decode('utf-8', 'replace'), 'LUNABEAT')
            return L.clean_document(doc, candidate)
        except Exception:
            return None


# ===========================================================================
# 编排：渐进派发 + 录音匹配门槛 + 歌词质量排序（移植 LyricsResolver / LyricsSelectionPolicy）
# ===========================================================================

PRIMARY_SOURCES = {'AMLL', 'QQ', 'KUGOU', 'NETEASE'}

_PROVIDERS: Dict[str, Provider] = {}


def _get_provider(source: str) -> Optional[Provider]:
    if source not in _PROVIDERS:
        cls = {
            'AMLL': AmllProvider, 'QQ': QqProvider, 'KUGOU': KugouProvider, 'NETEASE': NeteaseProvider,
            'LUNABEAT': LunaBeatProvider, 'UNISON': UnisonProvider, 'LRCLIB': LrclibProvider,
            'SODA': SodaProvider, 'KUWO': KuwoProvider, 'APPLE': AppleProvider,
            'PETITLYRICS': PetitLyricsProvider,
        }.get(source)
        if cls is None:
            return None
        _PROVIDERS[source] = cls()
    return _PROVIDERS[source]


DEFAULT_ENABLED_SOURCES = ['AMLL', 'QQ', 'KUGOU', 'NETEASE', 'LUNABEAT', 'UNISON', 'LRCLIB', 'SODA',
                           'KUWO', 'APPLE', 'PETITLYRICS']


@dataclass
class FetchedLyrics:
    candidate: L.LyricsCandidate
    document: L.LyricsDocument
    match_score: float
    same_recording: bool
    profile: L.LyricsQualityProfile


def _compare_fetched(left: FetchedLyrics, right: FetchedLyrics) -> int:
    return L.compare_ranked(
        L.RankedLyric(left.profile, left.match_score, left.same_recording, left.candidate.source),
        L.RankedLyric(right.profile, right.match_score, right.same_recording, right.candidate.source),
    )


def _select_best(items: List[FetchedLyrics]) -> Optional[FetchedLyrics]:
    best = None
    for it in items:
        if best is None or _compare_fetched(it, best) < 0:
            best = it
    return best


def _can_stop_early(best: FetchedLyrics, pending_sources: List[str]) -> bool:
    if not pending_sources:
        return True
    profile = best.profile
    best_priority = L.SOURCE_PRIORITY.get(best.candidate.source, 99)
    if profile.is_absolute_ceiling and not any(L.SOURCE_PRIORITY.get(s, 99) < best_priority for s in pending_sources):
        return True
    if not profile.is_sufficiently_good:
        return False
    if (best.candidate.source == 'AMLL' and best.same_recording
            and (profile.structural_richness >= 1 or profile.secondary_richness == 2)):
        return True
    primary_pending = any(s in PRIMARY_SOURCES for s in pending_sources)
    if not primary_pending and (profile.structural_richness >= 1
                                or best.candidate.source == 'AMLL' or best.same_recording):
        return True
    if profile.secondary_richness == 2 and not any(L.SOURCE_PRIORITY.get(s, 99) < best_priority for s in pending_sources):
        return True
    return False


def _resolve_provider(provider: Provider, query: L.TrackQuery, deadline: float, need_timeline: bool,
                      cancel_event, logger) -> Optional[FetchedLyrics]:
    candidates: Dict[str, L.LyricsCandidate] = {}
    winner = None
    reason = ''
    queries = provider.search_queries(query)
    if provider.source == 'PETITLYRICS':
        queries = queries[:2]
    else:
        queries = queries[:3]
    for kw in queries:
        if time.time() >= deadline:
            break
        if cancel_event is not None and cancel_event.is_set():
            return None
        try:
            rows = provider.search(query, kw, 20)
        except Exception as exc:
            reason = '%s: %s' % (type(exc).__name__, str(exc)[:80])
            _log(logger, '[spw] %s search fail: %s' % (provider.source, reason))
            continue
        for c in rows or []:
            candidates.setdefault(c.remote_id, c)
        if not candidates:
            continue
        decision = L.decide(query, list(candidates.values()))
        if decision.winner is not None:
            winner = decision.winner
            break
    if winner is None:
        if candidates and not reason:
            decision = L.decide(query, list(candidates.values()))
            top = decision.ranked[0] if decision.ranked else None
            reason = 'no winner(cands=%d, top=%s)' % (
                len(candidates), ('%.3f/amb=%s' % (top.score, decision.ambiguous)) if top else '-')
        _log(logger, '[spw] %s miss: %s' % (provider.source, reason or 'no candidate'))
        return None
    if time.time() >= deadline:
        return None
    try:
        doc = provider.fetch(winner.candidate)
    except Exception as exc:
        _log(logger, '[spw] %s fetch fail: %s: %s' % (provider.source, type(exc).__name__, str(exc)[:80]))
        return None
    if doc is None or not doc.lines:
        _log(logger, '[spw] %s fetch empty (%s - %s)' % (provider.source, winner.candidate.title, winner.candidate.remote_id))
        return None
    if need_timeline and doc.quality == L.QUALITY_PLAIN:
        _log(logger, '[spw] %s plain only, skip (need_timeline)' % provider.source)
        return None
    profile = L.quality_profile(doc, query.duration_ms)
    return FetchedLyrics(winner.candidate, doc, winner.score, winner.same_recording, profile)


def resolve(query: L.TrackQuery, need_timeline: bool = False, cancel_event=None, logger=None,
            sources: Optional[List[str]] = None, total_budget: float = 22.0,
            per_source_budget: float = 12.0) -> dict:
    """按 SPW 逻辑并发检索并选出最佳歌词。返回 dict（永远是 dict，不抛异常）。"""
    empty = {'lyric': '', 'source': '', 'source_key': '', 'matched_name': '', 'matched_artist': '',
             'matched_duration': 0, 'cover_urls': [], 'detail': '', 'quality': 0, 'score': 0.0}
    if not query.title:
        return empty
    enabled = [s for s in (sources or DEFAULT_ENABLED_SOURCES) if s != 'LOCAL']
    ordered = sorted(enabled, key=L.search_priority)
    providers = [p for p in (_get_provider(s) for s in ordered) if p is not None]
    if not providers:
        return empty
    started = time.time()
    overall_deadline = started + total_budget
    cancel_flag = threading.Event()

    def worker(provider: Provider):
        own_deadline = min(overall_deadline, time.time() + min(provider.budget, per_source_budget))
        return _resolve_provider(provider, query, own_deadline, need_timeline, cancel_flag, logger)

    results: List[FetchedLyrics] = []
    pending_sources = [p.source for p in providers]
    pool = ThreadPoolExecutor(max_workers=5, thread_name_prefix='spw')
    fut_map = {}
    try:
        idx = 0
        # 先派发前 5 个（按 searchPriority：AMLL→QQ→KUGOU→NETEASE→LUNABEAT…）
        while idx < len(providers) and len(fut_map) < 5:
            fut = pool.submit(worker, providers[idx])
            fut_map[fut] = providers[idx].source
            idx += 1
        while fut_map:
            if cancel_event is not None and cancel_event.is_set():
                break
            remaining = overall_deadline - time.time()
            if remaining <= 0:
                break
            done, _ = wait(list(fut_map.keys()), timeout=min(remaining, 0.5), return_when=FIRST_COMPLETED)
            for fut in done:
                src = fut_map.pop(fut)
                if src in pending_sources:
                    pending_sources.remove(src)
                try:
                    item = fut.result()
                except Exception as exc:
                    item = None
                    _log(logger, '[spw] %s worker error: %s' % (src, str(exc)[:80]))
                if item is not None:
                    results.append(item)
            # 补充派发：有空位就继续按顺序派发后面的来源
            while idx < len(providers) and len(fut_map) < 5:
                fut = pool.submit(worker, providers[idx])
                fut_map[fut] = providers[idx].source
                idx += 1
            best = _select_best(results)
            if best is not None:
                pending = [s for s in pending_sources]
                if _can_stop_early(best, pending):
                    cancel_flag.set()
                    break
    finally:
        cancel_flag.set()
        for fut in fut_map:
            fut.cancel()
        pool.shutdown(wait=False)

    best = _select_best(results)
    elapsed_ms = int((time.time() - started) * 1000)
    if best is None:
        empty['detail'] = 'no lyrics (%dms)' % elapsed_ms
        _log(logger, '[spw] resolve none for %s - %s (%dms)' % (query.title, ' / '.join(query.artists), elapsed_ms))
        return empty
    lyric = L.document_to_lrc(best.document)
    if not lyric.strip():
        empty['detail'] = 'empty lrc'
        return empty
    cand = best.candidate
    cover_urls = []
    if cand.cover_url:
        cover_urls.append(cand.cover_url)
    out = {
        'lyric': lyric,
        'source': L.SOURCE_DISPLAY.get(cand.source, cand.source),
        'source_key': cand.source,
        'matched_name': cand.title,
        'matched_artist': ' / '.join(cand.artists),
        'matched_duration': int((cand.duration_ms or 0) / 1000),
        'cover_urls': cover_urls,
        'quality': best.document.quality,
        'score': best.match_score,
        'detail': '%s q=%d lines=%d score=%.3f same=%s (%dms)' % (
            cand.source, best.document.quality, best.profile.line_count, best.match_score,
            best.same_recording, elapsed_ms),
    }
    _log(logger, '[spw] resolved %s' % out['detail'])
    return out