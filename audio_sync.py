"""按音频采样校准歌词时间轴（v3：人声频带通 + 起音流 + 余弦贴合度）。

判定不再看时长、也不看「能量命中率」，而是把歌词行首做成一条脉冲串，
和音频的人声起音流做余弦相似度：位置对得上时相似度高，整体平移后立刻塌下去。
同一个相似度在 ±12s 内扫一遍就能估出平移量，随机时间点则怎么挪都低，
于是「对不上」和「只是平移」可以被区分开。
"""
import array, hashlib, math, os, random, re, shutil, subprocess, sys, tempfile, pickle
import lrc_time

SAMPLE_RATE = 8000
HOP_MS = 20
MAX_SHIFT_MS = 12000     # 兼容旧接口（子集一致性用的窄窗）
SCAN_MS = 60000          # 主扫描范围 ±60s：长前奏、LRC 全局偏移常见到 30s
COARSE_STEP_MS = 120     # 粗扫步长（再用 20ms 在峰顶精修）
SHIFT_STEP_MS = 20
MIN_SHIFT_MS = 200
HIT_BACK_MS = 120
HIT_FWD_MS = 400
SNAP_RADIUS_MS = 320
SNAP_MIN_GAP_MS = 240
TAPS = ((-2, 0.35), (-1, 0.70), (0, 1.00), (1, 0.85), (2, 0.60), (3, 0.35), (4, 0.18))
CENTER_TAPS = ((-1, 0.45), (0, 1.00), (1, 0.80), (2, 0.45))
MIN_BEST = 0.20          # 绝对贴合度的兜底下限
MISMATCH_BEST = 0.10     # 低于此值且不显著：歌词与这段音频不是一回事
MIN_GAIN = 0.06          # 平移至少要把贴合度提升这么多
ALIGNED_REL = 0.88       # 当前已是「最佳位置」的 88% 以上，就算对齐
MAX_SPREAD = 400
# 显著性：拿「错位位置」的得分当零假设分布，z 就是这座峰比随机位置高多少个 σ。
# 绝对贴合度会随曲风、混音、人声音量漂移，z 不会，所以判定主要看 z。
Z_STRONG = 6.0
Z_WEAK = 3.0
MISMATCH_Z = 1.5         # 峰低于此显著性：词和音频没有对应关系
TEMPO_MIN_SCORE = 0.32   # 变速解要硬到这个贴合度才敢自动改写
SIG_MIN = 1.45           # 连同密度随机词的巧合水位都不到 → 词与音频无对应
SIG_WEAK = 2.10          # 高于水位但不够硬 → 存疑，不动文件
AMBIG_GAP_MS = 1500
AMBIG_EPS = 0.02
TEMPO_MIN_LINES = 24     # 少于这么多行不做「速度差」拟合


def _cache_dir():
    base = os.environ.get('SK_CACHE_DIR') or tempfile.gettempdir()
    path = os.path.join(base, 'audio_sync')
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return base
    return path


def _digest(text):
    return hashlib.md5(text.encode('utf-8', 'ignore')).hexdigest()[:16]


def _cache_path(src):
    try:
        st = os.stat(src)
        key = '%s|%d|%d|%d' % (src, st.st_size, int(st.st_mtime), SAMPLE_RATE)
    except OSError:
        key = src
    return os.path.join(_cache_dir(), 'w_%s.wav' % _digest(key))


def _decode_android(src, dst):
    try:
        from java import jclass  # type: ignore
    except Exception:
        return False
    try:
        helper = jclass('com.soundtrack.player.AudioDecode')
        out = helper.decode(src, dst, SAMPLE_RATE)
        return bool(out) and os.path.isfile(dst) and os.path.getsize(dst) > 1024
    except Exception:
        return False


def _decode_ffmpeg(src, dst):
    exe = shutil.which('ffmpeg')
    if not exe:
        return False
    real, _copied = _ascii_copy(src)
    cmd = [exe, '-v', 'error', '-y', '-i', real, '-ac', '1', '-ar', str(SAMPLE_RATE),
           '-f', 'wav', dst]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=150)
        return proc.returncode == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 1024
    except (OSError, subprocess.SubprocessError):
        return False


_LAST_DECODE_ERROR = ''


def last_error():
    return _LAST_DECODE_ERROR


def _ascii_copy(src):
    """把非 ASCII 文件名复制成 ASCII 临时文件：Windows 上 C 库按本地区编码打不开这类路径。"""
    global _LAST_DECODE_ERROR
    try:
        if all(ord(c) < 128 for c in src):
            return src, False
    except TypeError:
        return src, False
    ext = os.path.splitext(src)[1].lower() or '.tmp'
    dst = os.path.join(_cache_dir(), 'src_%s%s' % (_digest(src), ext))
    try:
        if not os.path.isfile(dst) or os.path.getsize(dst) != os.path.getsize(src):
            import shutil as _sh
            _sh.copyfile(src, dst)
        return dst, True
    except OSError as exc:
        _LAST_DECODE_ERROR = '复制临时文件失败：%s' % exc
        return src, False


def _decode_miniaudio(src, dst, rate=None):
    """纯 Python 解码（miniaudio 自带 mp3/flac/ogg/wav 解码器）。

    桌面端没有 MediaCodec，也不该逼用户装 ffmpeg，所以把它当主力解码器。
    """
    try:
        import miniaudio
    except Exception:
        return False
    global _LAST_DECODE_ERROR
    rate = int(rate or SAMPLE_RATE)
    real, copied = _ascii_copy(src)
    try:
        dec = miniaudio.decode_file(real, output_format=miniaudio.SampleFormat.SIGNED16,
                                    nchannels=1, sample_rate=rate)
    except Exception as exc:
        _LAST_DECODE_ERROR = 'miniaudio：%s' % exc
        return False
    try:
        pcm = dec.samples.tobytes()
    except AttributeError:
        pcm = bytes(dec.samples)
    if len(pcm) < 2048:
        return False
    import struct
    header = b'RIFF' + struct.pack('<I', 36 + len(pcm)) + b'WAVE'
    header += b'fmt ' + struct.pack('<IHHIIHH', 16, 1, 1, rate, rate * 2, 2, 16)
    header += b'data' + struct.pack('<I', len(pcm))
    with open(dst, 'wb') as fh:
        fh.write(header)
        fh.write(pcm)
    return True


def decode_to_wav(src):
    dst = _cache_path(src)
    if os.path.isfile(dst) and os.path.getsize(dst) > 1024:
        return dst
    tmp = dst + '.part'
    for fn in (_decode_android, _decode_miniaudio, _decode_ffmpeg):
        try:
            if fn(src, tmp) and os.path.isfile(tmp):
                os.replace(tmp, dst)
                return dst
        except OSError:
            continue
    if os.path.isfile(tmp):
        try:
            os.remove(tmp)
        except OSError:
            pass
    return ''


def _read_pcm(path):
    import wave
    with wave.open(path, 'rb') as fp:
        channels, width, rate = fp.getnchannels(), fp.getsampwidth(), fp.getframerate()
        raw = fp.readframes(fp.getnframes())
    if width != 2:
        return array.array('h'), rate
    pcm = array.array('h')
    pcm.frombytes(raw)
    if sys.byteorder == 'big':
        pcm.byteswap()
    if channels > 1:
        pcm = array.array('h', pcm[::channels])
    return pcm, rate


def _vocal_band(pcm, rate):
    """一路通到底的「人声频带」滤波：两级一阶高通(≈350Hz) + 一阶低通(≈3400Hz)。

    鼓点、贝斯整块压掉，保留 350~3400Hz 的人声共振峰与齿音区。
    """
    a_hp = min(0.9, 2.0 * math.pi * 350.0 / rate)
    a_lp = (2.0 * math.pi * 3400.0 / rate) / (2.0 * math.pi * 3400.0 / rate + 1.0)
    h1, h2, lp = 0.0, 0.0, 0.0
    out = array.array('h', bytes(2 * len(pcm)))
    i = 0
    for x in pcm:
        h1 += a_hp * (x - h1)
        y = x - h1
        h2 += a_hp * (y - h2)
        y2 = y - h2
        lp += a_lp * (y2 - lp)
        v = int(lp)
        if v > 32767:
            v = 32767
        elif v < -32768:
            v = -32768
        out[i] = v
        i += 1
    return out


def _flux(sig, rate):
    """人声频带能量包络的正向变化（起音流），50 帧/秒。"""
    hop = max(1, int(rate * HOP_MS / 1000))
    total = len(sig) // hop
    if total < 8:
        return [], 0.0
    rms = []
    for i in range(total):
        chunk = sig[i * hop:(i + 1) * hop]
        acc = 0
        for v in chunk:
            acc += v * v
        rms.append(math.sqrt(acc / len(chunk)))
    # 平滑 3 帧，抹掉单帧毛刺
    env = []
    n = len(rms)
    for i in range(n):
        lo, hi = max(0, i - 1), min(n, i + 2)
        env.append(sum(rms[lo:hi]) / (hi - lo))
    flux = [0.0] * n
    for i in range(2, n):
        d = env[i] - env[i - 2]
        flux[i] = d if d > 0 else 0.0
    vals = sorted(v for v in flux if v > 0)
    if not vals:
        return [], 0.0
    ref = vals[int(len(vals) * 0.95)] or vals[-1]
    flux = [min(2.0, v / ref) for v in flux]
    thr = sorted(flux)[int(len(flux) * 0.62)]
    return flux, max(thr, 0.06)


def analyze(src):
    """解码 → 人声起音流（带磁盘缓存）。返回 {'ok','flux','thr','duration'}。"""
    wav = decode_to_wav(src)
    if not wav:
        return {'ok': False, 'flux': [], 'thr': 0.0, 'duration': 0.0,
                'error': '当前环境无法解码音频' + ('（%s）' % _LAST_DECODE_ERROR if _LAST_DECODE_ERROR else '')}
    cp = os.path.join(_cache_dir(), 'f_%s.pkl' % _digest(wav + '|v4'))
    try:
        if os.path.isfile(cp):
            with open(cp, 'rb') as fp:
                data = pickle.load(fp)
            if data.get('v') == 4 and data.get('flux'):
                return data
    except Exception:
        pass
    try:
        pcm, rate = _read_pcm(wav)
    except Exception as exc:
        return {'ok': False, 'flux': [], 'thr': 0.0, 'duration': 0.0,
                'error': '读取音频失败：%s' % exc}
    if not pcm:
        return {'ok': False, 'flux': [], 'thr': 0.0, 'duration': 0.0, 'error': '音频为空'}
    sig = _vocal_band(pcm, rate)
    flux, thr = _flux(sig, rate)
    if not flux:
        return {'ok': False, 'flux': [], 'thr': 0.0, 'duration': 0.0,
                'error': '音频全静音或过短'}
    peak = 0
    acc = 0
    for v in pcm:
        av = v if v >= 0 else -v
        if av > peak:
            peak = av
        acc += v * v
    rms = math.sqrt(acc / float(len(pcm))) if pcm else 0.0
    data = {'v': 4, 'ok': True, 'flux': flux, 'thr': thr,
            'duration': len(pcm) / float(rate or SAMPLE_RATE), 'error': '',
            'peak_db': round(20 * math.log10(max(peak, 1) / 32768.0), 1),
            'rms_db': round(20 * math.log10(max(rms, 1.0) / 32768.0), 1)}
    try:
        with open(cp, 'wb') as fp:
            pickle.dump(data, fp, 2)
    except Exception:
        pass
    return data


META_RE = re.compile(
    r'^\s*(?:(?:作词|作曲|编曲|制作人|制作|混音|母带|监制|出品|发行|统筹|录音|和声|'
    r'吉他|贝斯|弦乐|鼓|词|曲|op|sp|isrc)\s*[:：])', re.I)
META_ONLY = ('作词', '作曲', '编曲', '制作人', '混音', '母带', '监制', '出品', '发行',
             '统筹', '录音', '和声', '吉他', '贝斯', '弦乐', 'lrc', '歌词贡献者',
             '翻译', '校对', '间奏', '前奏', '尾声', 'music', 'instrumental',
             '纯音乐', '暂无歌词')


def _is_meta(text):
    """只砍真正的制作信息行。

    早先的实现用「行首 12 字里出现某个词就砍」，把 '第0句歌词'、'STOP'（含 OP）
    这类正常歌词行也砍掉了，词轴只剩几行，贴合度自然一路走低。现在改成
    「必须带冒号的署名行」或「整行就是一个固定标记」才算元信息。
    """
    t = (text or '').strip()
    if not t:
        return True
    if META_RE.match(t):
        return True
    core = t.strip('[]【】()（） -—·.。!！?？~～')
    low = core.lower()
    if len(core) <= 8 and (low in META_ONLY or low.startswith('lrc')):
        return True
    if low.startswith('lrc by') or low.startswith('lrc制作'):
        return True
    return False


def _song_times(lyric):
    """只取真正唱的行首（每行第一个时间戳，剔除元信息行与重复行）。"""
    out = []
    for _, line in enumerate(lyric.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        tags = list(lrc_time._TAG.finditer(stripped))
        if not tags:
            continue
        text = lrc_time._TAG.sub('', stripped)
        if _is_meta(text):
            continue
        t = lrc_time.tag_ms(tags[0])
        if not out or t - out[-1] >= 250:
            out.append(t)
    return out


def _line_times(lyric):
    out = []
    for idx, line in enumerate(lyric.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        tags = list(lrc_time._TAG.finditer(stripped))
        if not tags:
            continue
        out.append((idx, [lrc_time.tag_ms(m) for m in tags]))
    return out


def _win(flux, ms):
    i = int(round(ms / float(HOP_MS)))
    lo = max(0, i - int(HIT_BACK_MS / HOP_MS))
    hi = min(len(flux), i + int(HIT_FWD_MS / HOP_MS) + 1)
    if lo >= hi:
        return 0.0
    seg = flux[lo:hi]
    return max(seg)


def _pattern(times, taps=TAPS):
    """把歌词行首做成稀疏脉冲串：{帧号: 权重}，并算出它自己的范数。

    以前用 sqrt(Σw² × 行数) 当分母，那是「各行互不重叠」时的近似；
    一旦某句的行距小于脉冲宽度，权重要叠在同一个帧上，分母就估小了，
    余弦会算到 1.0 以上（随机歌词都能刷出 1.04），判定彻底失真。
    这里按实际叠加后的权重求和，得到真正的 ‖p‖。
    """
    acc = {}
    for ms in times:
        i = int(round(ms / float(HOP_MS)))
        for k, w in taps:
            j = i + k
            acc[j] = acc.get(j, 0.0) + w
    pts = sorted(acc.items())
    norm = math.sqrt(sum(w * w for _, w in pts)) or 1.0
    return pts, norm


def _score(flux_c, fnorm, times, shift, taps=TAPS, pat=None):
    """行首脉冲串与起音流的余弦相似度（稀疏计算，只碰脉冲位置）。"""
    if not flux_c or not times or fnorm <= 1e-9:
        return 0.0
    pts, norm = pat if pat else _pattern(times, taps)
    n = len(flux_c)
    f = int(round(shift / float(HOP_MS)))
    dot = 0.0
    for i, w in pts:
        j = i + f
        if 0 <= j < n:
            dot += w * flux_c[j]
    return max(0.0, dot / (norm * fnorm))


def _corr(flux_c, fnorm, times, shift, taps=TAPS):
    return _score(flux_c, fnorm, times, shift, taps)


def _surrogate_max(flux_c, fnorm, count, span, seed, step=300, draws=3):
    """同密度的随机歌词能刷出来的最高贴合度 —— 这首歌自己的「巧合水位」。

    绝对贴合度、z、多重比较校正都被曲风影响；这个水位不会：
    判定变成「最佳位置比同密度随机词高多少倍」，翻唱、纯人声、重金属都同一把尺。
    """
    n = len(flux_c)
    dur = max(2000, n * HOP_MS - 2000)
    rnd = random.Random(seed)
    best = 0.0
    for _ in range(draws):
        times = sorted(rnd.randrange(0, dur) for _ in range(max(4, count)))
        pts, norm = _pattern(times)
        sh = -span
        while sh <= span:
            v = _score(flux_c, fnorm, times, sh, pat=(pts, norm))
            if v > best:
                best = v
            sh += step
    return best


def _median(vals):
    if not vals:
        return 0.0
    s = sorted(vals)
    n = len(s)
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def _null_stats(vals):
    """错位位置的得分分布 → (中位数, 稳健标准差)。"""
    if len(vals) < 20:
        return 0.0, 0.15
    med = _median(vals)
    mad = _median([abs(v - med) for v in vals])
    return med, max(1.4826 * mad, 0.010)


def estimate_shift(flux_c, fnorm, times, wide=True):
    """宽窗（±60s）粗扫 + 峰顶 20ms 精修 + 显著性 z + 别名检测。

    绝对贴合度会被人声音量、混音、曲风带偏，所以判定不看绝对值：
    把「错位位置」的得分当成零假设分布，用 (峰 - 中位数) / 稳健σ 得到 z。
    真对齐时 z 通常 > 8，随机歌词 z 通常 < 2.5。
    """
    out = {'shift': 0, 'before': 0.0, 'after': 0.0, 'z': 0.0, 'sig': 0.0,
           'null_max': 0.0, 'peaks': 0, 'ambig': False, 'null': 0.0, 'sigma': 0.0}
    if not flux_c or not times:
        return out
    patc = _pattern(times, CENTER_TAPS)
    pat = _pattern(times, TAPS)
    base = _score(flux_c, fnorm, times, 0, pat=pat)
    out['before'] = base
    span = SCAN_MS if wide else MAX_SHIFT_MS
    scores = []
    shift = -span
    while shift <= span:
        scores.append((_score(flux_c, fnorm, times, shift, pat=patc), shift))
        shift += COARSE_STEP_MS
    med, sd = _null_stats([v for v, _ in scores])
    order = sorted(scores, key=lambda x: (-x[0], abs(x[1])))
    if not order:
        return out
    # 取前几个互不相邻的峰，各自在 ±200ms 内按 20ms 精修
    anchors = []
    for v, s in order:
        if all(abs(s - a) > 900 for a in anchors):
            anchors.append(s)
        if len(anchors) >= 3:
            break
    best, best_s = order[0][0], anchors[0]
    for a in anchors:
        k = a - 200
        while k <= a + 200:
            if abs(k) <= span + 200:
                v = _score(flux_c, fnorm, times, k, pat=pat)
                if v > best + 1e-9:
                    best, best_s = v, k
            k += SHIFT_STEP_MS
    # 打平：|shift| 更小的优先（避免「差一个乐句」的别名）
    ties = [(v, s) for v, s in scores if v >= best - 0.015 and abs(s - best_s) <= 1200]
    if ties:
        best_s = min(ties, key=lambda x: (abs(x[1]), -x[0]))[1]
    peak2 = 0.0
    for v, s in order[1:]:
        if abs(s - best_s) > AMBIG_GAP_MS:
            peak2 = v
            break
    # 多重比较校正：扫了 N 个位置，纯噪声里最高的那个本来就有 ~√(2lnN)·σ，
    # 不扣掉这一项，随机歌词也会凭空冒出 z≈5 的假峰。
    trials = max(1, len(scores))
    z = ((best - med) / sd - math.sqrt(2.0 * math.log(trials))) if sd else 0.0
    null_max = _surrogate_max(flux_c, fnorm, len(times), span, int(sum(times)) or 7)
    sig = best / null_max if null_max > 1e-6 else 0.0
    out.update(shift=int(best_s), after=round(best, 4), sig=round(sig, 2),
               null_max=round(null_max, 3),
               z=round(z, 2),
               peaks=len(anchors), ambig=bool(peak2 and peak2 >= best - AMBIG_EPS),
               null=round(med, 4), sigma=round(sd, 4))
    return out


def fit_tempo(fc, fnorm, times):
    """局部偏移随歌词时间线性变化 → 换的是「速度不同」的另一版（翻唱/重制/加速版）。

    拟合 δ(t) = a·t + b：a 就是 (速度比 - 1)。返回 None 表示没有稳定的线性趋势。
    """
    if len(times) < TEMPO_MIN_LINES:
        return None
    win, L, seg = 5, len(times), max(1, len(times) // 5)
    pts = []
    for k in range(win):
        chunk = times[k * seg:(k + 1) * seg] if k < win - 1 else times[k * seg:]
        if len(chunk) < 4:
            continue
        best, best_s = -1.0, 0
        s = -8000
        while s <= 8000:
            v = _score(fc, fnorm, chunk, s, CENTER_TAPS)
            if v > best:
                best, best_s = v, s
            s += 200
        k2 = best_s - 200
        while k2 <= best_s + 200:
            v = _score(fc, fnorm, chunk, k2)
            if v > best:
                best, best_s = v, k2
            k2 += 20
        pts.append((sum(chunk) / float(len(chunk)), float(best_s), best))
    if len(pts) < 4:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx < 1e-6:
        return None
    a = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    b = my - a * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (a * x + b)) ** 2 for x, y in zip(xs, ys))
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-6 else (1.0 if ss_res < 1.0 else 0.0)
    return {'a': a, 'b': b, 'r2': r2, 'n': len(pts), 'pts': pts}


def _cum_quantiles(times, dur_ms, bin_ms=250):
    """把一串时间点变成「累计分布」的分位函数：q -> 时刻(ms)。"""
    if not times or dur_ms <= 0:
        return []
    n = len(times)
    out = []
    for q in (0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90):
        idx = min(n - 1, max(0, int(round(q * n)) - 1))
        out.append((q, float(times[idx])))
    return out


def _act_quantiles(fc, dur_ms, bin_ms=250):
    """音频「人声事件」的累计分布：只数起音次数，不按能量加权。

    词的侧是「句数」，音频侧必须也是「次数」，否则响的段落会压过少的段落，
    分位比就整体偏大。峰点间隔 300ms 起步，避免一个音节被数成几次。
    """
    nb = int(dur_ms / bin_ms)
    if nb < 8 or not fc:
        return []
    step = max(1, int(round(bin_ms / float(HOP_MS))))
    vals = []
    for b in range(nb):
        lo = b * step
        hi = min(len(fc), lo + step)
        if lo >= len(fc):
            break
        v = 0.0
        for k in range(lo, hi):
            if fc[k] > 0:
                v += fc[k]
        vals.append(v / max(1, hi - lo))
    if len(vals) < 8:
        return []
    sm = []
    for b in range(len(vals)):
        lo = max(0, b - 1)
        hi = min(len(vals), b + 2)
        sm.append(sum(vals[lo:hi]) / (hi - lo))
    mean = sum(sm) / len(sm)
    var = sum((v - mean) ** 2 for v in sm) / len(sm)
    thr = mean + 0.35 * (var ** 0.5)
    peaks = []
    last = -99
    for b in range(1, len(sm) - 1):
        if sm[b] >= sm[b - 1] and sm[b] > sm[b + 1] and sm[b] > thr:
            if b - last >= max(1, int(300 / bin_ms)):
                peaks.append(b * bin_ms)
                last = b
    if len(peaks) < 8:
        return []
    out = []
    n = len(peaks)
    for q in (0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90):
        idx = min(n - 1, max(0, int(round(q * n)) - 1))
        out.append((q, float(peaks[idx])))
    return out


def voiced_stats(fc, times, dur_ms, bin_ms=400):
    """句首落点统计：多少比例的歌词句首落在「有声段」里，以及随机基线的比例。

    句首必然落在人声刚起来的瞬间，这是个几百毫秒容忍度的二值事件，
    比 80ms 精度的起音相关稳得多；随机词轴落进有声段的比例就是回归基线。
    """
    if not times or dur_ms < 20000 or not fc:
        return None
    step = max(1, int(round(bin_ms / float(HOP_MS))))
    nb = int(dur_ms / bin_ms)
    vals = []
    for b in range(nb):
        lo = b * step
        hi = min(len(fc), lo + step)
        if lo >= len(fc):
            break
        v = 0.0
        for k in range(lo, hi):
            if fc[k] > 0:
                v += fc[k]
        vals.append(v / max(1, hi - lo))
    if len(vals) < 40:
        return None
    pos = sorted(v for v in vals if v > 0)
    thr = pos[int(len(pos) * 0.35)] if pos else 0.0
    voiced = [1 if v > thr else 0 for v in vals]
    # 闭合 1 格以内的洞，避免把一个字的气口当成「静音」
    for b in range(1, len(voiced) - 1):
        if not voiced[b] and voiced[b - 1] and voiced[b + 1]:
            voiced[b] = 1
    # 段长与段内偏移
    seg_start = [0] * len(voiced)
    seg_len = [0] * len(voiced)
    b = 0
    segs = []
    while b < len(voiced):
        if voiced[b]:
            e = b
            while e < len(voiced) and voiced[e]:
                e += 1
            segs.append((b * bin_ms, (e - b) * bin_ms))
            b = e
        else:
            b += 1
    if len(segs) < 6:
        return None

    def hit(t):
        for st, ln in segs:
            if st - 150 <= t <= st + ln:
                if ln < 350:
                    continue
                return 1 if (t - st) <= ln * 0.75 else 0
            if st > t:
                break
        return 0

    def frac(seq):
        if not seq:
            return 0.0
        return sum(hit(t) for t in seq) / float(len(seq))

    real = frac(times)
    rnd = random.Random(len(times) * 7 + int(dur_ms))
    draws = []
    n = len(times)
    for _ in range(3):
        draws.append(frac(sorted(rnd.randrange(0, dur_ms) for _ in range(n))))
    base = sum(draws) / len(draws)
    return {'hit': round(real, 3), 'null': round(base, 3),
            'ratio': round(real / base, 2) if base > 0.01 else 0.0,
            'segs': len(segs)}


def estimate_scale(fc, times, dur_ms):
    """用「词的累计分布」套「人声活动度累计分布」估整首速度比与平移。

    词轴错版最常见的情况不是统一平移，而是整首被按另一版录音的时间重排
    （引入/间奏长度不同、段落时长不同）。分位对齐对这种形变是稳的：
    词的第 50% 句落在音频人声的第 50% 处，两个分布就能配准。
    """
    lq = _cum_quantiles(times, dur_ms)
    aq = _act_quantiles(fc, dur_ms)
    if len(lq) < 5 or len(aq) < 5:
        return None
    xs = [p[1] for p in lq]
    ys = [p[1] for p in aq]
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx < 1e-6:
        return None
    sxy = sum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    a = sxy / sxx
    b = my - a * mx
    return {'rate': a, 'shift': b}


def scale_sweep(fc, fnorm, times, span=60000, coarse=250, dur_ms=0):
    """扫「整首时间轴被拉伸/压缩」：上传版、重制版、加速版常常只差 1%~4% 速度。

    先按 1% 网格粗扫，再在最优点附近细化到 0.1%，否则 0.5% 的残差在
    90 秒处就是 450ms，逐行照样错位。返回 {rate, shift, score, sig} 或 None。
    """
    if len(times) < 12:
        return None

    def probe(rate, span_, step, shift0=None):
        ts = [int(t * rate) for t in times]
        patc = _pattern(ts, CENTER_TAPS)
        best, bs = -1.0, 0
        lo = shift0 - span_ if shift0 is not None else -span_
        hi = shift0 + span_ if shift0 is not None else span_
        sh = lo
        while sh <= hi:
            v = _score(fc, fnorm, ts, sh, pat=patc)
            if v > best:
                best, bs = v, sh
            sh += step
        pat = _pattern(ts)
        k = bs - step
        while k <= bs + step:
            v = _score(fc, fnorm, ts, k, pat=pat)
            if v > best:
                best, bs = v, k
            k += 20
        return {'rate': rate, 'shift': bs, 'score': best}

    rates = [r / 100.0 for r in range(94, 107)]
    if not dur_ms:
        dur_ms = max(times[-1], 1)
    first, last = times[0], times[-1]
    if last - first > 30000 and dur_ms > 30000:
        ratio = max(0.5, min(2.0, float(dur_ms - first) / float(last - first)))
        if ratio < 0.93 or ratio > 1.07:
            for k in (0.97, 0.99, 1.0, 1.01, 1.03):
                v = round(ratio * k, 4)
                if 0.5 <= v <= 2.0 and v not in rates:
                    rates.append(v)
    est = estimate_scale(fc, times, dur_ms)
    if est and 0.5 <= est['rate'] <= 2.0 and abs(est['rate'] - 1.0) > 0.02:
        for k in (0.97, 0.98, 0.99, 1.0, 1.01, 1.02, 1.03):
            v = round(est['rate'] * k, 4)
            if v not in rates:
                rates.append(v)
    cands = [probe(r, span, coarse) for r in rates]
    best = max(cands, key=lambda c: c['score'])
    for delta in (-0.004, -0.003, -0.002, -0.001, 0.001, 0.002, 0.003, 0.004):
        cands.append(probe(best['rate'] + delta, 1200, 40, best['shift']))
    best = max(cands, key=lambda c: c['score'])
    if abs(best['rate'] - 1.0) < 0.0015:
        return None
    ts = [int(t * best['rate']) for t in times]
    nm = _surrogate_max(fc, fnorm, len(ts), span, 11, step=600, draws=1)
    sig = best['score'] / nm if nm > 1e-6 else 0.0
    if sig < SIG_WEAK:
        return None
    return {'rate': best['rate'], 'shift': best['shift'], 'score': best['score'], 'sig': sig}


def _apply_tempo(lyric, fit):
    info = lrc_time.parse(lyric)
    entries = []
    k = 1.0 + fit['a']
    for e in info['entries']:
        times = e['times']
        entries.append({'times': [max(0, int(round(t * k + fit['b'])))
                                  for t in times] if times else [],
                        'text': e['text']})
    return lrc_time.render(entries)


def _centered(flux):
    n = len(flux)
    mean = sum(flux) / n if n else 0.0
    fc = [v - mean if v > mean else 0.0 for v in flux]
    fnorm = math.sqrt(sum(v * v for v in fc)) or 1.0
    return fc, fnorm


def consistency(flux, times):
    fc, fnorm = _centered(flux)
    main = estimate_shift(fc, fnorm, times)
    if len(times) < 8:
        return {'ok': False, 'spread': 0, 'cands': [], 'main': main}
    half = len(times) // 2
    # 主扫描已经落在大偏移上时，子集也用宽窗，否则子集会在错的地方找峰
    wide = abs(main['shift']) > MAX_SHIFT_MS * 0.6
    subsets = [times[0::2], times[1::2], times[:half], times[half:]]
    cands = [estimate_shift(fc, fnorm, s, wide) for s in subsets if len(s) >= 3]
    if len(cands) < 2:
        return {'ok': False, 'spread': 0, 'cands': cands, 'main': main}
    shifts = sorted(c['shift'] for c in cands)
    return {'ok': shifts[-1] - shifts[0] <= MAX_SPREAD,
            'spread': shifts[-1] - shifts[0], 'cands': cands, 'main': main}


def judge(lyric, src, expected_duration=0):
    """只判定不修改：返回贴合度、最佳平移量与结论（aligned/drift/mismatch/uncertain）。"""
    out = {'verdict': 'uncertain', 'hit_before': 0.0, 'hit_best': 0.0, 'shift': 0,
           'spread': 0, 'consistent': False, 'notes': [], 'error': '', 'duration': 0,
           'z': 0.0, 'sig': 0.0, 'null_max': 0.0, 'ambig': False,
           'rms_db': 0.0, 'peak_db': 0.0, 'tempo': None}
    if not lyric or not lrc_time.timed(lrc_time.parse(lyric)['entries']):
        out['verdict'] = 'no_timestamp'
        return out
    probe = analyze(src)
    if not probe.get('ok'):
        out['verdict'] = 'no_audio'
        out['error'] = probe.get('error', '')
        return out
    flux = probe['flux']
    out['duration'] = probe['duration']
    out['rms_db'] = probe.get('rms_db', 0.0)
    out['peak_db'] = probe.get('peak_db', 0.0)
    if expected_duration and probe['duration'] < expected_duration * 0.6:
        # 解码只出来半首歌：这时候任何贴合度都没有意义
        out['verdict'] = 'no_audio'
        out['error'] = '音频解码不完整（%.0fs/%.0fs）' % (probe['duration'], expected_duration)
        return out
    rms_db, peak_db = out['rms_db'], out['peak_db']
    if rms_db < -45 or peak_db < -30:
        out['verdict'] = 'no_audio'
        out['error'] = '解码后几乎无声（RMS %.0fdB / 峰值 %.0fdB），这台机器没解出声' % (rms_db, peak_db)
        return out
    if rms_db > -4 and peak_db > -0.3:
        out['verdict'] = 'no_audio'
        out['error'] = '解码结果是满幅噪声（RMS %.0fdB），解码链路异常' % rms_db
        return out
    times = _song_times(lyric) or [t for _, ts in _line_times(lyric) for t in ts]
    fc, fnorm = _centered(flux)
    cons = consistency(flux, times)
    main = cons['main']
    now, best, shift = main['before'], main['after'], main['shift']
    out.update(hit_before=round(now, 3), hit_best=round(best, 3), shift=shift,
               spread=cons['spread'], consistent=cons['ok'],
               z=main.get('z', 0.0), sig=main.get('sig', 0.0),
               null_max=main.get('null_max', 0.0), ambig=main.get('ambig', False))
    verdict, note = _decide(now, best, shift, cons)
    out['verdict'] = verdict
    out['notes'].append(note)
    if verdict in ('mismatch', 'uncertain'):
        fit = scale_sweep(fc, fnorm, times, dur_ms=int((probe.get('duration') or 0) * 1000))
        if fit:
            out['tempo'] = {'rate': round(fit['rate'], 4), 'shift': fit['shift'],
                            'score': round(fit['score'], 3), 'sig': round(fit['sig'], 2)}
            if fit['score'] >= TEMPO_MIN_SCORE:
                out['verdict'] = 'tempo'
                out['notes'] = ['整体速度差 %+.1f%%（贴合 %.0f%%、%.1f× 水位），按比例重排即对得上' % (
                    (fit['rate'] - 1) * 100, fit['score'] * 100, fit['sig'])]
            else:
                out['notes'].append('疑似变速/重制版本（差 %.1f%%，但只对上 %.0f%%），未改动' % (
                    (fit['rate'] - 1) * 100, fit['score'] * 100))
    return out


def _decide(now, best, shift, cons):
    """判定以显著性 z 为主，绝对贴合度只作兜底。

    z = (最佳位置得分 - 错位位置的得分中位数) / 稳健σ。它衡量的是「这座峰
    比这歌里任意一个错误位置高多少」，所以人声音量、混音、曲风不同的歌之间
    可以横向比较，不像绝对贴合度那样会被带偏。
    """
    main = cons['main']
    z = main.get('z', 0.0)
    sig = main.get('sig', 0.0)
    ambig = main.get('ambig', False)
    rel = (now / best) if best > 1e-6 else 0.0
    if sig < SIG_MIN:
        # 连同密度随机歌词的巧合水位都不到：这段音频里没有这首歌的唱法
        return 'mismatch', '贴合 %.0f%% ≈ 随机水位 %.0f%%（%.1f×倍）：词与这段音频无对应' % (
            best * 100, main.get('null_max', 0.0) * 100, sig)
    if sig < SIG_WEAK:
        return 'uncertain', '贴合 %.0f%%，只有随机水位的 %.1f×（z=%.1f），证据不足未改动' % (
            best * 100, sig, z)
    if best < MIN_BEST:
        return 'uncertain', '贴合 %.0f%% 偏低（%.1f× 随机水位），证据不足未改动' % (best * 100, sig)
    if ambig:
        return 'uncertain', '有多个位置几乎同样吻合（z=%.1f），避免把别句当正解，未改动' % z
    if abs(shift) < 250 or rel >= ALIGNED_REL:
        return 'aligned', '采样贴合度 %.0f%%（%.1f× 随机水位），与音频一致' % (now * 100, sig)
    if best - now >= MIN_GAIN:
        # 大平移必须有两个独立证据之一：子集一致，或提升幅度是当前的两倍以上。
        # 否则 LRC 本身抖动时，远处某个巧合峰就能把整首词拽走 20 多秒。
        if cons['ok'] or best >= now * 2.0 or abs(shift) < 5000:
            return 'drift', '贴合度 %.0f%% → %.0f%%（%.1f× 随机水位），整体 %+.2fs' % (
                now * 100, best * 100, sig, shift / 1000.0)
        return 'uncertain', '最佳位置在 %+.1fs 但缺旁证（%.1f× 水位），不擅自大平移' % (
            shift / 1000.0, sig)
    return 'uncertain', '当前 %.0f%% 与最佳 %.0f%% 差距不够（%.1f× 随机水位），未改动' % (
        now * 100, best * 100, sig)


def _apply_scale(lyric, rate, shift):
    """整首词轴按速度比缩放再平移。"""
    info = lrc_time.parse(lyric)
    entries = []
    for e in info['entries']:
        entries.append({'times': [max(0, int(round(t * rate + shift))) for t in e['times']]
                        if e['times'] else [], 'text': e['text']})
    return lrc_time.render(entries)


def _shift_lyric(lyric, delta_ms):
    info = lrc_time.parse(lyric)
    entries = []
    for e in info['entries']:
        times = e['times']
        new_times = sorted(max(0, t + delta_ms) for t in times) if times else []
        entries.append({'times': new_times, 'text': e['text']})
    return lrc_time.render(entries)


def _snap_lyric(lyric, flux, radius_ms=SNAP_RADIUS_MS):
    """每行吸附到 ±radius 内最强的人声起音，保持单调与最小行距。"""
    info = lrc_time.parse(lyric)
    entries = info['entries']
    timed = [i for i, e in enumerate(entries) if e['times']]
    if not timed:
        return lyric, 0
    flat = []
    for i in timed:
        for t in entries[i]['times']:
            flat.append((i, t))
    flat.sort(key=lambda x: x[1])
    fc, _ = _centered(flux)
    new_map, cursor, moved = {}, -10 ** 9, 0
    for i, t in flat:
        lo = max(0, int((t - radius_ms) / HOP_MS))
        hi = min(len(fc) - 1, int((t + radius_ms) / HOP_MS))
        best_t, best_v = t, 0.0
        if hi > lo:
            j = max(range(lo, hi + 1), key=lambda k: fc[k])
            if fc[j] > 0:
                best_t, best_v = j * HOP_MS, fc[j]
        best_t = max(best_t, cursor + SNAP_MIN_GAP_MS)
        cursor = best_t
        if abs(best_t - t) >= 60:
            moved += 1
        new_map.setdefault(i, []).append(best_t)
    if not moved:
        return lyric, 0
    for i, times in new_map.items():
        entries[i]['times'] = sorted(times)
    return lrc_time.render(entries), moved


def align(lyric, src, snap=True, expected_duration=0):
    """按采样校准歌词。返回 (新歌词, info)；verdict 见 judge。"""
    info = {'verdict': 'ok', 'shift': 0, 'snapped': 0, 'score_before': 0.0,
            'score_after': 0.0, 'hit_before': 0.0, 'hit_after': 0.0,
            'confidence': 0, 'spread': 0, 'notes': [], 'error': ''}
    if not lyric or not lrc_time.timed(lrc_time.parse(lyric)['entries']):
        info['verdict'] = 'no_timestamp'
        return lyric, info
    probe = analyze(src)
    if not probe.get('ok'):
        info['verdict'] = 'no_audio'
        info['error'] = probe.get('error', '')
        return lyric, info
    if expected_duration and probe['duration'] < expected_duration * 0.6:
        info['verdict'] = 'no_audio'
        info['error'] = '音频解码不完整（%.0fs/%.0fs）' % (probe['duration'], expected_duration)
        return lyric, info
    flux = probe['flux']
    fc, fnorm = _centered(flux)
    times = _song_times(lyric) or [t for _, ts in _line_times(lyric) for t in ts]
    cons = consistency(flux, times)
    main = cons['main']
    now, best, shift = main['before'], main['after'], main['shift']
    info['rms_db'] = round(float(probe.get('rms_db') or 0.0), 1)
    info['peak_db'] = round(float(probe.get('peak_db') or 0.0), 1)
    info['lines'] = len(times)
    info['score_before'] = round(now, 3)
    info['hit_before'] = round(now, 3)
    info['spread'] = cons['spread']
    info['sig'] = main.get('sig', 0.0)
    info['null_max'] = main.get('null_max', 0.0)
    info['z'] = main.get('z', 0.0)
    info['confidence'] = 1 if cons['ok'] else 0
    verdict, note = _decide(now, best, shift, cons)
    info['notes'].append(note)

    if verdict == 'drift':
        cand = shift
        if cons['cands']:
            med = sorted(c['shift'] for c in cons['cands'])[len(cons['cands']) // 2]
            if abs(med - shift) <= max(MAX_SPREAD, 0.25 * abs(shift)):
                cand = med
        if abs(cand) > 45000:
            info['verdict'] = 'mismatch'
            info['notes'].append('偏移 %.1fs，超出合理范围，疑似不是同一版本' % (cand / 1000.0))
        elif abs(cand) >= MIN_SHIFT_MS:
            lyric = _shift_lyric(lyric, cand)
            info['shift'] = cand
            info['verdict'] = 'drift'
            info['notes'].append('已按采样整体平移 %+.2fs' % (cand / 1000.0))
    else:
        info['verdict'] = verdict
        # 整段平移解释不了时，先扫一遍「整体速度差」（上传版/重制版/加速版）
        if verdict in ('uncertain', 'mismatch') and len(times) >= TEMPO_MIN_LINES:
            fit = scale_sweep(fc, fnorm, times, dur_ms=int((probe.get('duration') or 0) * 1000))
            if fit and fit['score'] < TEMPO_MIN_SCORE:
                info['notes'].append('疑似变速/重制版本（差 %.1f%%，只对上 %.0f%%），未改动' % (
                    (fit['rate'] - 1) * 100, fit['score'] * 100))
                fit = None
            if fit:
                cand = _apply_scale(lyric, fit['rate'], fit['shift'])
                new_t = [t for _, ts in _line_times(cand) for t in ts]
                sc = _corr(fc, fnorm, new_t, 0)
                if sc >= max(now + 0.06, 0.55 * fit['score']):
                    lyric = cand
                    info['verdict'] = 'tempo'
                    info['shift'] = 0
                    info['notes'].append(
                        '速度差 %+.1f%% + 平移 %+.2fs，已按比例重排整首词轴（贴合 %.0f%%→%.0f%%）' % (
                            (fit['rate'] - 1) * 100, fit['shift'] / 1000.0,
                            now * 100, sc * 100))
                    verdict = 'tempo'
        # 再不行才试「局部偏移随时间线性变化」的拟合：δ(t)=a·t+b，
        # a 就是速度差。翻唱、重制、加速版都会落在这里。
        if verdict in ('uncertain', 'mismatch') and cons['ok'] is not None:
            fit = fit_tempo(fc, fnorm, times)
            if fit and fit['r2'] >= 0.80 and abs(fit['a']) >= 0.004 and abs(fit['a']) <= 0.12:
                cand = _apply_tempo(lyric, fit)
                new_t = [t for _, ts in _line_times(cand) for t in ts]
                sc = _corr(fc, fnorm, new_t, 0)
                if sc >= max(now + 0.06, 0.9 * best):
                    lyric = cand
                    info['verdict'] = 'tempo'
                    info['shift'] = 0
                    info['notes'].append(
                        '速度差 %+.1f%%（拟合 R²=%.2f），已按比例重排整首词轴，贴合度 %.0f%%→%.0f%%' % (
                            fit['a'] * 100, fit['r2'], now * 100, sc * 100))

    if snap and info['verdict'] in ('ok', 'drift', 'aligned'):
        snapped, moved = _snap_lyric(lyric, flux)
        if moved and moved * 3 >= len(times):
            b = _corr(*_centered(flux), [t for _, ts in _line_times(lyric) for t in ts], 0)
            a = _corr(*_centered(flux), [t for _, ts in _line_times(snapped) for t in ts], 0)
            if a >= b + 0.01:
                lyric = snapped
                info['snapped'] = moved
                info['notes'].append('逐行吸附 %d 行（贴合度 %.0f%%→%.0f%%）' % (moved, b * 100, a * 100))
                if info['verdict'] == 'ok':
                    info['verdict'] = 'drift'
    cur = [t for _, ts in _line_times(lyric) for t in ts]
    info['score_after'] = round(_corr(fc, fnorm, cur, 0), 3)
    info['hit_after'] = info['score_after']
    return lyric, info
