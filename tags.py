# -*- coding: utf-8 -*-
"""音频标签读写封装（mutagen）。

支持 MP3 / FLAC / OGG / M4A 等常见容器，统一读取 / 写回歌词、封面、
标题、艺人、专辑，并读取音质信息（码率 / 采样率 / 时长 / 是否无损）。
"""

import os
import re
import time
import base64

from mutagen.mp3 import MP3
from mutagen.id3 import USLT, APIC
from mutagen.flac import FLAC, Picture
from mutagen.oggvorbis import OggVorbis
from mutagen.mp4 import MP4, MP4Cover

import lyric_norm

AUDIO_EXTS = {'.mp3', '.flac', '.m4a', '.ogg', '.oga', '.opus', '.wma', '.ape', '.wav'}
COVER_IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.webp', '.bmp'}

# 历史回收站目录（扫描时跳过，避免旧备份曲目重新出现）
TRASH_DIR_NAME = '.song-keeper-trash'
SKIP_DIRS = {TRASH_DIR_NAME}

# 同目录常见封面文件名（去扩展名小写匹配）
COVER_FILENAMES = {'cover', 'folder', '封面', 'album', 'front', 'folder.png'}


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------

def scan_folder(folder: str, recursive: bool = True) -> list:
    tracks = []
    if not folder or not os.path.isdir(folder):
        return tracks
    walker = os.walk(folder) if recursive else [(folder, os.listdir(folder), [])]
    for root, dirs, files in walker:
        # 跳过回收站目录与隐藏目录，避免被删曲目重新出现
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith('.')]
        for name in files:
            ext = os.path.splitext(name)[1].lower()
            if ext in AUDIO_EXTS:
                tracks.append({
                    'path': os.path.join(root, name),
                    'filename': name,
                    'ext': ext,
                })
    tracks.sort(key=lambda t: t['filename'].lower())
    return tracks


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------

def _open_audio(path: str):
    ext = os.path.splitext(path)[1].lower()
    if ext == '.mp3':
        return MP3(path), 'mp3'
    if ext == '.flac':
        return FLAC(path), 'flac'
    if ext in ('.ogg', '.oga'):
        return OggVorbis(path), 'ogg'
    if ext == '.m4a':
        return MP4(path), 'm4a'
    from mutagen import File as MutagenFile
    audio = MutagenFile(path)
    return audio, 'other'


def _first(values):
    if not values:
        return ''
    v = values[0]
    return '' if v is None else str(v)


def _split_filename(stem: str) -> tuple:
    """从文件名（去扩展名）解析标题 / 艺人。

    常见命名：`标题 - 艺人`、`标题 - 艺人 - 专辑`；拆不开时整串作为标题。
    """
    parts = [p.strip() for p in re.split(r'\s[-–—]\s', stem) if p.strip()]
    if len(parts) >= 2:
        return parts[0], parts[1]
    return stem.strip(), ''


# FLAC / OGG 里歌词可能落在不同 Vorbis 注释键上
LYRIC_KEYS = ('LYRICS', 'UNSYNCEDLYRICS', 'UNSYNCED LYRICS', 'LYRIC', 'lyrics')


def _lrc_stamp(ms: int) -> str:
    """毫秒 → [mm:ss.xx]，用于把 SYLT 同步歌词转成 LRC 文本。"""
    cs = int(max(0, ms) // 10)
    mm, rem = divmod(cs, 6000)
    ss, c = divmod(rem, 100)
    return '[%02d:%02d.%02d]' % (mm, ss, c)


def read_sylt(tags) -> str:
    """ID3v2 SYLT（同步歌词帧）转 LRC。很多播放器优先显示 SYLT，必须一并识别。"""
    if tags is None:
        return ''
    for sylt in tags.getall('SYLT'):
        pairs = getattr(sylt, 'text', None) or []
        lines = []
        for item in pairs:
            try:
                text, ms = str(item[0]).strip(), int(item[1])
            except (IndexError, TypeError, ValueError):
                continue
            if text:
                lines.append(_lrc_stamp(ms) + text)
        if lines:
            return '\n'.join(lines)
    return ''


def has_sylt(audio, fmt: str) -> bool:
    """是否含 SYLT 同步歌词帧（仅 MP3）。"""
    if fmt != 'mp3' or audio.tags is None:
        return False
    return bool(audio.tags.getall('SYLT'))


def read_lyric(audio, fmt: str) -> str:
    """返回原始内嵌歌词字符串（可能含字面转义 / 占位）。

    MP3 优先 USLT；没有 USLT 时回退解析 SYLT，避免「工具看不见、播放器却按旧词轴显示」。
    """
    if fmt == 'mp3':
        tags = audio.tags
        if tags is None:
            return ''
        for uslt in tags.getall('USLT'):
            text = getattr(uslt, 'text', '') or ''
            if str(text).strip():
                return str(text)
        return read_sylt(tags)
    if fmt in ('flac', 'ogg'):
        # 不同来源写入的键不一致，玩家软件读哪个都可能，必须全部识别
        for key in LYRIC_KEYS:
            val = _first(audio.get(key))
            if val:
                return val
        return ''
    if fmt == 'm4a':
        return _first(audio.get('\xa9lyr'))
    for key in ('LYRICS', 'lyrics', '\xa9lyr'):
        if key in audio:
            return _first(audio[key])
    return ''


def read_cover(audio, fmt: str):
    """返回 (cover_bytes, mime)；无封面返回 (None, '')。"""
    if fmt == 'mp3':
        tags = audio.tags
        if tags is None:
            return None, ''
        for apic in tags.getall('APIC'):
            if apic.data:
                return bytes(apic.data), (apic.mime or 'image/jpeg')
        return None, ''
    if fmt == 'flac':
        pics = audio.pictures
        if pics:
            p = pics[0]
            return bytes(p.data), (p.mime or 'image/jpeg')
        return None, ''
    if fmt == 'ogg':
        # Xiph metadata_block_picture 注释块：base64 编码的 FLAC 图片块
        for b in (audio.get('metadata_block_picture') or []):
            try:
                blob = base64.b64decode(b)
                p = Picture(blob)
                if p.data:
                    return bytes(p.data), p.mime or 'image/jpeg'
            except Exception:
                continue
        return None, ''
    if fmt == 'm4a':
        covr = audio.get('covr') or []
        if covr:
            data = bytes(covr[0])
            fmt_enc = covr[0].imageformat
            mime = 'image/png' if fmt_enc == MP4Cover.FORMAT_PNG else 'image/jpeg'
            return data, mime
        return None, ''
    return None, ''


def read_meta(audio, fmt: str) -> dict:
    if fmt == 'mp3':
        tags = audio.tags or {}
        return {
            'title': _first(tags.getall('TIT2')) if hasattr(tags, 'getall') else '',
            'artist': _first(tags.getall('TPE1')) if hasattr(tags, 'getall') else '',
            'album': _first(tags.getall('TALB')) if hasattr(tags, 'getall') else '',
        }
    if fmt == 'm4a':
        return {
            'title': _first(audio.get('\xa9nam')),
            'artist': _first(audio.get('\xa9ART')),
            'album': _first(audio.get('\xa9alb')),
        }
    return {
        'title': _first(audio.get('TITLE')),
        'artist': _first(audio.get('ARTIST')),
        'album': _first(audio.get('ALBUM')),
    }


def read_quality(audio, ext: str) -> dict:
    info = getattr(audio, 'info', None)
    bitrate = getattr(info, 'bitrate', 0) or 0
    sample_rate = getattr(info, 'sample_rate', 0) or 0
    length = getattr(info, 'length', 0) or 0
    if bitrate:
        bitrate = int(bitrate / 1000)  # kbps
    lossless = ext in ('.flac', '.wav', '.ape')
    return {
        'duration': round(float(length), 1) if length else 0,
        'bitrate': bitrate,
        'sample_rate': sample_rate,
        'lossless': lossless,
    }


def quality_score(audio, ext: str) -> int:
    """组内优选打分：无损 > 高码率 > 低码率，采样率 / 时长为辅。"""
    q = read_quality(audio, ext)
    score = 0
    score += q['bitrate']
    score += q['sample_rate'] / 1000
    score += q['duration'] / 10
    if q['lossless']:
        score += 320  # 无损保底加权
    return int(score)


def inspect_track(path: str) -> dict:
    """读取单首曲目并生成分析报告（不写盘）。"""
    report = {'path': path, 'filename': os.path.basename(path)}
    try:
        report['size'] = os.path.getsize(path)
    except OSError:
        report['size'] = 0
    try:
        audio, fmt = _open_audio(path)
        ext = os.path.splitext(path)[1].lower()
        report['format'] = fmt
        raw_lyric = read_lyric(audio, fmt)
        normalized = lyric_norm.normalize_lyric(raw_lyric)
        issues = lyric_norm.detect_issues(raw_lyric, normalized)
        cover_bytes, cover_mime = read_cover(audio, fmt)
        meta = read_meta(audio, fmt)
        quality = read_quality(audio, ext)
        fb_title, fb_artist = _split_filename(os.path.splitext(report['filename'])[0])

        report.update({
            'title': meta['title'] or fb_title,
            'artist': meta['artist'] or fb_artist,
            'album': meta['album'],
            'raw_lyric': raw_lyric,
            'lyric': normalized,
            'issues': issues,
            'issue_labels': [lyric_norm.describe_issue(i) for i in issues],
            'has_lyric': bool(normalized),
            'has_timestamp': lyric_norm.has_timestamp(normalized),
            'lyric_format': lyric_norm.lyric_format(normalized),
            'time_lines': lyric_norm.count_timestamp_lines(normalized),
            'line_count': len([ln for ln in normalized.split('\n') if ln.strip()]),
            'has_cover': bool(cover_bytes),
            'cover_mime': cover_mime,
            'cover_size': len(cover_bytes) if cover_bytes else 0,
            'has_sylt': has_sylt(audio, fmt),
            'lrc_file': external_lrc_path(path),
            **quality,
            'ok': not (lyric_norm.FIXABLE_ISSUES & set(issues)),
        })
    except Exception as exc:
        report.update({
            'format': 'unknown', 'issues': ['read_error'],
            'issue_labels': [f'读取失败：{exc.__class__.__name__}'],
            'raw_lyric': '', 'lyric': '', 'has_lyric': False,
            'has_timestamp': False, 'lyric_format': 'empty',
            'time_lines': 0, 'line_count': 0,
            'has_cover': False, 'cover_mime': '', 'cover_size': 0,
            'has_sylt': False, 'lrc_file': '',
            'duration': 0, 'bitrate': 0, 'sample_rate': 0, 'lossless': False,
            'size': 0, 'error': str(exc), 'ok': False,
        })
    return report


# ---------------------------------------------------------------------------
# 外部资源（同目录 .lrc / 封面图）
# ---------------------------------------------------------------------------

def _read_lrc_file(lrc_path: str) -> str:
    for enc in ('utf-8', 'utf-8-sig', 'gb18030', 'gbk'):
        try:
            with open(lrc_path, 'r', encoding=enc) as fp:
                return fp.read()
        except (UnicodeDecodeError, OSError):
            continue
    return ''


def find_external_lrc(audio_path: str) -> str:
    """同目录同名 .lrc；返回规范化后的歌词，找不到返回 ''。"""
    base = os.path.splitext(audio_path)[0]
    for ext in ('.lrc', '.LRC'):
        candidate = base + ext
        if os.path.isfile(candidate):
            return lyric_norm.normalize_lyric(_read_lrc_file(candidate))
    return ''


def external_lrc_path(audio_path: str) -> str:
    """同目录同名 .lrc 的实际路径，没有返回 ''。"""
    base = os.path.splitext(audio_path)[0]
    for ext in ('.lrc', '.LRC'):
        candidate = base + ext
        if os.path.isfile(candidate):
            return candidate
    return ''


def write_external_lrc(audio_path: str, lyric: str) -> str:
    """把校准后的词轴同步写回同名 .lrc。

    不少播放器优先读外部 .lrc 而不是内嵌标签，外部词轴不跟着改，就会出现
    「标签已修好、播放器仍是旧时间轴」的假象。返回写入路径，失败返回 ''。
    """
    path = external_lrc_path(audio_path)
    if not path or not lyric:
        return ''
    try:
        with open(path, 'w', encoding='utf-8', newline='\n') as fp:
            fp.write(lyric)
        return path
    except OSError:
        return ''


def find_external_cover(audio_path: str):
    """同目录封面图：优先同名图片，其次常见封面文件名。返回 (bytes, mime)。"""
    base_dir = os.path.dirname(audio_path)
    base = os.path.splitext(os.path.basename(audio_path))[0]
    candidates = []
    for ext in COVER_IMAGE_EXTS:
        candidates.append(os.path.join(base_dir, base + ext))
    for name in COVER_FILENAMES:
        for ext in COVER_IMAGE_EXTS:
            candidates.append(os.path.join(base_dir, name + ext))
    for candidate in candidates:
        if os.path.isfile(candidate):
            ext = os.path.splitext(candidate)[1].lower()
            mime = 'image/png' if ext == '.png' else 'image/jpeg'
            try:
                with open(candidate, 'rb') as fp:
                    return fp.read(), mime
            except OSError:
                continue
    return None, ''


# ---------------------------------------------------------------------------
# 写回
# ---------------------------------------------------------------------------

def _ensure_mp3_tags(audio):
    if audio.tags is None:
        audio.add_tags()
    return audio.tags


def write_lyric(audio, fmt: str, lyric: str):
    lyric = lyric_norm.normalize_lyric(lyric)
    if fmt == 'mp3':
        tags = _ensure_mp3_tags(audio)
        # USLT 与 SYLT 都要清掉：残留的 SYLT 会被播放器优先显示，导致「改了还是老词轴」
        for frame_id in ('USLT', 'SYLT'):
            if tags.getall(frame_id):
                tags.delall(frame_id)
        tags.add(USLT(encoding=3, lang='eng', desc='', text=lyric))
    elif fmt in ('flac', 'ogg'):
        # 沿用已有键，避免播放器读的键没被更新
        keys = [k for k in LYRIC_KEYS if k in audio] or ['LYRICS']
        for k in keys:
            audio[k] = [lyric]
        if 'LYRICS' not in keys:
            audio['LYRICS'] = [lyric]
    elif fmt == 'm4a':
        audio['\xa9lyr'] = [lyric]
    else:
        audio['LYRICS'] = [lyric]
        if 'UNSYNCEDLYRICS' in audio:
            audio['UNSYNCEDLYRICS'] = [lyric]


def write_cover(audio, fmt: str, data: bytes, mime: str) -> bool:
    """内嵌封面。返回 True 表示已写入；False 表示容器/格式不支持。
    M4A 的 MP4Cover 仅接受 JPEG/PNG，其余格式（webp/gif/avif）不强行写入，避免损坏文件；
    OGG 经 metadata_block_picture 注释块内嵌封面。"""
    if not data:
        return False
    if fmt == 'mp3':
        tags = _ensure_mp3_tags(audio)
        for old in tags.getall('APIC'):
            tags.delall(old.FrameID)
        tags.add(APIC(encoding=3, mime=mime, type=3, desc='', data=data))
        return True
    elif fmt == 'flac':
        audio.clear_pictures()
        pic = Picture()
        pic.type = 3          # 3 = 封面(Front Cover)
        pic.mime = mime
        pic.desc = ''
        pic.data = data
        audio.add_picture(pic)
        return True
    elif fmt == 'm4a':
        if mime not in ('image/png', 'image/jpeg'):
            return False
        audio['covr'] = [MP4Cover(data, imageformat=(
            MP4Cover.FORMAT_PNG if mime == 'image/png' else MP4Cover.FORMAT_JPEG))]
        return True
    elif fmt == 'ogg':
        # 经 metadata_block_picture 注释块内嵌封面（Xiph 推荐方式）
        pic = Picture()
        pic.type = 3
        pic.mime = mime
        pic.desc = ''
        pic.data = data
        blob = pic.write()
        audio['metadata_block_picture'] = [base64.b64encode(blob).decode()]
        return True
    return False


# ---------------------------------------------------------------------------
# 删除（物理删除）
# ---------------------------------------------------------------------------

def delete_track(path: str):
    """删除单首曲目（物理删除，不进回收站）。

    返回 ``(action, error)``，action ∈ deleted / failed / missing。
    """
    if not os.path.isfile(path):
        return 'missing', '文件不存在'
    try:
        os.remove(path)
        return 'deleted', ''
    except OSError as exc:
        return 'failed', str(exc)
