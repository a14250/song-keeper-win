"""用手机端离线 ASR（Vosk 小模型）出「词级时间戳」，再把歌词文字贴上去。

起音流相关在真实编曲上没有区分度（分不清人声与伴奏），所以真正可靠的依据只有
「这段音频第几秒唱了哪些字」。这里把识别出的字序列和歌词字序列做序列比对，
按匹配上的字的时间给每句定起点，未匹配的句子用相邻句插值。
"""
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile

import lrc_time

RATE = 16000
MIN_RATIO = 0.42          # 匹配上的字数占比低于此值就认为不是同一首歌
_KEEP = re.compile(r'[0-9a-z\u3400-\u9fff]')


def _cache_dir():
    env = os.environ.get('SK_CACHE_DIR')
    if env:
        try:
            os.makedirs(env, exist_ok=True)
            return env
        except OSError:
            pass
    d = os.path.join(tempfile.gettempdir(), 'sk_asr')
    os.makedirs(d, exist_ok=True)
    return d


def _digest(text):
    return hashlib.sha1(text.encode('utf-8', 'replace')).hexdigest()[:16]


def _wav_path(src):
    st = os.stat(src)
    key = '%s|%d|%d' % (src, st.st_size, int(st.st_mtime))
    return os.path.join(_cache_dir(), 'v_%s.wav' % _digest(key))


def _decode_android(src, dst):
    try:
        from java import jclass  # type: ignore
    except Exception:
        return False
    try:
        helper = jclass('com.soundtrack.player.AudioDecode')
        out = helper.decode(src, dst, RATE)
        return bool(out) and os.path.isfile(dst) and os.path.getsize(dst) > 4096
    except Exception:
        return False


def _decode_miniaudio(src, dst):
    try:
        import audio_sync
        return audio_sync._decode_miniaudio(src, dst, RATE)
    except Exception:
        return False


def _decode_ffmpeg(src, dst):
    exe = shutil.which('ffmpeg')
    if not exe:
        return False
    cmd = [exe, '-v', 'error', '-y', '-i', src, '-ac', '1', '-ar', str(RATE), '-f', 'wav', dst]
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
        return p.returncode == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 4096
    except (OSError, subprocess.SubprocessError):
        return False


def decode16(src):
    dst = _wav_path(src)
    if os.path.isfile(dst) and os.path.getsize(dst) > 4096:
        return dst
    tmp = dst + '.part'
    for fn in (_decode_android, _decode_miniaudio, _decode_ffmpeg):
        try:
            if fn(src, tmp):
                os.replace(tmp, dst)
                return dst
        except OSError:
            continue
    return ''


def available():
    """手机端 ASR 是否可用（桌面/云主机没有 Vosk 桥接）。"""
    try:
        from java import jclass  # type: ignore
        jclass('com.soundtrack.player.Asr')
        return True
    except Exception:
        return False


def _clean(text):
    return ''.join(_KEEP.findall((text or '').lower()))


def asr_chars(src):
    """识别整首，返回 (逐字时间列表, 错误信息)。逐字：[(char, start_ms, end_ms)]

    识别一首要跑近实时，结果按音频缓存，重复体检不再重算。
    """
    wav = decode16(src)
    if not wav:
        return None, '音频解码失败'
    cache = wav + '.chars.json'
    try:
        with open(cache, 'r', encoding='utf-8') as fh:
            rows = json.load(fh)
        if rows:
            return [(r[0], int(r[1]), int(r[2])) for r in rows], ''
    except (OSError, ValueError):
        pass
    try:
        from java import jclass  # type: ignore
        bridge = jclass('com.soundtrack.player.Asr')
        raw = str(bridge.transcribe(wav))
    except Exception:
        return None, '手机端 ASR 不可用'
    try:
        data = json.loads(raw)
    except ValueError:
        return None, 'ASR 返回格式错误'
    if not data.get('ok'):
        return None, data.get('error') or '识别失败'
    out = []
    for w in data.get('words') or []:
        txt = _clean(w.get('w') or '')
        if not txt:
            continue
        s = int(w.get('s') or 0)
        e = int(w.get('e') or 0)
        if e <= s:
            e = s + 120
        n = len(txt)
        for i, ch in enumerate(txt):
            out.append((ch, s + int((e - s) * i / n), s + int((e - s) * (i + 1) / n)))
    if not out:
        return None, '没有识别到唱词（可能是纯音乐或人声太轻）'
    try:
        with open(cache, 'w', encoding='utf-8') as fh:
            json.dump([[c, s, e] for c, s, e in out], fh, ensure_ascii=False)
    except OSError:
        pass
    return out, ''


def align(lyric, src, min_ratio=MIN_RATIO):
    """按 ASR 真值重排整首词轴。返回 (新词, 信息)。失败时原样返回。"""
    info = {'verdict': 'asr_failed', 'ratio': 0.0, 'lines': 0, 'words': 0, 'error': '', 'notes': []}
    parsed = lrc_time.parse(lyric)
    entries = [e for e in parsed['entries'] if (e.get('text') or '').strip()]
    if len(entries) < 4:
        info['error'] = '有效歌词行太少'
        return lyric, info
    chars, err = asr_chars(src)
    if not chars:
        info['error'] = err or '识别失败'
        return lyric, info

    lyric_seq = []
    owner = []
    for idx, e in enumerate(entries):
        for ch in _clean(e.get('text')):
            lyric_seq.append(ch)
            owner.append(idx)
    if len(lyric_seq) < 8:
        info['error'] = '歌词没有可比对的文字'
        return lyric, info

    asr_seq = [c for c, _, _ in chars]
    sm = difflib.SequenceMatcher(None, lyric_seq, asr_seq, autojunk=False)
    starts = {}
    matched = 0
    for a, b, size in sm.get_matching_blocks():
        for k in range(size):
            li = owner[a + k]
            if li not in starts:
                starts[li] = chars[b + k][1]
        matched += size
    ratio = matched / float(len(lyric_seq))
    info['ratio'] = round(ratio, 3)
    info['lines'] = len(entries)
    info['words'] = len(asr_seq)
    if ratio < min_ratio:
        info['error'] = '识别出的字与歌词只对上一半不到（%d%%），不像同一首歌' % int(ratio * 100)
        return lyric, info

    # 未匹配到的行用邻居插值，保证单调
    idxs = sorted(starts)
    for i in range(len(entries)):
        if i in starts:
            continue
        before = [j for j in idxs if j < i]
        after = [j for j in idxs if j > i]
        if before and after:
            lo, hi = starts[before[-1]], starts[after[0]]
            span = max(1, after[0] - before[-1])
            starts[i] = int(lo + (hi - lo) * (i - before[-1]) / span)
        elif before:
            starts[i] = starts[before[-1]] + 2000
        elif after:
            starts[i] = max(0, starts[after[0]] - 2000)
        else:
            starts[i] = i * 2000
    last = 0
    for i in range(len(entries)):
        t = max(0, int(starts[i]))
        if t <= last:
            t = last + 120
        starts[i] = t
        last = t

    out = []
    for i, e in enumerate(entries):
        out.append({'times': [starts[i]], 'text': e.get('text', '')})
    new_lyric = lrc_time.render(out)
    info['verdict'] = 'asr_aligned'
    info['notes'].append('按语音识别重排：对上的字 %d%%，共 %d 句 / %d 字' % (
        int(ratio * 100), len(entries), len(asr_seq)))
    return new_lyric, info
