# -*- coding: utf-8 -*-
"""LRC 时间轴解析、归一与自动对齐。

针对「歌词时间轴和音频对不上」，逐类成因处理：

1. **小数位含义误读**。``[mm:ss.x]`` 为 1 位＝百毫秒、``[mm:ss.xx]`` 2 位＝十毫秒、
   ``[mm:ss.xxx]`` 3 位＝毫秒；部分源用冒号写法 ``[mm:ss:xx]`` 含义相同。统一换算为
   毫秒后再按 2 位规范输出，否则 ``[01:23.45]`` 被当成 23.045s，每行稳定偏早 400ms 左右。
2. **[offset:N] 头被丢弃**。按 LRC 规范内联进每行时间戳；各播放器/源对正负号实现
   不一致，因此用音频时长反向验证，取对齐更优的一侧。
3. **一句多时间戳**（``[00:10.00][01:20.00]词``）。逐标签重算并原样保留。
4. **歌词版本与音频不同**（前奏/尾奏/加长/剪辑）。越界行裁剪；超出音频的部分若在
   容差内做线性压缩对齐；差距过大判定 ``mismatch``，交由上层换源重取。

对外主入口 :func:`autofit`，输入原始 LRC 与音频时长，返回 ``(新 LRC, 诊断信息)``。
"""

import re

# 时间标签：[mm:ss] / [mm:ss.x] / [mm:ss.xx] / [mm:ss.xxx]，冒号与点号等价
_TAG = re.compile(r'\[\s*(\d{1,3})\s*:\s*(\d{1,2})(?:\s*[.:]\s*(\d{1,3}))?\s*\]')
# 偏移头：[offset:+300] / [offset:-300]
_OFFSET = re.compile(r'\[\s*offset\s*:\s*([+-]?\d+)\s*\]', re.I)
# 元信息头：非时间轴的源标签，写回前剔除
_META = re.compile(
    r'^\s*\[\s*(ti|ar|al|by|offset|re|ve|length|total|tool|version|'
    r'kuwo|ml|hash|id|qmusic|qqmusic)\s*:', re.I)

# 同一录音的时长容差（毫秒）：末行与音频时长之差在此范围内视为对齐
TOLERANCE_MS = 3000
# 越界裁剪余量：超过音频 +3s 的行视为脏数据
OVERFLOW_MS = 3000


def _frac_ms(frac) -> int:
    """小数部分换算为毫秒：1 位＝百毫秒，2 位＝十毫秒，3 位＝毫秒。"""
    if not frac:
        return 0
    n = len(frac)
    if n == 1:
        return int(frac) * 100
    if n == 2:
        return int(frac) * 10
    return int(frac[:3])


def tag_ms(match) -> int:
    """单个别名匹配对象换算为毫秒。"""
    mm = int(match.group(1))
    ss = int(match.group(2))
    return mm * 60000 + ss * 1000 + _frac_ms(match.group(3))


def format_tag(ms) -> str:
    """毫秒 → ``[mm:ss.xx]`` 规范标签（百分秒四舍五入，负值截到 0）。"""
    ms = max(0, int(round(float(ms))))
    total_cs = int((ms + 5) // 10)
    mm, rem = divmod(total_cs, 6000)
    ss, cs = divmod(rem, 100)
    return '[%02d:%02d.%02d]' % (mm, ss, cs)


def parse(lyric) -> dict:
    """拆出条目、offset 与丢弃的元信息行数。

    返回 ``{'offset': int, 'entries': [{'times': [ms], 'text': str}], 'dropped': int}``；
    无时间标签的行以 ``times=[]`` 保留，便于原样回写纯文本行。
    """
    text = '' if lyric is None else str(lyric)
    offset = 0
    m = _OFFSET.search(text)
    if m:
        try:
            offset = int(m.group(1))
        except (TypeError, ValueError):
            offset = 0
    entries = []
    dropped = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        tags = list(_TAG.finditer(line))
        if not tags:
            if _META.match(line):
                dropped += 1
                continue
            entries.append({'times': [], 'text': line})
            continue
        # 时间标签须连续占据行首，中间只允许空白
        times = []
        pos = 0
        for t in tags:
            if t.start() != pos and line[pos:t.start()].strip():
                break
            times.append(tag_ms(t))
            pos = t.end()
        if not times:
            entries.append({'times': [], 'text': line})
            continue
        body = line[pos:].strip()
        entries.append({'times': times, 'text': body})
    return {'offset': offset, 'entries': entries, 'dropped': dropped}


def render(entries) -> str:
    """条目 → LRC 文本；无时间标签的纯文本行原样输出。"""
    out = []
    for e in entries:
        body = e.get('text', '')
        times = e.get('times') or []
        if times:
            prefix = ''.join(format_tag(t) for t in times)
            out.append(prefix + body if body else prefix)
        elif body:
            out.append(body)
    return '\n'.join(out)


def timed(entries) -> list:
    """只保留带时间标签的条目。"""
    return [e for e in entries if e.get('times')]


def all_times(entries) -> list:
    return [t for e in entries for t in (e.get('times') or [])]


def first_ms(entries) -> int:
    ts = all_times(entries)
    return min(ts) if ts else 0


def last_ms(entries) -> int:
    ts = all_times(entries)
    return max(ts) if ts else 0


def shift(entries, delta: int) -> list:
    """整体平移，负值截到 0。"""
    out = []
    for e in entries:
        out.append({'times': [max(0, t + delta) for t in (e.get('times') or [])],
                    'text': e.get('text', '')})
    return out


def _map(entries, func) -> list:
    out = []
    for e in entries:
        out.append({'times': [max(0, func(t)) for t in (e.get('times') or [])],
                    'text': e.get('text', '')})
    return out


def scale(entries, src_first: int, src_last: int, dst_last: int) -> list:
    """把 [src_first, src_last] 线性映射到 [src_first, dst_last]。"""
    span = src_last - src_first
    if span <= 0:
        return entries
    ratio = (dst_last - src_first) / float(span)

    def f(t):
        return src_first + (t - src_first) * ratio

    return _map(entries, f)


def _assemble(original_entries, timed_entries) -> str:
    """把无时间轴的正文行（作词/作曲等）保留在开头，再接时间轴行。"""
    plain = [e for e in original_entries if not e.get('times') and e.get('text')]
    return render(plain + list(timed_entries))


def autofit(lyric, duration_s, allow_scale=True) -> tuple:
    """按音频时长自动校准时间轴。

    返回 ``(新 LRC, info)``，info 关键字段：
    - ``verdict``：ok / retimed / mismatch / no_timestamp / no_duration
    - ``offset``：实际内联的偏移（毫秒，正＝整首后移）
    - ``gap``：末行时间与音频时长的差（毫秒，正＝歌词超出音频）
    - ``notes``：可读的处理说明
    """
    info = {'verdict': 'ok', 'offset': 0, 'gap': 0, 'first': 0, 'last': 0,
            'duration': float(duration_s or 0), 'notes': []}
    parsed = parse(lyric)
    entries = timed(parsed['entries'])
    if not entries:
        info['verdict'] = 'no_timestamp'
        return render(parsed['entries']), info

    dur = int(round(float(duration_s or 0) * 1000))
    off = parsed['offset']
    if off:
        # 正负号各源不一：仅当原末行已贴近音频结尾（说明尾奏很短）才用时刻反推，
        # 长尾奏歌曲无法靠时长判断方向，此时按 LRC 规范取「正值提前」。
        sign = -1
        raw_last = last_ms(entries)
        if dur > 0 and abs(raw_last - dur) <= 15000:
            cand = []
            for s in (-1, 1):
                trial = shift(entries, s * off)
                cand.append((abs(last_ms(trial) - dur), s))
            sign = min(cand)[1]
        entries = shift(entries, sign * off)
        info['offset'] = sign * off
        info['notes'].append('内联 offset %+dms' % (sign * off))

    if dur <= 0:
        info.update(first=first_ms(entries), last=last_ms(entries))
        info['verdict'] = 'no_duration'
        return _assemble(parsed['entries'], entries), info

    # 时间轴按时间排序（源里偶见乱序），多标签行按首个时间戳定位
    entries.sort(key=lambda e: min(e['times']))

    first, last = first_ms(entries), last_ms(entries)
    gap = last - dur
    info.update(first=first, last=last, gap=gap)

    if -TOLERANCE_MS <= gap <= TOLERANCE_MS:
        return _assemble(parsed['entries'], entries), info

    if gap > TOLERANCE_MS:
        # 歌词比音频长：先判是不是同一录音的版本差异
        span = last - first
        tolerable = max(12000, int(span * 0.15))
        if allow_scale and span > 0 and gap <= tolerable:
            # 超出量在容差内：线性压缩尾段铺回音频可唱区间
            target = max(first + 1000, dur - 1500)
            entries = scale(entries, first, last, target)
            info['verdict'] = 'retimed'
            info['notes'].append('线性压缩尾段 %.0fs' % ((target - last) / 1000.0))
            info.update(last=last_ms(entries), gap=last_ms(entries) - dur)
            return _assemble(parsed['entries'], entries), info
        # 超出太多：裁掉唱不出来的越界行，仍标记 mismatch 供上层换源
        kept = [e for e in entries if min(e['times']) <= dur + OVERFLOW_MS]
        dropped = len(entries) - len(kept)
        if kept:
            entries = kept
            info['notes'].append('裁剪 %d 行越界时间轴' % dropped)
        info['verdict'] = 'mismatch'
        info['notes'].append('歌词超出音频 %.0fs，疑为不同版本' % (gap / 1000.0))
        info.update(last=last_ms(entries))
        return _assemble(parsed['entries'], entries), info

    # 歌词结束明显早于音频：多为长尾奏，属正常，不动时间轴
    info['notes'].append('尾奏 %.0fs' % (-gap / 1000.0))
    return _assemble(parsed['entries'], entries), info


def normalize(lyric) -> str:
    """只做格式归一（小数位、多标签、剔除元信息），保留 offset 头。"""
    parsed = parse(lyric)
    body = render(parsed['entries'])
    if parsed['offset']:
        return '[offset:%+d]\n%s' % (parsed['offset'], body)
    return body


def normalize_tags_only(lyric) -> str:
    """归一后仅保留带时间轴的行（时间轴专项用）。"""
    parsed = parse(lyric)
    return render(timed(parsed['entries']))


def first_seconds(lyric) -> float:
    """取首行时间轴时间（秒），无则 0；用于判断整首平移。"""
    entries = timed(parse(lyric)['entries'])
    return first_ms(entries) / 1000.0


def last_seconds(lyric) -> float:
    """取一行时间轴的最后时间（秒），无则 0；供候选时长比对。"""
    entries = timed(parse(lyric)['entries'])
    return last_ms(entries) / 1000.0
