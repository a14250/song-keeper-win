# -*- coding: utf-8 -*-
"""安卓嵌入式入口：由 Chaquopy 拉起本地 Flask，WebView 访问 127.0.0.1:<port>/。

后端逻辑与桌面版 song-keeper 一致（去重 + 歌词封面修复 + 在线兜底）。
musicdl 在 backup.py 内惰性导入，音源模块未就绪不会阻断本地服务启动。
"""
import os
import threading

from app import app

_server = {}


def start_server(download_dir=None):
    """由 Kotlin 侧调用：后台线程启动本地 Flask，返回监听端口。"""
    if download_dir:
        os.makedirs(download_dir, exist_ok=True)
        # 任务快照落盘目录（安卓私有目录，可持久化），供重启后回溯、续跑。
        os.environ['SK_TASK_DIR'] = download_dir
        # 音频采样对齐的解码缓存（8kHz wav）：放应用私有目录，避免 /tmp 不可写。
        # downloadDir = <filesDir>/downloads，取上级即 filesDir。
        os.environ['SK_CACHE_DIR'] = os.path.join(
            os.path.dirname(os.path.abspath(download_dir)) or download_dir, 'cache')

    from app import app, _load_tasks
    _load_tasks()

    from werkzeug.serving import make_server
    srv = make_server('127.0.0.1', 0, app, threaded=True)
    port = srv.server_port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _server['srv'] = srv
    return port


if __name__ == '__main__':
    port = start_server()
    print(f'embedded server on 127.0.0.1:{port}')
    threading.Event().wait()
