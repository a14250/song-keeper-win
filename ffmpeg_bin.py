# -*- coding: utf-8 -*-
"""定位 ffmpeg 并执行 8k/16k 单声道解码。

Windows 冻结版（PyInstaller）不带系统 PATH 上的 ffmpeg，所以打包时把
ffmpeg.exe 放进 `_internal/bin/`，运行时优先用随包的那一个；源码运行
或安卓端仍回退到 PATH 里的 ffmpeg。
"""
import os
import shutil
import subprocess
import sys

_found = []          # 缓存：[''] 表示已找过但没找到
CREATE_NO_WINDOW = 0x08000000


def _candidates():
    seen = []

    def add(p):
        if p and p not in seen:
            seen.append(p)

    here = os.path.dirname(os.path.abspath(__file__))
    bases = [here]
    exe_dir = ''
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        meipass = getattr(sys, '_MEIPASS', '') or ''
        bases = [meipass, exe_dir, here]
    for base in bases:
        for rel in (os.path.join('bin', 'ffmpeg.exe'), os.path.join('bin', 'ffmpeg'),
                    'ffmpeg.exe', 'ffmpeg'):
            add(os.path.join(base, rel))
    if os.name == 'nt':
        # 旧版安装目录/手工装过 ffmpeg 的常见位置
        for env in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
            root = os.environ.get(env) or ''
            if root:
                add(os.path.join(root, 'ffmpeg', 'bin', 'ffmpeg.exe'))
    return seen


def find():
    """返回可用的 ffmpeg 路径；找不到返回空串。结果会被缓存。"""
    if _found:
        return _found[0]
    hit = ''
    for c in _candidates():
        try:
            if os.path.isfile(c) and os.path.getsize(c) > 100000:
                hit = c
                break
        except OSError:
            continue
    if not hit:
        hit = shutil.which('ffmpeg') or ''
    _found.append(hit)
    return hit


def run_decode(src, dst, rate, timeout=180, min_bytes=1024):
    """用 ffmpeg 把任意音频解码为单声道 16bit WAV（rate Hz）。成功返回 True。"""
    exe = find()
    if not exe:
        return False
    cmd = [exe, '-nostdin', '-v', 'error', '-y', '-i', src, '-vn',
           '-ac', '1', '-ar', str(rate), '-f', 'wav', dst]
    kw = {}
    if os.name == 'nt':
        kw['creationflags'] = CREATE_NO_WINDOW
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout, **kw)
        return (proc.returncode == 0 and os.path.isfile(dst)
                and os.path.getsize(dst) > min_bytes)
    except (OSError, subprocess.SubprocessError):
        return False