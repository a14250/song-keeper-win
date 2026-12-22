"""按音频采样校准歌词时间轴（v2：人声频带通 + 起音流 + 命中率判定）。"""
import array, hashlib, math, os, shutil, subprocess, sys, tempfile, pickle
import lrc_time

SAMPLE_RATE = 8000
HOP_MS = 20
MAX_SHIFT_MS = 12000
SHIFT_STEP_MS = 20
MIN_SHIFT_MS = 200
HIT_BACK_MS = 120
HIT_FWD_MS = 400
SNAP_RADIUS_MS = 320
SNAP_MIN_GAP_MS = 240
ALIGNED_HIT = 0.70
MIN_GAIN = 0.15
MIN_HIT_BEST = 0.58
MISMATCH_HIT = 0.45
MAX_SPREAD = 400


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
    cmd = [exe, '-v', 'error', '-y', '-i', src, '-ac', '1', '-ar', str(SAMPLE_RATE),
           '-f', 'wav', dst]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=150)
        return proc.returncode == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 1024
    except (OSError, subprocess.SubprocessError):
        return False


def decode_to_wav(src):
    dst = _cache_path(src)
    if os.path.isfile(dst) and os.path.getsize(dst) > 1024:
        return dst
    tmp = dst + '.part'
    for fn in (_decode_android, _decode_ffmpeg):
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
                'error': '当前环境无法解码音频'}
    cp = os.path.join(_cache_dir(), 'f_%s.pkl' % _digest(wav + '|v2'))
    try:
        if os.path.isfile(cp):
            with open(cp, 'rb') as fp:
                data = pickle.load(fp)
            if data.get('v') == 2 and data.get('flux'):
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
    data = {'v': 2, 'ok': True, 'flux': flux, 'thr': thr,
            'duration': len(pcm) / float(rate or SAMPLE_RATE), 'error': ''}
    try:
        with open(cp, 'wb') as fp:
            pickle.dump(data, fp, 2)
    except Exception:
        pass
    return data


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


def _hits(flux, thr, times, shift):
    """返回 (命中率, 平均起音强度)。行首落在强起音附近算命中。"""
    if not times:
        return 0.0, 0.0
    hit = 0
    acc = 0.0
    n = 0
    for ms in times:
        t = ms + shift
        if t < 0:
            continue
        n += 1
        v = _win(flux, t)
        acc += v
        if v >= thr:
            hit += 1
    if not n:
        return 0.0, 0.0
    return hit / float(n), acc / n


def estimate_shift(flux, thr, times):
    base, base_act = _hits(flux, thr, times, 0)
    if not flux or not times:
        return {'shift': 0, 'before': 0.0, 'after': 0.0}
    best_shift, best, best_act = 0, base, base_act
    for shift in range(-MAX_SHIFT_MS, MAX_SHIFT_MS + 1, SHIFT_STEP_MS):
        if shift == 0:
            continue
        hr, act = _hits(flux, thr, times, shift)
        if hr > best + 1e-9 or (abs(hr - best) <= 1e-9 and act > best_act + 1e-9):
            best, best_shift, best_act = hr, shift, act
    return {'shift': best_shift, 'before': base, 'after': best}


def _shift_lyric(lyric, delta_ms):
    info = lrc_time.parse(lyric)
    entries = []
    for e in info['entries']:
        times = e['times']
        new_times = sorted(max(0, t + delta_ms) for t in times) if times else []
        entries.append({'times': new_times, 'text': e['text']})
    return lrc_time.render(entries)


def _snap_lyric(lyric, flux, thr, radius_ms=SNAP_RADIUS_MS):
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
    new_map, cursor, moved = {}, -10 ** 9, 0
    for i, t in flat:
        best_t, best_v = t, _win(flux, t)
        for step in range(-radius_ms, radius_ms + 1, HOP_MS):
            cand = t + step
            if cand < 0:
                continue
            v = _win(flux, cand)
            if v > best_v * 1.12 + 0.02:
                best_t, best_v = cand, v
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


def consistency(flux, thr, times):
    if len(times) < 10:
        return {'ok': False, 'spread': 0, 'cands': [], 'main': estimate_shift(flux, thr, times)}
    subsets = [times[0::3], times[1::3], times[2::3]]
    cands = [estimate_shift(flux, thr, s) for s in subsets if len(s) >= 5]
    if len(cands) < 3:
        return {'ok': False, 'spread': 0, 'cands': cands,
                'main': estimate_shift(flux, thr, times)}
    shifts = sorted(c['shift'] for c in cands)
    spread = shifts[-1] - shifts[0]
    return {'ok': spread <= MAX_SPREAD, 'spread': spread, 'cands': cands,
            'main': estimate_shift(flux, thr, times)}


def judge(lyric, src):
    """只判定不修改。返回命中率、最佳平移与结论。"""
    out = {'verdict': 'uncertain', 'hit_before': 0.0, 'hit_best': 0.0, 'shift': 0,
           'spread': 0, 'consistent': False, 'notes': [], 'error': '', 'duration': 0}
    if not lyric or not lrc_time.timed(lrc_time.parse(lyric)['entries']):
        out['verdict'] = 'no_timestamp'
        return out
    probe = analyze(src)
    if not probe.get('ok'):
        out['verdict'] = 'no_audio'
        out['error'] = probe.get('error', '')
        return out
    flux, thr = probe['flux'], probe['thr']
    out['duration'] = probe['duration']
    times = [t for _, ts in _line_times(lyric) for t in ts]
    cons = consistency(flux, thr, times)
    main = cons['main']
    out.update(hit_before=round(main['before'], 3), hit_best=round(main['after'], 3),
               shift=main['shift'], spread=cons['spread'], consistent=cons['ok'])
    gain = main['after'] - main['before']
    if main['before'] >= ALIGNED_HIT and gain < MIN_GAIN:
        out['verdict'] = 'aligned'
    elif cons['ok'] and gain >= MIN_GAIN and main['after'] >= MIN_HIT_BEST:
        out['verdict'] = 'drift'
        out['notes'].append('采样命中率 %.0f%% → %.0f%%，建议整体 %+.2fs'
                            % (main['before'] * 100, main['after'] * 100, main['shift'] / 1000.0))
    elif main['before'] < MISMATCH_HIT and gain < MIN_GAIN:
        out['verdict'] = 'mismatch'
        out['notes'].append('采样命中率仅 %.0f%%，平移也救不回来，疑似不是同一版本'
                            % (main['before'] * 100))
    else:
        out['verdict'] = 'uncertain'
        out['notes'].append('采样命中率 %.0f%%，最佳平移 %+.2fs 不自洽（跨度 %.2fs）'
                            % (main['before'] * 100, main['shift'] / 1000.0,
                               cons['spread'] / 1000.0))
    return out


def align(lyric, src, snap=True):
    """按采样校准歌词。返回 (新歌词, info)；verdict 见 judge。"""
    info = {'verdict': 'ok', 'shift': 0, 'snapped': 0, 'hit_before': 0.0,
            'hit_after': 0.0, 'confidence': 0, 'spread': 0, 'notes': [], 'error': ''}
    if not lyric or not lrc_time.timed(lrc_time.parse(lyric)['entries']):
        info['verdict'] = 'no_timestamp'
        return lyric, info
    probe = analyze(src)
    if not probe.get('ok'):
        info['verdict'] = 'no_audio'
        info['error'] = probe.get('error', '')
        return lyric, info
    flux, thr = probe['flux'], probe['thr']
    times = [t for _, ts in _line_times(lyric) for t in ts]
    cons = consistency(flux, thr, times)
    main = cons['main']
    info['hit_before'] = round(main['before'], 3)
    info['spread'] = cons['spread']
    info['confidence'] = 1 if cons['ok'] else 0
    gain = main['after'] - main['before']

    if main['before'] >= ALIGNED_HIT and gain < MIN_GAIN:
        info['verdict'] = 'ok'
    elif cons['ok'] and gain >= MIN_GAIN and main['after'] >= MIN_HIT_BEST:
        shift = main['shift']
        med = sorted(c['shift'] for c in cons['cands'])[len(cons['cands']) // 2]
        if abs(med - shift) <= MAX_SPREAD:
            shift = med
        if abs(shift) >= 9000:
            info['verdict'] = 'mismatch'
            info['notes'].append('偏移 %.1fs，疑似不是同一版本' % (shift / 1000.0))
        elif abs(shift) >= MIN_SHIFT_MS:
            lyric = _shift_lyric(lyric, shift)
            info['shift'] = shift
            info['verdict'] = 'drift'
            info['notes'].append('采样整体平移 %+.2fs（命中率 %.0f%%→%.0f%%）'
                                 % (shift / 1000.0, main['before'] * 100, main['after'] * 100))
    elif main['before'] < MISMATCH_HIT and gain < MIN_GAIN:
        info['verdict'] = 'mismatch'
        info['notes'].append('采样命中率仅 %.0f%%，疑似版本不符' % (main['before'] * 100))
    else:
        info['verdict'] = 'uncertain'
        info['notes'].append('采样不自洽（跨度 %.2fs），不做修改' % (cons['spread'] / 1000.0))

    if snap and info['verdict'] in ('ok', 'drift'):
        snapped, moved = _snap_lyric(lyric, flux, thr)
        if moved and moved * 3 >= len(times):
            before = _hits(flux, thr, [t for _, ts in _line_times(lyric) for t in ts], 0)[0]
            after = _hits(flux, thr, [t for _, ts in _line_times(snapped) for t in ts], 0)[0]
            if after >= before:
                lyric = snapped
                info['snapped'] = moved
                info['notes'].append('逐行吸附 %d 行' % moved)
                if info['verdict'] == 'ok' and after - before >= 0.05:
                    info['verdict'] = 'drift'
    info['hit_after'] = round(_hits(flux, thr, [t for _, ts in _line_times(lyric) for t in ts], 0)[0], 3)
    if not info['notes']:
        info['notes'].append('采样命中率 %.0f%%' % (main['before'] * 100))
    return lyric, info
