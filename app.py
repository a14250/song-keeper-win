# -*- coding: utf-8 -*-
"""音乐标签优选：去重 + 歌词封面修复 + 在线兜底补全（本地 Web 服务）。"""

import os
import sys
import json
import tempfile
import base64
import subprocess
import threading
import time
import traceback

from flask import Flask, request, jsonify, send_from_directory

import tags
import lyric_norm
import lrc_time
import audio_sync
import asr_sync
import dedup
from backup import PROVIDER, _sniff_image

APP_VERSION = '1.6.0'

# 源码运行时用脚本目录；PyInstaller 冻结后页面资源在 sys._MEIPASS 里
if getattr(sys, 'frozen', False):
    BASE_DIR = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, 'web')
PORT = int(os.environ.get('PORT', '5175'))

app = Flask(__name__, static_url_path='', static_folder=STATIC_DIR)

# 多任务注册表：每个修复 / 删除 / 一键修复任务独立记录，支持并发并行。
# 任务字段：id, name, kind, folder, paths, options, status, stage, done, total, current, results, error
TASKS = {}
TASKS_LOCK = threading.Lock()
_task_seq = 0

# 任务快照落盘目录（优先安卓私有下载目录，兜底临时目录），用于进程重启后回溯、续跑中断任务。
TASK_DIR = os.environ.get('SK_TASK_DIR') or os.path.join(tempfile.gettempdir(), 'song-keeper-tasks')
TASKS_FILE = os.path.join(TASK_DIR, 'tasks.json')

FAIL_ACTS = {'failed', 'backup_failed', 'missing', 'cover_failed', 'cover_unsupported', 'lyric_missing'}
OK_ACTS = {'lyric_fixed', 'lrc', 'cover_from_file', 'lyric_backup', 'cover_backup',
           'deleted', 'cover_merged', 'lyric_merged'}

# 允许落盘 / 恢复的字段（剔除线程、事件等不可序列化对象）
_PERSIST_FIELDS = ('id', 'name', 'kind', 'folder', 'paths', 'options', 'status',
                   'stage', 'done', 'total', 'current', 'results')


def _result_ok(res: dict) -> bool:
    """单条结果是否计为成功：不含失败动作，且至少命中一个成功动作。"""
    acts = res.get('actions') or []
    if any(a in FAIL_ACTS for a in acts):
        return False
    return any(a in OK_ACTS for a in acts)


def _done_paths(tid: str) -> set:
    """该任务已成功处理过的曲目路径集合。"""
    return {r.get('path') for r in TASKS[tid].get('results', []) if _result_ok(r)}


def _persist():
    """把任务快照写入磁盘；目录不可写时静默忽略，不影响后台执行。"""
    try:
        os.makedirs(TASK_DIR, exist_ok=True)
        snapshot = []
        with TASKS_LOCK:
            for t in TASKS.values():
                item = {k: t.get(k) for k in _PERSIST_FIELDS}
                snapshot.append(item)
        tmp = TASKS_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(snapshot, f, ensure_ascii=False)
        os.replace(tmp, TASKS_FILE)
    except OSError:
        pass


def _load_tasks():
    """启动时回溯历史任务：未完成的中断任务标记为 interrupted，等待用户续跑。"""
    global _task_seq
    if not os.path.isfile(TASKS_FILE):
        return
    try:
        with open(TASKS_FILE, 'r', encoding='utf-8') as f:
            snapshot = json.load(f)
    except (OSError, ValueError):
        return
    for item in snapshot:
        tid = item.get('id')
        if not tid:
            continue
        try:
            seq = int(tid.lstrip('t'))
            _task_seq = max(_task_seq, seq)
        except ValueError:
            pass
        done = int(item.get('done') or 0)
        total = int(item.get('total') or 0)
        prev = item.get('status')
        # 进程中断时仍在跑 / 暂停 / 被终止但未做完的任务，恢复为“中断待续”。
        if prev in ('running', 'paused', 'stopped') and total and done < total:
            status = 'interrupted'
        else:
            status = prev if prev in ('done', 'stopped', 'interrupted') else 'done'
        TASKS[tid] = {
            'id': tid, 'name': item.get('name', ''), 'kind': item.get('kind', ''),
            'folder': item.get('folder', ''), 'paths': item.get('paths', []) or [],
            'options': item.get('options', {}) or {},
            'status': status, 'stage': item.get('stage', ''),
            'done': done, 'total': total, 'current': '',
            'results': item.get('results', []) or [], 'error': item.get('error', ''),
            'paused': False, 'stop': False, 'cancel_event': threading.Event(),
        }


def _create_task(name: str, kind: str, total: int, folder: str = '',
                 paths=None, options=None) -> str:
    """登记一个后台任务，返回 task_id。"""
    global _task_seq
    with TASKS_LOCK:
        _task_seq += 1
        tid = f"t{_task_seq}"
        TASKS[tid] = {
            'id': tid, 'name': name, 'kind': kind, 'folder': folder,
            'paths': list(paths or []), 'options': dict(options or {}),
            'status': 'running', 'stage': '',
            'done': 0, 'total': total, 'current': '', 'results': [], 'error': '',
            'paused': False, 'stop': False, 'cancel_event': threading.Event(),
        }
    _persist()
    return tid


def _task_update(tid: str, **fields):
    with TASKS_LOCK:
        TASKS[tid].update(fields)


def _task_add_result(tid: str, res: dict):
    with TASKS_LOCK:
        TASKS[tid]['done'] += 1
        TASKS[tid]['results'].append(res)
    _persist()


def _task_gate(tid: str) -> bool:
    """每处理一首前调用：返回 False 表示已终止应退出；暂停期间挂起等待。"""
    with TASKS_LOCK:
        if TASKS[tid].get('stop'):
            return False
        paused = TASKS[tid].get('paused', False)
    while paused:
        time.sleep(0.3)
        with TASKS_LOCK:
            if TASKS[tid].get('stop'):
                return False
            paused = TASKS[tid].get('paused', False)
    return True


def _finish_task(tid: str):
    """任务退出时落定状态：被终止记 stopped，正常完成记 done。"""
    with TASKS_LOCK:
        TASKS[tid]['status'] = 'stopped' if TASKS[tid].get('stop') else 'done'
        TASKS[tid]['current'] = ''
        TASKS[tid]['paused'] = False
    _persist()


def _restart_task(tid: str):
    """从断点重启中断任务：按类型重新拉起线程，已成功的曲目由线程函数自动跳过。

    返回 ``(ok, error)``。
    """
    t = TASKS.get(tid)
    if not t:
        return False, '任务不存在'
    kind = t.get('kind', '')
    folder = t.get('folder', '')
    paths = list(t.get('paths') or [])
    options = dict(t.get('options') or {})
    with TASKS_LOCK:
        t['stop'] = False
        t['paused'] = False
        t['current'] = ''
        t['status'] = 'running'
        t['cancel_event'] = threading.Event()

    if kind == 'fix':
        threading.Thread(target=_run_fix_task, args=(tid, paths, options), daemon=True).start()
    elif kind == 'delete':
        threading.Thread(target=_run_delete_task, args=(tid, paths, folder), daemon=True).start()
    elif kind == 'dedup':
        members, _ = _scan_members(folder)
        groups = _dup_groups(members)
        threading.Thread(target=_run_dedup_task, args=(tid, groups, folder), daemon=True).start()
    elif kind == 'autofix':
        members, _ = _scan_members(folder)
        wanted = set(paths)
        members = [m for m in members if m['path'] in wanted]
        cover, lyric, _ = _classify(members)
        groups = _dup_groups(members)
        threading.Thread(target=_run_autofix, args=(tid, cover, lyric, groups, options, folder),
                         daemon=True).start()
    else:
        return False, '未知任务类型，无法续跑'
    _persist()
    return True, ''


# ---------------------------------------------------------------------------
# 路径安全校验
# ---------------------------------------------------------------------------

def _within(root: str, path: str) -> bool:
    """判断 path 是否位于 root 目录之内（防越界删除）。"""
    if not root or not path:
        return False
    root_abs = os.path.abspath(root)
    path_abs = os.path.abspath(path)
    try:
        return os.path.commonpath([root_abs, path_abs]) == root_abs
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------

def _stats(tracks, groups):
    no_lyric = no_cover = need_fix = instrumental = no_timestamp = 0
    for t in tracks:
        issues = set(t.get('issues', []))
        if {'no_lyric', 'placeholder'} & issues:
            no_lyric += 1
        if not t.get('has_cover'):
            no_cover += 1
        if lyric_norm.FIXABLE_ISSUES & issues:
            need_fix += 1
        if 'plain_text' in issues:
            no_timestamp += 1
        if 'instrumental' in issues:
            instrumental += 1
    duplicates = sum(1 for g in groups if g['size'] > 1)
    return {
        'total': len(tracks),
        'no_lyric': no_lyric,
        'no_cover': no_cover,
        'need_fix': need_fix,
        'no_timestamp': no_timestamp,
        'instrumental': instrumental,
        'duplicates': duplicates,
    }


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

@app.route('/')
def index():
    return send_from_directory(STATIC_DIR, 'index.html')


@app.route('/api/scan', methods=['POST'])
def api_scan():
    body = request.get_json(silent=True) or {}
    folder = (body.get('folder') or '').strip()
    recursive = bool(body.get('recursive', True))
    raw = tags.scan_folder(folder, recursive)
    tracks = [tags.inspect_track(p) for p in (x['path'] for x in raw)]
    members, groups = dedup.group_tracks(tracks)
    stats = _stats(members, groups)
    # 列表不回传封面字节，避免 payload 过大
    for t in members:
        t.pop('cover_bytes', None)
    return jsonify({'tracks': members, 'groups': groups, 'stats': stats})


@app.route('/api/inspect', methods=['POST'])
def api_inspect():
    body = request.get_json(silent=True) or {}
    path = (body.get('path') or '').strip()
    report = tags.inspect_track(path)
    cover_b64 = ''
    if report.get('has_cover'):
        audio, fmt = tags._open_audio(path)
        data, mime = tags.read_cover(audio, fmt)
        if data:
            cover_b64 = f"data:{mime};base64,{base64.b64encode(data).decode()}"
    report['cover_base64'] = cover_b64
    return jsonify(report)


@app.route('/api/cover/upload', methods=['POST'])
def api_cover_upload():
    """手动选择本地图片内嵌到指定曲目（封面手动插入）。"""
    path = (request.form.get('path') or '').strip()
    folder = (request.form.get('folder') or '').strip()
    f = request.files.get('file')
    if not path or f is None:
        return jsonify({'ok': False, 'error': '缺少曲目或图片文件'})
    if folder and not _within(folder, path):
        return jsonify({'ok': False, 'error': '路径不在扫描目录内'})
    data = f.read()
    mime, ok = _sniff_image(data)
    if not ok:
        return jsonify({'ok': False, 'error': '所选文件不是有效图片'})
    try:
        audio, fmt = tags._open_audio(path)
        written = tags.write_cover(audio, fmt, data, mime)
        if not written:
            return jsonify({'ok': False, 'error': '当前容器不支持该封面格式（M4A 仅支持 JPEG/PNG）'})
        audio.save()
        return jsonify({'ok': True, 'mime': mime, 'size': len(data)})
    except Exception as e:
        return jsonify({'ok': False, 'error': f'写入失败：{type(e).__name__}'})


@app.route('/api/diag/online', methods=['POST'])
def api_diag_online():
    """在线链路自检：环境 / 证书 / 域名连通 / 一次实测抓取，返回诊断明细。"""
    import platform
    info = {'python': platform.python_version(), 'platform': sys.platform}

    try:
        import certifi
        ca_path = certifi.where()
        info['certifi_path'] = ca_path
        info['ca_exists'] = os.path.exists(ca_path)
    except Exception as e:
        info['certifi_path'] = f'未加载: {type(e).__name__}'
        info['ca_exists'] = False

    probes = []
    domains = {
        '咪咕': 'https://h5.nf.migu.cn/',
        '网易云': 'https://music.163.com/',
        '酷我': 'https://m.kuwo.cn/',
        'QQ音乐': 'https://y.qq.com/',
    }
    ua = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36'
    try:
        import requests
        for name, url in domains.items():
            try:
                resp = requests.get(url, timeout=(4, 8), headers={'User-Agent': ua})
                probes.append({'source': name, 'ok': True, 'detail': f'HTTP {resp.status_code}'})
            except Exception as e:
                probes.append({'source': name, 'ok': False, 'detail': f'{type(e).__name__}: {str(e)[:120]}'})
    except Exception as e:
        probes.append({'source': 'requests', 'ok': False, 'detail': f'导入失败 {type(e).__name__}'})
    info['probes'] = probes

    try:
        r = PROVIDER.fetch('晴天', '周杰伦', want_lyric=True, want_cover=True)
        info['fetch'] = {
            'lyric_len': len(r['lyric']),
            'cover_bytes': len(r['cover_bytes']) if r['cover_bytes'] else 0,
            'cover_mime': r.get('cover_mime', ''),
            'cover_url': r.get('cover_url', ''),
            'source': r['source'],
            'search_fail': r.get('search_fail', ''),
            'cover_fail': r.get('cover_fail', ''),
        }
    except Exception as e:
        info['fetch'] = {'error': f'{type(e).__name__}: {str(e)[:160]}'}
    return jsonify({'ok': True, 'info': info})


# ---------------------------------------------------------------------------
# 时间轴体检：只读检测「歌词时间轴是否与音频对齐」，不动文件
# ---------------------------------------------------------------------------

TIMELINE_LABEL = {
    'aligned': '与官方一致', 'drift': '时间轴偏移', 'mismatch': '词与官方不符',
    'retime': '时间轴需重排',
    'tempo': '速度差校正',
    'conflict': '词轴冲突', 'uncertain': '无法核验', 'no_timestamp': '无时间轴',
    'no_lyric': '无歌词', 'no_duration': '时长未知', 'error': '读取失败',
    'no_audio': '无法解码',
    'asr_aligned': '语音对齐', 'asr_ready': '语音可定位',
}


def _diag_text(ainfo: dict, path: str = '') -> str:
    """把「对不上」量化成一行，用户截图就能看出是解码问题还是词本身不对。"""
    hit = max(float(ainfo.get('hit_before') or 0), float(ainfo.get('score_before') or 0))
    parts = ['贴合 %s' % ('≈0%' if hit < 0.01 else '%.0f%%' % (hit * 100))]
    if ainfo.get('null_max'):
        parts.append('%.1f× 随机水位' % float(ainfo.get('sig') or 0))
    if ainfo.get('rms_db'):
        parts.append('音量 %.0fdB' % float(ainfo['rms_db']))
    spec = _src_spec(path) if path else ''
    if spec:
        parts.append(spec)
    return '词与音频无对应（%s）' % ' · '.join(parts)


def _src_spec(path: str) -> str:
    """源文件规格（44.1k/16bit 之类），用来和「解码出不出声」对照排查。"""
    try:
        from mutagen import File as MFile
        info = getattr(MFile(path), 'info', None)
        sr = int(getattr(info, 'sample_rate', 0) or 0)
        bd = int(getattr(info, 'bits_per_sample', 0) or 0)
        if sr:
            return '%dk%s' % (int(round(sr / 1000.0)), ('/%dbit' % bd) if bd else '')
    except Exception:
        pass
    return ''


def _ts_list(lyric: str) -> list:
    """歌词里所有时间轴毫秒值（行首标签，不含重复内联标签）。"""
    out = []
    for _idx, stamps in audio_sync._line_times(lyric or ''):
        if stamps:
            out.append(stamps[0])
    return out


def _lyric_text(lyric: str) -> str:
    """歌词正文归一：去时间标签、去制作信息行、去标点空白，只留字。"""
    import re as _re
    keep = []
    for line in (lyric or '').splitlines():
        text = lrc_time.strip_tag(line) if hasattr(lrc_time, 'strip_tag') else line
        text = _re.sub(r'\[[^\]]*\]', '', text).strip()
        if not text or audio_sync._is_meta(text):
            continue
        if audio_sync._is_meta(''.join(text.split()[:6])):
            continue
        keep.append(text)
    t = ''.join(keep).lower()
    return _re.sub(r'[^0-9a-z\u4e00-\u9fff]+', '', t)


def _timeline_sane(lyric: str, duration: float) -> tuple:
    """词轴自身是否自洽：只靠时长与行结构，这几条是真能判的。"""
    ts = _ts_list(lyric)
    probs = []
    if len(ts) < 3:
        return False, ['时间轴行数过少']
    if any(b < a for a, b in zip(ts, ts[1:])):
        probs.append('时间轴乱序')
    if duration:
        if ts[-1] > duration * 1000 + 2500:
            probs.append('末行 %.0fs 超出时长 %.0fs' % (ts[-1] / 1000.0, duration))
        if ts[0] > 90000:
            probs.append('首行 %.0fs 太靠后' % (ts[0] / 1000.0))
    gaps = sorted(b - a for a, b in zip(ts, ts[1:]))
    if gaps:
        med = gaps[len(gaps) // 2] / 1000.0
        if med < 0.8:
            probs.append('行距中位 %.1fs 过密' % med)
        elif med > 25:
            probs.append('行距中位 %.0fs 过疏' % med)
    dup = sum(1 for a, b in zip(ts, ts[1:]) if b == a)
    if dup > len(ts) * 0.4:
        probs.append('重复时间戳过多')
    return (not probs), probs


def _official_verify(title: str, artist: str, lyric: str, duration: float) -> dict:
    """拿在线官方带时间轴歌词核验本地词：文本对不对、轴自不自洽。

    音频起音流那条路已在真曲上验证为「无分辨力」（对齐与平移 5s、随机词轴得分几乎相同），
    所以判定退回可确定的事实：官方词文本 + 时间轴自身是否站得住。
    """
    import difflib
    res = {'verdict': 'uncertain', 'sim': 0.0, 'source': '', 'note': '', 'official': ''}
    if not title:
        res['note'] = '无标题，无法检索官方词'
        return res
    try:
        r = PROVIDER.fetch(title, artist, want_lyric=True, want_cover=False)
    except Exception as exc:
        res['note'] = '在线取词失败：%s' % str(exc)[:60]
        return res
    off = (r.get('lyric') or '').strip()
    res['source'] = r.get('source') or ''
    if len(_ts_list(off)) < 3:
        res['note'] = '官方词无时间轴或未取到'
        return res
    mine, theirs = _lyric_text(lyric), _lyric_text(off)
    if not mine:
        res['note'] = '本地词无正文'
        return res
    sim = difflib.SequenceMatcher(None, mine, theirs).ratio()
    matched = sum(b.size for b in difflib.SequenceMatcher(None, mine, theirs).get_matching_blocks())
    contain = matched / float(len(mine))
    sane, probs = _timeline_sane(lyric, duration)
    res.update(sim=round(sim, 3), contain=round(contain, 3), official=off,
               sane=sane, problems=probs)
    if sim >= 0.6 or contain >= 0.8:
        if sane:
            res['verdict'] = 'aligned'
            res['note'] = '文本与官方一致（%d%%），时间轴自洽' % int(max(sim, contain) * 100)
        else:
            res['verdict'] = 'retime'
            res['note'] = '文本与官方一致（%d%%），但时间轴有问题：%s' % (
                int(max(sim, contain) * 100), '、'.join(probs))
    elif sim < 0.35 and contain < 0.5:
        res['verdict'] = 'mismatch'
        res['note'] = '本地词与官方只对上 %d%%（%s）' % (int(max(sim, contain) * 100), res['source'])
    else:
        res['note'] = '文本部分吻合（%d%%），不动' % int(max(sim, contain) * 100)
    return res


def _official_text(vinfo: dict) -> str:
    return vinfo.get('note') or '官方词核验未通过'


def _timeline_probe(path: str, audio: bool = False, asr: bool = False) -> dict:
    """单曲时间轴体检：返回判定、首行偏移量（ms）与诊断备注。

    audio=True 时额外解码音频采样，用「人声活动度」判定词轴与真实演唱是否对齐，
    这是唯一能发现「整首平移、时长却吻合」的判定方式。
    """
    item = {'path': path, 'filename': os.path.basename(path), 'title': '',
            'artist': '', 'duration': 0, 'verdict': 'no_lyric', 'label': '',
            'delta': 0, 'gap': 0, 'first': 0, 'last': 0, 'lines': 0, 'notes': []}
    try:
        report = tags.inspect_track(path)
    except Exception as exc:
        item.update(verdict='error', notes=[f'{type(exc).__name__}: {exc}'[:120]])
        item['label'] = TIMELINE_LABEL['error']
        return item

    item.update(title=report.get('title', ''), artist=report.get('artist', ''),
                duration=report.get('duration', 0), src_spec=_src_spec(path),
                lines=report.get('time_lines', 0),
                has_sylt=bool(report.get('has_sylt')),
                lrc_file=report.get('lrc_file', ''))
    if report.get('error'):
        item.update(verdict='error', notes=[str(report['error'])[:120]])
        item['label'] = TIMELINE_LABEL['error']
        return item
    lyric = report.get('lyric') or ''
    if not lyric:
        # 只有外挂 .lrc 的曲目也要能核验：播放器读的就是这个文件
        side_text = ''
        try:
            side_text = tags.find_external_lrc(path) or ''
        except Exception:
            side_text = ''
        if side_text.strip():
            lyric = side_text
            item['lrc_file'] = item.get('lrc_file') or '(外挂 .lrc)'
            item['lines'] = lyric_norm.count_timestamp_lines(lyric)
            item['has_timestamp'] = lyric_norm.has_timestamp(lyric)
            report['has_timestamp'] = item['has_timestamp']
    if not lyric:
        item['label'] = TIMELINE_LABEL['no_lyric']
        return item
    if not report.get('has_timestamp'):
        item['verdict'] = 'no_timestamp'
        item['label'] = TIMELINE_LABEL['no_timestamp']
        return item

    duration = report.get('duration') or 0
    if not duration:
        item['verdict'] = 'no_duration'
        item['label'] = TIMELINE_LABEL['no_duration']
        return item

    before_first = lrc_time.first_ms(lrc_time.timed(lrc_time.parse(lyric)['entries']))
    fixed, info = lrc_time.autofit(lyric, duration)
    after_first = lrc_time.first_ms(lrc_time.timed(lrc_time.parse(fixed)['entries']))
    changed = fixed.strip() != lyric.strip()
    if info['verdict'] == 'mismatch':
        verdict = 'mismatch'
    elif changed:
        verdict = 'drift'
    else:
        verdict = 'aligned'
    # 内嵌与外挂 .lrc 首行不一致：播放器读哪一个都会「看起来没对齐」，必须统一
    if verdict in ('aligned', 'drift') and report.get('lrc_file'):
        side = tags.find_external_lrc(path)
        if side:
            shift = abs(lrc_time.first_seconds(side) - lrc_time.first_seconds(lyric))
            if shift >= 0.8:
                verdict = 'conflict'
                item['conflict_ms'] = int(shift * 1000)
    item.update(verdict=verdict, label=TIMELINE_LABEL[verdict],
                delta=after_first - before_first,
                gap=info['gap'], first=info['first'], last=info['last'],
                notes=info['notes'])

    if audio:
        try:
            v = _official_verify(item.get('title') or '', item.get('artist') or '',
                                 lyric, duration)
        except Exception as exc:
            v = {'verdict': 'uncertain', 'note': f'{type(exc).__name__}: {exc}'[:80]}
        item.update(official_verdict=v.get('verdict'), official_sim=v.get('sim', 0),
                    official_source=v.get('source', ''), official_note=v.get('note', ''))
        # 官方词核验结论优先：文本一致但轴乱 → 重排；文本不符 → 换词
        if v.get('verdict') in ('aligned', 'retime', 'mismatch', 'uncertain'):
            verdict = v['verdict']
            item.update(verdict=verdict, label=TIMELINE_LABEL.get(verdict, verdict),
                        delta=0, notes=[v.get('note') or ''])
    # 语音识别兜底：起音流分不清人声与伴奏，只有「第几秒唱了哪些字」是真依据
    if asr and (verdict in ('mismatch', 'uncertain', 'no_timestamp')
                or item.get('audio_verdict') in ('mismatch', 'uncertain', 'no_audio')):
        try:
            _lyric2, sinfo = asr_sync.align(lyric, path)
        except Exception as exc:
            sinfo = {'verdict': 'asr_failed', 'error': f'{type(exc).__name__}: {exc}'[:80]}
        item['asr'] = sinfo
        if sinfo.get('verdict') == 'asr_aligned':
            item.update(verdict='asr_aligned', label=TIMELINE_LABEL['asr_aligned'],
                        asr_ratio=sinfo.get('ratio', 0),
                        notes=['语音识别对上 %d%% 的字，可重排词轴' % int((sinfo.get('ratio') or 0) * 100)])
        elif sinfo.get('verdict') == 'asr_failed' and sinfo.get('error'):
            item['notes'] = (item.get('notes') or []) + ['语音：' + str(sinfo['error'])[:60]]
    return item


@app.route('/api/timeline/scan', methods=['POST'])
def api_timeline_scan():
    """手动时间轴体检。body：{paths:[...]} 或 {folder:'...'}，只读不写盘。"""
    body = request.get_json(force=True, silent=True) or {}
    paths = [p for p in (body.get('paths') or []) if isinstance(p, str) and p]
    if not paths:
        folder = (body.get('folder') or '').strip()
        if not folder:
            return jsonify({'ok': False, 'error': '请先扫描文件夹，或勾选要检测的曲目'})
        if not os.path.isdir(folder):
            return jsonify({'ok': False, 'error': '文件夹不存在'})
        try:
            members, _ = _scan_members(folder)
        except Exception as exc:
            return jsonify({'ok': False, 'error': f'扫描失败：{exc}'})
        paths = [t['path'] for t in members]
    if not paths:
        return jsonify({'ok': False, 'error': '没有可检测的曲目'})

    # 默认走采样判定：只比时长会把整首平移的曲目判成「已对齐」
    audio = body.get('audio')
    audio = True if audio is None else bool(audio)
    # 语音识别很慢（接近实时），默认关；开了就只小批跑
    asr = bool(body.get('asr'))
    offset = max(0, int(body.get('offset') or 0))
    limit = int(body.get('limit') or (20 if audio else 2000))
    limit = max(1, min(limit, 6 if asr else (40 if audio else 2000)))
    chunk = paths[offset:offset + limit]
    if not chunk:
        return jsonify({'ok': True, 'items': [], 'stats': {}, 'next_offset': None})
    items = [_timeline_probe(p, audio=audio, asr=asr) for p in chunk]
    stats = {'total': len(items), 'aligned': 0, 'drift': 0, 'mismatch': 0,
             'retime': 0, 'conflict': 0, 'uncertain': 0, 'no_timestamp': 0,
             'skipped': 0, 'asr_aligned': 0, 'needs_fix': 0}
    for it in items:
        v = it['verdict']
        if v in stats:
            stats[v] += 1
        else:
            stats['skipped'] += 1
    stats['needs_fix'] = (stats['drift'] + stats['mismatch'] + stats['retime']
                          + stats['conflict'] + stats['asr_aligned'])
    if audio:
        stats['official_off'] = sum(1 for it in items
                                    if it.get('official_verdict') in ('mismatch', 'retime'))
        stats['official_ok'] = sum(1 for it in items if it.get('official_verdict') == 'aligned')
        stats['official_na'] = sum(1 for it in items if it.get('official_verdict') == 'uncertain')
    nxt = offset + len(chunk)
    return jsonify({'ok': True, 'items': items, 'stats': stats,
                    'next_offset': nxt if nxt < min(len(paths), 2000) else None,
                    'total': len(paths)})


def _audio_candidate_scorer(path: str):
    """构造「候选词轴落在真实演唱上的比例」打分器，供在线选源时排序。

    多个音源给的 LRC 版本不同、时间轴质量参差，用同一套采样指标横向比较，
    系统偏差会被抵消，谁更贴合这首歌的真实演唱就选谁。
    """
    try:
        probe = audio_sync.analyze(path)
    except Exception:
        return None
    if not probe.get('ok') or not probe.get('flux'):
        return None
    fc, fnorm = audio_sync._centered(probe['flux'])

    def _score(lyric: str) -> float:
        times = [t for _, ts in audio_sync._line_times(lyric) for t in ts]
        if len(times) < 4:
            return 0.0
        # 贴合度：候选词轴落在真实演唱起音上的余弦相似度
        return audio_sync._corr(fc, fnorm, times, 0)

    return _score


def _sync_sidecar(path: str, lyric: str, options: dict) -> bool:
    """同名 .lrc 存在时同步校准后的词轴，避免播放器读外部歌词盖过内嵌修正。"""
    if not options.get('sync_lrc', True) or not lyric:
        return False
    old = tags.find_external_lrc(path)
    if not old:
        return False
    if old.strip() == lyric.strip():
        return False
    return bool(tags.write_external_lrc(path, lyric))


def _timeline_suspect(lyric: str, duration=None, title: str = '', artist: str = '') -> bool:
    """已有时间轴是否明显可疑：多数行没时间戳 / 乱序 / 行距过密 / 末行超时长。

    只统计真正的歌词行（跳过作词作曲等署名行、标题行）；纯音乐/只有署名的歌词返回 False。
    """
    try:
        import spw_align
        ent = spw_align.parse_entries(lyric or '')
        real = [e for e in ent if e.get('kind') == 'line' and (e.get('text') or '').strip()
                and not spw_align.is_credit_line(e.get('text'), title or '', artist or '')]
        if len(real) < 2:
            return False
        ts = [float(e['ts']) for e in real if e.get('ts') is not None]
        if len(ts) < 0.6 * len(real):     # 多数歌词行没有时间戳（纯文本 / 只标了一两行）
            return True
        if any(b < a - 0.05 for a, b in zip(ts, ts[1:])):   # 乱序
            return True
        dur = float(duration or 0)
        if dur and ts[-1] > dur + 3.0:     # 末行时间戳超出音频时长
            return True
    except Exception:
        return False
    return False


def _process_one(path: str, options: dict, cancel_event=None) -> dict:
    """单首修复 / 内嵌，返回带 actions 的报告。"""
    report = tags.inspect_track(path)
    report['actions'] = []
    if report.get('error'):
        report['actions'].append('failed')
        return report

    audio, fmt = tags._open_audio(path)
    title, artist = report.get('title', ''), report.get('artist', '')

    # ---- 1. 本地 .lrc 覆盖 ----
    target_lyric = report['lyric']
    # 内嵌词为空时用外挂 .lrc 顶上：只有外挂词的曲目同样要能核验和修正
    if options.get('use_lrc') or not target_lyric:
        lrc = tags.find_external_lrc(path)
        if lrc:
            target_lyric = lrc
            report['actions'].append('lrc')

    # ---- 2. 本地歌词清洗 + 时间轴全自动校准 ----
    duration = report.get('duration') or 0
    timeline = {'verdict': 'none', 'gap': 0, 'offset': 0, 'last': 0, 'notes': []}
    if options.get('fix_lyric'):
        if target_lyric and not lyric_norm.is_instrumental(target_lyric):
            before = target_lyric
            replaced = False
            # 先按「原始词」与官方带轴词比对：文本不符→换词，文本一致但轴乱→用官方轴重排
            timeline = {'verdict': 'none', 'gap': 0, 'offset': 0, 'last': 0, 'notes': []}
            if options.get('official', True) and lyric_norm.has_timestamp(before):
                v = _official_verify(title, artist, before, duration)
                report['official'] = {'verdict': v.get('verdict'), 'sim': v.get('sim', 0),
                                      'source': v.get('source', ''), 'note': v.get('note', '')}
                if v.get('verdict') in ('mismatch', 'retime') and v.get('official'):
                    target_lyric = v['official']
                    replaced = True
                    timeline = {'verdict': 'ok', 'gap': 0, 'offset': 0, 'last': 0, 'notes': []}
                    report['actions'].append('lyric_sourced')
                    report['official_replaced'] = v.get('verdict')
                    report['error'] = ''
                elif v.get('verdict') == 'uncertain':
                    report['actions'].append('official_uncertain')
                    if not report.get('error'):
                        report['error'] = '官方词核验：' + (v.get('note') or '未取到官方词')
            # 官方词也不可用时退回本地校准：小数位归一 / offset 内联 / 越界裁剪
            if not replaced and options.get('retime', True) and lyric_norm.has_timestamp(before):
                target_lyric, timeline = lrc_time.autofit(before, duration)
            # 音频起音流：真曲上实测与随机词轴同分，已停用；留开关只为复现实验
            if os.environ.get('SK_FORCE_AUDIO') and lyric_norm.has_timestamp(target_lyric):
                target_lyric, ainfo = audio_sync.align(target_lyric, path, snap=True,
                                                       expected_duration=duration)
                report['audio_sync'] = ainfo
                if ainfo['verdict'] == 'drift':
                    report['actions'].append('audio_synced')
            if target_lyric != report['raw_lyric']:
                report['actions'].append('lyric_fixed')
            if target_lyric != before:
                # retimed＝小数位/offset/伸缩校正；trimmed＝裁掉唱不出来的越界行
                report['actions'].append(
                    'lyric_retimed' if timeline.get('verdict') in ('retimed', 'ok', 'no_duration')
                    else 'timeline_trimmed')
            if not options.get('dry_run'):
                tags.write_lyric(audio, fmt, target_lyric)
                if _sync_sidecar(path, target_lyric, options):
                    report['actions'].append('lrc_synced')
            report['lyric'] = target_lyric
        elif not target_lyric:
            report['actions'].append('lyric_missing')
    report['timeline'] = timeline
    timeline_bad = timeline.get('verdict') == 'mismatch'
    # 采样证实词对不上（词是别的歌/别的版本）同样要换源，否则永远是「修了也没用」
    if report.get('audio_bad'):
        timeline_bad = True

    # ---- 3. 本地封面内嵌 ----
    if options.get('embed_cover') and not report['has_cover']:
        cover_bytes, mime = tags.find_external_cover(path)
        if cover_bytes:
            if not options.get('dry_run'):
                tags.write_cover(audio, fmt, cover_bytes, mime)
            report['has_cover'] = True
            report['cover_mime'] = mime
            report['cover_size'] = len(cover_bytes)
            report['actions'].append('cover_from_file')

    # ---- 4. 在线兜底：仍缺词 / 缺封面 / 无时间轴 / 时间轴与音频不符时联网补全 ----
    fetched = None
    if options.get('backup_fill'):
        need_lyric = not report['has_lyric'] or timeline_bad
        # 纯文本补轴要显式开启时间轴专项；时轴与音频版本不符属缺陷，无条件换源
        need_timeline = report.get('has_lyric') and (
            timeline_bad
            or bool(options.get('force_timeline'))
            or (bool(options.get('timeline')) and not report.get('has_timestamp')))
        need_cover = not report['has_cover']
        if need_lyric or need_timeline or need_cover:
            audio_scorer = None
            if options.get('audio_sync') and (need_lyric or need_timeline):
                audio_scorer = _audio_candidate_scorer(path)
            fetched = PROVIDER.fetch(title, artist,
                                     want_lyric=(need_lyric or need_timeline),
                                     want_cover=need_cover,
                                     need_timeline=need_timeline,
                                     cancel_event=cancel_event,
                                     duration=duration,
                                     audio_score=audio_scorer)
            if (need_lyric or need_timeline) and fetched['lyric']:
                accept = True
                if need_timeline and not lyric_norm.has_timestamp(fetched['lyric']):
                    accept = False  # 在线词同样无时间轴，保留本地纯文本
                picked = fetched['lyric']
                finfo = None
                if accept and options.get('retime', True) \
                        and lyric_norm.has_timestamp(picked):
                    picked, finfo = lrc_time.autofit(picked, duration)
                # 强制重取：本地首行与在线首行差 ≥0.8s 才覆盖，专治整首平移
                if accept and options.get('force_timeline') and not timeline_bad \
                        and finfo is not None and lyric_norm.has_timestamp(report.get('lyric') or ''):
                    delta = abs(lrc_time.first_seconds(picked)
                                - lrc_time.first_seconds(report.get('lyric') or ''))
                    if delta < 0.8:
                        accept = False
                # 换源后贴合度没变好：不覆盖本地，避免越换越偏
                if accept and timeline_bad and finfo is not None:
                    if finfo['verdict'] == 'mismatch' and \
                            abs(finfo['gap']) >= abs(timeline.get('gap') or 0):
                        accept = False
                        report['actions'].append('timeline_kept')
                if accept and options.get('audio_sync') and \
                        lyric_norm.has_timestamp(picked):
                    # 新词轴同样要用采样验一遍：换源只保证版本对，唱到第几秒得听
                    picked, pinfo = audio_sync.align(picked, path, snap=True,
                                                     expected_duration=duration)
                    if pinfo['verdict'] == 'drift':
                        report['actions'].append('audio_synced')
                        report['audio_sync'] = pinfo
                    elif pinfo['verdict'] == 'mismatch':
                        report['actions'].append('audio_mismatch')
                        report['audio_sync'] = pinfo
                    elif pinfo['verdict'] == 'uncertain':
                        report['actions'].append('audio_uncertain')
                        report['audio_sync'] = pinfo
                    if pinfo['verdict'] == 'mismatch':
                        # 换来的词唱起来也对不上：保留原文件，别越换越脏
                        accept = False
                        report['actions'].append('timeline_kept')
                if accept:
                    if not options.get('dry_run'):
                        tags.write_lyric(audio, fmt, picked)
                        if _sync_sidecar(path, picked, options):
                            report['actions'].append('lrc_synced')
                    report['has_lyric'] = True
                    report['lyric'] = picked
                    report['actions'].append('lyric_backup')
                    report['backup_source'] = fetched['source']
                    report['matched_name'] = fetched['matched_name']
                    report['matched_artist'] = fetched['matched_artist']
                    report['matched_duration'] = fetched.get('matched_duration', 0)
                    if finfo is not None:
                        report['timeline'] = finfo
                    if timeline_bad:
                        report['actions'].append('timeline_refetched')
                else:
                    report['actions'].append('timeline_kept')
            elif need_lyric:
                report['actions'].append('backup_failed')
            if need_cover:
                if fetched['cover_bytes']:
                    if not options.get('dry_run'):
                        written = tags.write_cover(audio, fmt, fetched['cover_bytes'],
                                                   fetched['cover_mime'])
                    else:
                        written = True
                    if written:
                        report['has_cover'] = True
                        report['cover_mime'] = fetched['cover_mime']
                        report['cover_size'] = len(fetched['cover_bytes'])
                        report['actions'].append('cover_backup')
                    else:
                        # 容器不支持该封面格式（如 ogg 内嵌 / m4a 收 webp）
                        report['actions'].append('cover_unsupported')
                        report['cover_fail'] = '当前音频容器不支持内嵌该封面格式'
                else:
                    report['actions'].append('cover_failed')
                    report['cover_fail'] = fetched.get('cover_fail', '')

        # 汇总在线兜底失败原因写入 error，供前端失败明细展示（不再只显示动作名）
        if fetched is not None and not report.get('error'):
            reasons = []
            if 'cover_failed' in report['actions']:
                reasons.append(f"封面：{fetched.get('cover_fail') or fetched.get('search_fail') or '在线未取到封面'}")
            if 'backup_failed' in report['actions'] or 'lyric_missing' in report['actions']:
                reasons.append(f"歌词：{fetched.get('search_fail') or '在线未取到歌词'}")
            if reasons:
                report['error'] = '；'.join(reasons)

    # ---- 5. 本地 AI 打轴（内嵌 HTDemucs 人声分离 + HubertFA 音素对齐，离线）----
    if options.get('ai_align') and not options.get('dry_run'):
        cur = report.get('lyric') or ''
        if cur.strip() and not lyric_norm.is_instrumental(cur):
            try:
                import spw_align
                ok_ai, why = spw_align.available()
            except Exception as exc:  # noqa: BLE001
                ok_ai, why = False, str(exc)
            if not ok_ai:
                report['actions'].append('ai_unavailable')
                report['ai_reason'] = why
            elif (options.get('ai_force') or timeline_bad
                  or not lyric_norm.has_timestamp(cur)
                  or _timeline_suspect(cur, duration, title, artist)):
                res = spw_align.align_lyric(cur, path, title=title, artist=artist,
                                            cancel_event=cancel_event)
                ainfo = res.get('info') or {}
                report['ai_align'] = ainfo
                if ainfo.get('ok'):
                    new_lyric = res.get('lyric') or ''
                    if new_lyric:
                        tags.write_lyric(audio, fmt, new_lyric)
                        if _sync_sidecar(path, new_lyric, options):
                            report['actions'].append('lrc_synced')
                        report['lyric'] = new_lyric
                    report['actions'].append('ai_aligned')
                    timeline = {'verdict': 'ok', 'gap': 0, 'offset': 0, 'last': 0,
                                'notes': []}
                    report['timeline'] = timeline
                    timeline_bad = False
                    if str(report.get('error') or '').startswith(('官方词核验', '时间轴与音频')):
                        report['error'] = ''
                else:
                    report['actions'].append('ai_failed')
                    if not report.get('error'):
                        report['error'] = 'AI 打轴失败：' + (ainfo.get('reason') or '未知原因')

    # 时间轴仍与音频不符（无源可换）：透出原因，便于前端标红
    if report.get('timeline', {}).get('verdict') == 'mismatch' and not report.get('error'):
        gap = report['timeline'].get('gap') or 0
        notes = report['timeline'].get('notes') or []
        tail = ('（' + '；'.join(notes) + '）') if notes else ''
        report['error'] = '时间轴与音频时长不符，差 %.0fs%s' % (abs(gap) / 1000.0, tail)

    if not options.get('dry_run'):
        audio.save()

    # 重算问题标签
    cleaned = report.get('lyric', '')
    issues = lyric_norm.detect_issues(cleaned, cleaned)
    if report['has_cover']:
        issues = [i for i in issues if i != 'no_cover']
    report['issues'] = issues
    report['issue_labels'] = [lyric_norm.describe_issue(i) for i in issues]
    report['has_timestamp'] = lyric_norm.has_timestamp(cleaned)
    report['lyric_format'] = lyric_norm.lyric_format(cleaned)
    report['time_lines'] = lyric_norm.count_timestamp_lines(cleaned)
    report['line_count'] = len([ln for ln in cleaned.split('\n') if ln.strip()])
    report['ok'] = not (lyric_norm.FIXABLE_ISSUES & set(issues))
    return report


def _fix_workers() -> int:
    """并发处理曲目的线程数（SK_WORKERS 可覆盖，默认 4）。"""
    try:
        n = int(os.environ.get('SK_WORKERS') or 4)
    except (TypeError, ValueError):
        n = 4
    cap = 8
    try:                       # 手机端同时开太多 MediaCodec 实例容易 OOM
        from java import jclass  # type: ignore  # noqa: F401
        cap = 3
    except Exception:
        pass
    return max(1, min(n, cap))


def _fix_one(tid: str, path: str, options: dict):
    """处理单曲并写回结果；终止/暂停语义与串行时一致。"""
    if not _task_gate(tid):
        return
    with TASKS_LOCK:
        if TASKS[tid].get('stop'):
            return
        cancel_event = TASKS[tid].get('cancel_event')
    _task_update(tid, current=path)
    try:
        res = _process_one(path, options, cancel_event)
    except Exception:
        res = {'path': path, 'actions': ['failed'], 'error': traceback.format_exc(limit=3)}
    _task_add_result(tid, res)


def _run_fix_task(tid: str, paths: list, options: dict):
    """批量修复：多线程并行处理（解码与联网都在 C/requests 层释放 GIL，能真加速）。"""
    done = _done_paths(tid)
    todo = [p for p in paths if p not in done]
    workers = min(_fix_workers(), max(1, len(todo)))
    if workers > 1:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_fix_one, tid, p, options) for p in todo]
            for fut in as_completed(futs):
                try:
                    fut.result()
                except Exception:
                    pass
    else:
        for path in todo:
            _fix_one(tid, path, options)
    _finish_task(tid)


@app.route('/api/fix', methods=['POST'])
def api_fix():
    body = request.get_json(silent=True) or {}
    paths = body.get('paths') or []
    folder = (body.get('folder') or '').strip()
    options = body.get('options') or {}
    if not paths:
        return jsonify({'started': False, 'error': '未选择曲目'})
    if options.get('embed_cover') and not options.get('fix_lyric'):
        name = '内嵌封面'
    elif options.get('fix_lyric'):
        name = '修复歌词'
    else:
        name = '标签修复'
    tid = _create_task(name, 'fix', len(paths), folder=folder, paths=paths, options=options)
    threading.Thread(target=_run_fix_task, args=(tid, paths, options), daemon=True).start()
    return jsonify({'started': True, 'task_id': tid, 'total': len(paths)})


def _run_delete_task(tid: str, paths: list, folder: str):
    """后台批量删除：直接物理删除，不进回收站；已成功的曲目跳过。"""
    done = _done_paths(tid)
    for path in paths:
        if path in done:
            continue
        if not _task_gate(tid):
            break
        _task_update(tid, current=path)
        try:
            if not _within(folder, path):
                res = {'path': path, 'actions': ['failed'], 'error': '路径不在扫描目录内'}
            else:
                action, err = tags.delete_track(path)
                res = {'path': path, 'actions': [action], 'error': err}
        except Exception:
            res = {'path': path, 'actions': ['failed'], 'error': traceback.format_exc(limit=3)}
        _task_add_result(tid, res)
    _finish_task(tid)


@app.route('/api/delete', methods=['POST'])
def api_delete():
    body = request.get_json(silent=True) or {}
    paths = body.get('paths') or []
    folder = (body.get('folder') or '').strip()
    if not paths:
        return jsonify({'started': False, 'error': '未选择曲目'})
    tid = _create_task('批量删除', 'delete', len(paths), folder=folder, paths=paths)
    threading.Thread(target=_run_delete_task, args=(tid, paths, folder), daemon=True).start()
    return jsonify({'started': True, 'task_id': tid, 'total': len(paths)})


def _process_dedup_groups(tid, groups, folder):
    """合并次品独有信息到最佳版本，再逐个物理删除次品副本（不负责收尾状态）。"""
    done = _done_paths(tid)
    for g in groups:
        best, rejects = g['best'], g['rejects']
        try:
            merged = _merge_group(best, rejects)
        except Exception:
            merged = ['merge_failed']
        for path in rejects:
            if path in done:
                continue
            if not _task_gate(tid):
                break
            _task_update(tid, stage='去重清理', current=path)
            try:
                if not _within(folder, path):
                    res = {'path': path, 'actions': ['failed'], 'error': '路径不在扫描目录内'}
                else:
                    action, err = tags.delete_track(path)
                    res = {'path': path, 'actions': merged + [action], 'error': err}
            except Exception:
                res = {'path': path, 'actions': ['failed'], 'error': traceback.format_exc(limit=3)}
            _task_add_result(tid, res)


def _run_dedup_task(tid, groups, folder):
    _process_dedup_groups(tid, groups, folder)
    _finish_task(tid)


def _dup_groups(members):
    """按重复组归并：返回 [{best, rejects:[...]}]，best 为保留的最佳版本。"""
    by_id = {}
    for t in members:
        if (t.get('group_size') or 1) > 1:
            by_id.setdefault(t.get('group_id'), []).append(t)
    groups = []
    for _gid, ms in by_id.items():
        best = next((m for m in ms if m.get('is_best')), ms[0])
        rejects = [m['path'] for m in ms if m['path'] != best['path']]
        if rejects:
            groups.append({'best': best['path'], 'rejects': rejects})
    return groups


def _merge_group(best_path: str, reject_paths: list) -> list:
    """把次品独有的封面 / 带时间轴歌词合并到最佳版本，返回合并动作列表。"""
    actions = []
    b_audio = b_fmt = None
    try:
        b_audio, b_fmt = tags._open_audio(best_path)
        b_rep = tags.inspect_track(best_path)
        need_cover = not b_rep['has_cover']
        need_lyric = (not b_rep['has_lyric']) or (not b_rep['has_timestamp'])
        for rp in reject_paths:
            r_audio = r_fmt = None
            try:
                r_audio, r_fmt = tags._open_audio(rp)
                r_rep = tags.inspect_track(rp)
                if need_cover and r_rep['has_cover']:
                    cbytes, cmime = tags.read_cover(r_audio, r_fmt)
                    if cbytes:
                        tags.write_cover(b_audio, b_fmt, cbytes, cmime)
                        actions.append('cover_merged')
                        need_cover = False
                if need_lyric and r_rep['has_lyric'] and r_rep['has_timestamp']:
                    rlyric = tags.read_lyric(r_audio, r_fmt)
                    if rlyric:
                        tags.write_lyric(b_audio, b_fmt, rlyric)
                        actions.append('lyric_merged')
                        need_lyric = False
            except Exception:
                continue
            finally:
                if r_audio is not None:
                    try: r_audio.close()
                    except Exception: pass
        if actions:
            b_audio.save()
    except Exception:
        actions.append('merge_failed')
    finally:
        if b_audio is not None:
            try: b_audio.close()
            except Exception: pass
    return actions


@app.route('/api/dedup', methods=['POST'])
def api_dedup():
    body = request.get_json(silent=True) or {}
    folder = (body.get('folder') or '').strip()
    if not folder:
        return jsonify({'started': False, 'error': '未选择文件夹'})
    members, _ = _scan_members(folder)
    groups = _dup_groups(members)
    if not groups:
        return jsonify({'started': False, 'error': '当前没有重复冗余副本'})
    total = sum(len(g['rejects']) for g in groups)
    member_paths = [m['path'] for m in members]
    tid = _create_task('去重清理', 'dedup', total, folder=folder, paths=member_paths)
    threading.Thread(target=_run_dedup_task, args=(tid, groups, folder), daemon=True).start()
    return jsonify({'started': True, 'task_id': tid, 'total': total})


@app.route('/api/progress')
def api_progress():
    with TASKS_LOCK:
        tasks = [{k: v for k, v in t.items() if k != 'cancel_event'}
                 for t in TASKS.values()]
    return jsonify({'tasks': tasks})


@app.route('/api/task/<tid>/pause', methods=['POST'])
def api_task_pause(tid):
    t = TASKS.get(tid)
    if not t:
        return jsonify({'ok': False, 'error': '任务不存在'})
    with TASKS_LOCK:
        t['paused'] = True
        t['status'] = 'paused'
    return jsonify({'ok': True})


@app.route('/api/task/<tid>/resume', methods=['POST'])
def api_task_resume(tid):
    t = TASKS.get(tid)
    if not t:
        return jsonify({'ok': False, 'error': '任务不存在'})
    # 暂停中的任务：唤醒挂起的线程。
    if t['status'] == 'paused':
        with TASKS_LOCK:
            t['paused'] = False
            t['status'] = 'running'
        _persist()
        return jsonify({'ok': True, 'resumed': True})
    # 进程中断的任务：从断点重新拉起线程，自动跳过已成功曲目。
    if t['status'] == 'interrupted':
        ok, err = _restart_task(tid)
        return jsonify({'ok': ok, 'error': err or '', 'resumed': True})
    return jsonify({'ok': False, 'error': '当前状态不可继续'})


@app.route('/api/task/<tid>/stop', methods=['POST'])
def api_task_stop(tid):
    t = TASKS.get(tid)
    if not t:
        return jsonify({'ok': False, 'error': '任务不存在'})
    with TASKS_LOCK:
        t['stop'] = True
        t['paused'] = False
        t['cancel_event'].set()
    return jsonify({'ok': True})


@app.route('/api/task/<tid>/delete', methods=['POST'])
def api_task_delete(tid):
    # 仅允许移除已完成 / 已终止的记录；进行中任务先停止，待结束后再清理
    t = TASKS.get(tid)
    if not t:
        return jsonify({'ok': False, 'error': '任务不存在'})
    if t['status'] in ('running', 'paused'):
        return jsonify({'ok': False, 'error': '任务进行中，无法删除；请先终止'})
    with TASKS_LOCK:
        TASKS.pop(tid, None)
    _persist()
    return jsonify({'ok': True})


@app.route('/api/tasks/clear', methods=['POST'])
def api_tasks_clear():
    # 批量清空：默认只清已完成 / 已终止的记录；body { all: true } 时清空全部
    body = request.get_json(silent=True) or {}
    clear_all = bool(body.get('all'))
    with TASKS_LOCK:
        if clear_all:
            removed = len(TASKS)
            TASKS.clear()
        else:
            done_ids = [k for k, v in TASKS.items() if v['status'] in ('done', 'stopped')]
            removed = len(done_ids)
            for k in done_ids:
                TASKS.pop(k, None)
    _persist()
    return jsonify({'ok': True, 'removed': removed})


# ---------------------------------------------------------------------------
# 一键修复：分类预览 + 流水线（封面 → 歌词 → 去重）
# ---------------------------------------------------------------------------

def _scan_members(folder: str):
    raw = tags.scan_folder(folder, True)
    tracks = [tags.inspect_track(p) for p in (x['path'] for x in raw)]
    members, groups = dedup.group_tracks(tracks)
    for t in members:
        t.pop('cover_bytes', None)
    return members, groups


def _classify(members):
    """按封面缺失 / 歌词问题 / 重复冗余三类归并，纯音乐不纳入歌词修复。"""
    cover, lyric, dup = [], [], []
    for t in members:
        issues = set(t.get('issues', []))
        instrumental = 'instrumental' in issues
        if not t.get('has_cover'):
            cover.append(t['path'])
        if not instrumental and ((lyric_norm.FIXABLE_ISSUES & issues) or not t.get('has_lyric')):
            lyric.append(t['path'])
        if (t.get('group_size') or 1) > 1 and not t.get('is_best'):
            dup.append(t['path'])
    return cover, lyric, dup


def _brief(members, paths):
    wanted = set(paths)
    out = []
    for t in members:
        if t['path'] in wanted:
            out.append({'path': t['path'], 'title': t.get('title') or '', 'artist': t.get('artist') or ''})
    return out


@app.route('/api/autofix/plan', methods=['POST'])
def api_autofix_plan():
    body = request.get_json(silent=True) or {}
    folder = (body.get('folder') or '').strip()
    paths = body.get('paths') or []
    if not folder:
        return jsonify({'error': '未选择文件夹'})
    if not paths:
        return jsonify({'error': '请先勾选要一键修复的曲目'})
    members, _ = _scan_members(folder)
    wanted = set(paths)
    members = [t for t in members if t['path'] in wanted]
    cover, lyric, dup = _classify(members)
    return jsonify({
        'counts': {'cover': len(cover), 'lyric': len(lyric), 'dup': len(dup)},
        'cover': _brief(members, cover),
        'lyric': _brief(members, lyric),
        'dup': _brief(members, dup),
    })


def _run_autofix(tid, cover, lyric, dup_groups, options, folder):
    done = _done_paths(tid)
    # 阶段 1：内嵌封面
    for path in cover:
        if path in done:
            continue
        if not _task_gate(tid):
            break
        _task_update(tid, stage='内嵌封面', current=path)
        try:
            res = _process_one(path, {**options, 'embed_cover': True, 'fix_lyric': False, 'use_lrc': False},
                              TASKS[tid]['cancel_event'])
        except Exception:
            res = {'path': path, 'actions': ['failed'], 'error': traceback.format_exc(limit=3)}
        _task_add_result(tid, res)

    # 阶段 2：修复歌词
    for path in lyric:
        if path in done:
            continue
        if not _task_gate(tid):
            break
        _task_update(tid, stage='修复歌词', current=path)
        try:
            res = _process_one(path, {**options, 'embed_cover': False, 'fix_lyric': True},
                              TASKS[tid]['cancel_event'])
        except Exception:
            res = {'path': path, 'actions': ['failed'], 'error': traceback.format_exc(limit=3)}
        _task_add_result(tid, res)

    # 阶段 3：去重清理（先合并次品独有信息到最佳版本，再物理删除次品）
    _process_dedup_groups(tid, dup_groups, folder)

    _finish_task(tid)
    with TASKS_LOCK:
        if TASKS[tid]['status'] != 'stopped':
            TASKS[tid]['stage'] = '完成'


@app.route('/api/autofix', methods=['POST'])
def api_autofix():
    body = request.get_json(silent=True) or {}
    folder = (body.get('folder') or '').strip()
    paths = body.get('paths') or []
    options = body.get('options') or {}
    if not folder:
        return jsonify({'started': False, 'error': '未选择文件夹'})
    if not paths:
        return jsonify({'started': False, 'error': '请先勾选要一键修复的曲目'})
    members, _ = _scan_members(folder)
    wanted = set(paths)
    members = [t for t in members if t['path'] in wanted]
    cover, lyric, _ = _classify(members)
    dup_groups = _dup_groups(members)
    dup_count = sum(len(g['rejects']) for g in dup_groups)
    total = len(cover) + len(lyric) + dup_count
    if total == 0:
        return jsonify({'started': False, 'error': '所选曲目没有需要修复或去重的问题'})
    tid = _create_task('一键修复', 'autofix', total, folder=folder, paths=paths, options=options)
    threading.Thread(
        target=_run_autofix, args=(tid, cover, lyric, dup_groups, options, folder),
        daemon=True).start()
    return jsonify({'started': True, 'task_id': tid, 'total': total,
                    'counts': {'cover': len(cover), 'lyric': len(lyric), 'dup': dup_count}})


def _resource_path(rel: str) -> str:
    """兼容源码目录与 PyInstaller 冻结目录(sys._MEIPASS)的资源路径。"""
    if getattr(sys, 'frozen', False):
        return os.path.join(sys._MEIPASS, rel)
    return os.path.join(BASE_DIR, rel)


def _win_pick_folder() -> str:
    """Windows 原生目录选择框（不依赖 tkinter，冻结包里也能用）。"""
    import ctypes
    from ctypes import wintypes

    class BROWSEINFOW(ctypes.Structure):
        _fields_ = [('hwndOwner', wintypes.HWND), ('pidlRoot', ctypes.c_void_p),
                    ('pszDisplayName', wintypes.LPWSTR), ('lpszTitle', wintypes.LPCWSTR),
                    ('ulFlags', wintypes.UINT), ('lpfn', ctypes.c_void_p),
                    ('lParam', wintypes.LPARAM), ('iImage', ctypes.c_int)]

    shell32 = ctypes.windll.shell32
    ole32 = ctypes.windll.ole32
    try:
        ole32.CoInitializeEx(None, 0x2)   # STA：后台线程里弹框必须自己初始化 COM
    except Exception:
        pass
    buf = ctypes.create_unicode_buffer(260)
    bi = BROWSEINFOW()
    bi.pszDisplayName = ctypes.cast(buf, wintypes.LPWSTR)
    bi.lpszTitle = '选择歌曲文件夹'
    bi.ulFlags = 0x00000001 | 0x00000040          # 只显示文件夹 + 新版对话框
    shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
    shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BROWSEINFOW)]
    pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
    if not pidl:
        return ''
    try:
        path = ctypes.create_unicode_buffer(1024)
        shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
        shell32.SHGetPathFromIDListW(ctypes.c_void_p(pidl), ctypes.cast(path, wintypes.LPWSTR))
        return path.value
    finally:
        ole32.CoTaskMemFree(ctypes.c_void_p(pidl))


@app.route('/api/pick-folder', methods=['POST'])
def api_pick_folder():
    # 安卓端无桌面对话框，靠输入框粘贴手机路径；桌面端弹系统选择框
    if os.name == 'nt':
        try:
            folder = _win_pick_folder()
        except Exception as exc:
            return jsonify({'folder': '', 'error': '弹框失败：%s' % exc})
        return jsonify({'folder': folder, 'error': '' if folder else '已取消选择'})
    return jsonify({'folder': '', 'error': '请在输入框粘贴歌曲文件夹路径（如 /storage/emulated/0/Music）'})


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=PORT, debug=False, threaded=True)
