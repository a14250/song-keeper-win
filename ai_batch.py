# -*- coding: utf-8 -*-
"""音乐标签优选 · 本机自动处理（命令行版）

扫描一个（或多个）歌曲目录，自动：
  1. 缺歌词 / 只有署名行 → SPW 多源在线歌词（AMLL / QQ / 酷狗 / 网易云 / 酷我 / LRCLIB …）+ musicdl 兜底
  2. 缺封面 → 在线补封面
  3. 时间轴缺失 / 乱序 / 越界 → 内嵌 AI 打轴（HTDemucs 人声分离 + HubertFA 音素对齐，纯离线）

用法：
    python ai_batch.py D:\\fffttpp\\456 D:\\fffttpp\\xxx
    python ai_batch.py D:\\fffttpp\\456 --workers 4 --ai-force        # 所有曲目强制 AI 重打轴
    python ai_batch.py D:\\fffttpp\\456 --files-from list.txt --ai-force
可选参数：
    --workers N    并发进程数（默认 4；每进程会各载一份 ~600MB 模型，32G 内存可开 4~6）
    --ai-force     无条件用 AI 模型重打时间轴（默认只在时间轴可疑时打）
    --no-online    不做在线补词 / 补封面（纯离线打轴）
    --report PATH  把每首结果写成 JSON（默认 <目录>\\_ai_batch_report.json）
"""
import argparse
import json
import os
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

EXT = {'.mp3', '.flac', '.m4a', '.ogg', '.wav', '.ape', '.wma', '.opus', '.aac'}


def _real_line_count(lyric, title, artist):
    try:
        import spw_align
        ent = spw_align.parse_entries(lyric or '')
        return sum(1 for e in ent if e.get('kind') == 'line' and (e.get('text') or '').strip()
                   and not spw_align.is_credit_line(e.get('text'), title or '', artist or ''))
    except Exception:
        return 1 if (lyric or '').strip() else 0


def process_one(path, opt):
    """处理单曲，返回 {'path','actions',...}；不抛异常。"""
    import tags
    import lyric_norm
    import app
    res = {'path': path, 'actions': [], 'error': ''}
    t0 = time.time()
    try:
        rep = tags.inspect_track(path)
        if rep.get('error'):
            res['error'] = str(rep.get('error'))[:200]
            res['actions'].append('read_error')
            return res
        title, artist = rep.get('title', ''), rep.get('artist', '')
        dur = rep.get('duration') or 0
        lyric = rep.get('lyric') or ''
        instrumental = lyric_norm.is_instrumental(lyric)
        real = _real_line_count(lyric, title, artist)
        has_cover = bool(rep.get('has_cover'))
        audio = fmt = None
        dirty = False

        # ---- 1. 在线补词 / 补封面 ----
        need_lyric = (not instrumental) and ((not lyric.strip()) or real < 2)
        need_cover = not has_cover
        if (need_lyric or need_cover) and not opt.get('no_online'):
            import backup
            fetched = backup.PROVIDER.fetch(title, artist, want_lyric=need_lyric,
                                            want_cover=need_cover, need_timeline=False,
                                            duration=dur)
            if need_lyric and fetched.get('lyric'):
                lyric = fetched['lyric']
                real = _real_line_count(lyric, title, artist)
                if real >= 2:
                    audio, fmt = tags._open_audio(path)
                    tags.write_lyric(audio, fmt, lyric)
                    dirty = True
                    res['actions'].append('lyric_online:' + str(fetched.get('source') or ''))
                else:
                    res['actions'].append('lyric_online_unusable')
            elif need_lyric:
                res['actions'].append('lyric_not_found')
            if need_cover:
                if fetched.get('cover_bytes'):
                    if audio is None:
                        audio, fmt = tags._open_audio(path)
                    if tags.write_cover(audio, fmt, fetched['cover_bytes'], fetched.get('cover_mime') or ''):
                        has_cover = True
                        dirty = True
                        res['actions'].append('cover_online')
                    else:
                        res['actions'].append('cover_unsupported')
                else:
                    res['actions'].append('cover_not_found')

        # ---- 2. 时间轴可疑 / 强制 → 离线 AI 打轴 ----
        suspect = (not instrumental) and real >= 2 and app._timeline_suspect(lyric, dur, title, artist)
        if (suspect or opt.get('ai_force')) and real >= 2 and not opt.get('no_ai'):
            import spw_align
            out = spw_align.align_lyric(lyric, path, title=title, artist=artist)
            info = out.get('info') or {}
            res['ai'] = {k: info.get(k) for k in ('ok', 'mode', 'lines', 'aligned', 'shift_median',
                                                  'shift_max', 'elapsed', 'reason')}
            if info.get('ok') and out.get('lyric'):
                if audio is None:
                    audio, fmt = tags._open_audio(path)
                tags.write_lyric(audio, fmt, out['lyric'])
                dirty = True
                res['actions'].append('ai_aligned')
            else:
                res['actions'].append('ai_skipped:' + str(info.get('reason') or '')[:40])

        if dirty and audio is not None:
            audio.save()
        # ---- 3. 复检 ----
        rep2 = tags.inspect_track(path)
        ly2 = rep2.get('lyric') or ''
        res['issues'] = rep2.get('issues') or []
        res['has_ts'] = bool(rep2.get('has_timestamp'))
        res['suspect_after'] = bool(not lyric_norm.is_instrumental(ly2)
                                    and app._timeline_suspect(ly2, rep2.get('duration') or 0,
                                                              rep2.get('title', ''), rep2.get('artist', '')))
    except Exception:
        res['error'] = traceback.format_exc(limit=3)[-400:]
        res['actions'].append('failed')
    res['elapsed'] = round(time.time() - t0, 1)
    return res


def _worker(args):
    path, opt = args
    return process_one(path, opt)


def main():
    ap = argparse.ArgumentParser(description='音乐标签优选 · 自动处理目录中的歌词/封面/时间轴')
    ap.add_argument('folders', nargs='*', help='歌曲目录')
    ap.add_argument('--workers', type=int, default=4)
    ap.add_argument('--ai-force', action='store_true')
    ap.add_argument('--no-online', action='store_true')
    ap.add_argument('--no-ai', action='store_true')
    ap.add_argument('--files-from', default='')
    ap.add_argument('--report', default='')
    a = ap.parse_args()

    files = []
    for f in a.folders:
        f = os.path.abspath(f)
        if os.path.isdir(f):
            files += [os.path.join(f, n) for n in sorted(os.listdir(f))
                      if os.path.splitext(n)[1].lower() in EXT and not n.startswith('~$')]
        elif os.path.isfile(f):
            files.append(f)
    if a.files_from and os.path.isfile(a.files_from):
        for ln in open(a.files_from, encoding='utf-8'):
            ln = ln.strip()
            if ln and os.path.isfile(ln):
                files.append(ln)
    files = list(dict.fromkeys(files))
    if not files:
        print('没有可处理的歌曲文件')
        return 1
    opt = {'ai_force': a.ai_force, 'no_online': a.no_online, 'no_ai': a.no_ai}
    print('待处理 %d 首 | workers=%d ai_force=%s' % (len(files), a.workers, a.ai_force), flush=True)
    t0 = time.time()
    results = []
    with ProcessPoolExecutor(max_workers=max(1, a.workers)) as pool:
        futs = [pool.submit(_worker, (p, opt)) for p in files]
        for k, fut in enumerate(as_completed(futs), 1):
            try:
                r = fut.result()
            except Exception as exc:  # noqa: BLE001
                r = {'path': '', 'actions': ['failed'], 'error': str(exc)}
            results.append(r)
            acts = ','.join(r.get('actions') or [])
            print('[%d/%d] %s  %s  %s' % (k, len(files), os.path.basename(r.get('path', '')), acts or 'ok',
                                         (r.get('error') or '')[:80]), flush=True)
    changed = [r for r in results if set(r.get('actions') or []) & {'ai_aligned', 'cover_online'} or
               any(x.startswith('lyric_online:') for x in (r.get('actions') or []))]
    left = [r for r in results if r.get('suspect_after') or (r.get('issues') and set(r['issues']) - {'instrumental'})]
    summary = {'total': len(results), 'changed': len(changed), 'remaining_suspect_or_issue': len(left),
               'elapsed': round(time.time() - t0, 1)}
    print('完成：%s' % json.dumps(summary, ensure_ascii=False))
    for r in left:
        print('  待复核:', os.path.basename(r['path']), r.get('actions'), r.get('issues'),
              'suspect' if r.get('suspect_after') else '')
    if a.report:
        json.dump({'summary': summary, 'results': results}, open(a.report, 'w', encoding='utf-8'),
                  ensure_ascii=False, indent=1)
        print('报告：%s' % a.report)
    return 0


if __name__ == '__main__':
    sys.exit(main())