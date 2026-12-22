"""Windows 桌面入口：起本地服务并自动打开浏览器。

冻结成 exe 后双击即用，关掉黑窗口就退出。
"""
import os
import socket
import sys
import threading
import time
import webbrowser

APP_NAME = 'MusicTagPicker'


def _base_dir() -> str:
    root = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
    path = os.path.join(root, APP_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def _port_busy(port: int) -> bool:
    """端口是否已被占用。

    Windows 上 SO_REUSEADDR 允许重复绑定同一端口（旧版程序在 5000 上听着，
    新版还能「绑上」5000，结果请求被旧进程接走），所以先真实连一下：
    能连上就说明有进程在听，必须换下一个端口。
    """
    for host in ('127.0.0.1', '::1'):
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return True
        except OSError:
            pass
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == 'nt':
            s.setsockopt(socket.SOL_SOCKET, getattr(socket, 'SO_EXCLUSIVEADDRUSE', -5), 1)
        s.bind(('127.0.0.1', port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def _free_port(preferred: int = 5000) -> int:
    for port in [preferred, 5001, 5002, 5050, 8080]:
        if not _port_busy(port):
            return port
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]
    finally:
        s.close()


def main():
    base = _base_dir()
    os.environ.setdefault('SK_TASK_DIR', os.path.join(base, 'tasks'))
    os.environ.setdefault('SK_CACHE_DIR', os.path.join(base, 'cache'))
    os.environ.setdefault('SK_WORKERS', '4')

    import app as backend

    port = _free_port()
    url = 'http://127.0.0.1:%d/' % port
    print('=' * 58)
    print(' 音乐标签优选 %s' % getattr(backend, 'APP_VERSION', ''))
    print(' 界面地址：%s' % url)
    print(' 并行线程：%s  缓存目录：%s' % (os.environ.get('SK_WORKERS'), base))
    print(' 关掉这个窗口即退出程序')
    print('=' * 58)
    threading.Thread(target=lambda: (time.sleep(1.2), webbrowser.open(url)), daemon=True).start()
    backend.app.run(host='127.0.0.1', port=port, debug=False, threaded=True)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
