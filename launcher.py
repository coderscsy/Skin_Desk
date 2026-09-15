"""Portable/source launcher. --check never starts the server or accesses accounts."""
import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parent
URL = "http://127.0.0.1:8777"
FILES = ("app.py", "steam_session.py", "index.html", "recommendations.html",
         "market_sources.py", "market_recommendations.py", "buff_access.py")


def ready():
    if sys.version_info < (3, 10):
        raise RuntimeError("需要Python 3.10或更高版本，请改用包含运行环境的免安装包。")
    missing = [name for name in FILES if not (ROOT / name).is_file()]
    if missing:
        raise RuntimeError("程序文件不完整，请全部解压。缺少：" + "、".join(missing))
    return all(importlib.util.find_spec(name) is not None for name in ("flask", "requests", "sqlite3"))


def prepare_source():
    if (ROOT / "runtime" / "python.exe").exists():
        raise RuntimeError("包内运行环境不完整，请重新下载并全部解压，不要单独移动启动文件。")
    target = ROOT / ".venv" / "Scripts" / "python.exe"
    if not target.exists():
        print("首次启动源码版：正在准备运行环境，请保持网络连接。", flush=True)
        subprocess.run([sys.executable, "-m", "venv", str(ROOT / ".venv")], check=True)
    subprocess.run([str(target), "-m", "pip", "install", "--disable-pip-version-check",
                    "--retries", "1", "--timeout", "20", "-r", str(ROOT / "requirements.txt")],
                   check=True)
    return subprocess.call([str(target), "-X", "utf8", str(ROOT / "launcher.py")], cwd=ROOT)


def existing_server():
    try:
        with socket.create_connection(("127.0.0.1", 8777), timeout=1):
            pass
    except OSError:
        return False
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(URL + "/", timeout=2) as response:
            page = response.read(262144)
        if b"Skin Desk" in page or b"SkinDesk" in page:
            return True
    except (OSError, urllib.error.URLError):
        pass
    raise RuntimeError("8777端口已被占用，请关闭旧倒货台窗口或占用端口的程序；不会自动结束其他进程。")


def open_when_ready(process):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(30):
        if process.poll() is not None:
            return
        try:
            with opener.open(URL + "/", timeout=1) as response:
                if response.status == 200:
                    webbrowser.open(URL + "/?launcher=1")
                    return
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(1)
    print("浏览器未自动打开时，请手动访问 " + URL, flush=True)


def main():
    check_only = "--check" in sys.argv[1:]
    if not ready():
        if check_only:
            raise RuntimeError("缺少Flask、requests或SQLite；离线检查不会安装依赖。")
        return prepare_source()
    if check_only:
        import flask
        import requests
        import sqlite3
        print("LAUNCHER_CHECK=PASS")
        print("SOURCE_FILES=PASS")
        print("DEPENDENCY_IMPORTS=PASS")
        print("NO_SERVER_NO_BROWSER_NO_ACCOUNT_REQUESTS=PASS")
        return 0
    if existing_server():
        print("倒货台已经运行，正在打开浏览器。")
        webbrowser.open(URL + "/?launcher=1")
        return 0
    env = os.environ.copy()
    if (ROOT / "runtime" / "python.exe").exists():
        env.setdefault("SKINDESK_DATA", str(ROOT / "data"))
    env.setdefault("SKINDESK_HOST", "127.0.0.1")
    data = Path(env.get("SKINDESK_DATA") or ROOT)
    data.mkdir(parents=True, exist_ok=True)
    print("Skin Desk 正在启动，请保持此窗口开启。", flush=True)
    print("访问地址：" + URL, flush=True)
    print("数据目录：" + str(data), flush=True)
    print("关闭窗口或按Ctrl+C会停止程序，定时上架也会停止。", flush=True)
    process = subprocess.Popen([sys.executable, "-X", "utf8", str(ROOT / "app.py")],
                               cwd=ROOT, env=env)
    threading.Thread(target=open_when_ready, args=(process,), daemon=True).start()
    try:
        return process.wait()
    except KeyboardInterrupt:
        return 0
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        print("启动失败：" + str(error), file=sys.stderr)
        raise SystemExit(1)
