"""Launch the existing model in an isolated Microsoft Edge app window."""
import ctypes
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

import win32api
import win32event
import win32job


ROOT = Path(__file__).resolve().parent
WEB_PORT = 18888
API_PORT = 18900
WEB_URL = f"http://127.0.0.1:{WEB_PORT}"
API_URL = f"http://127.0.0.1:{API_PORT}"
OUTPUT = ROOT / "output"


def find_edge():
    for variable in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        directory = os.environ.get(variable)
        if directory:
            edge = Path(directory) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if edge.is_file():
                return edge
    raise RuntimeError("请先安装 Microsoft Edge。")


def open_edge(edge):
    subprocess.Popen([
        str(edge), f"--user-data-dir={OUTPUT / 'desktop-edge'}",
        "--disable-background-mode", "--no-first-run", f"--app={WEB_URL}",
    ], cwd=ROOT)


def show_exit_dialog(stopped):
    try:
        ctypes.windll.user32.MessageBoxW(
            None,
            f"本地测算服务正在运行。\n\n"
            f"关闭测算页面后，可再次双击程序打开窗口，或在浏览器访问 {WEB_URL}。\n\n"
            "测算完成后，点击「确定」或关闭本提示框，退出程序并停止服务。",
            "光储一体测算 · 运行中",
            0x40,
        )
    finally:
        stopped.set()


def wait_for_services(services):
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        for name, process, _ in services:
            if process.poll() is not None:
                raise RuntimeError(f"{name} 启动失败，请查看 output/{name}.log。")
        try:
            for _, _, url in services:
                with opener.open(url, timeout=1) as response:
                    if response.status != 200:
                        break
            else:
                return
        except (OSError, URLError):
            pass
        time.sleep(0.25)
    raise RuntimeError("本地服务启动超时，请查看 output 中的日志。")


def main():
    edge = find_edge()
    with socket.socket() as web_socket, socket.socket() as api_socket:
        for listener, port in ((web_socket, WEB_PORT), (api_socket, API_PORT)):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                listener.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(f"端口 {port} 已占用。请关闭正在运行的光储桌面版或本地网页版后重试。") from exc

    OUTPUT.mkdir(exist_ok=True)
    inherited = {
        "HOME", "USER", "LOGNAME", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL",
        "PATH", "SYSTEMROOT", "WINDIR", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
        "COMSPEC", "PATHEXT",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in inherited}
    env.update(
        API_MODE="A", API_HOST="127.0.0.1", API_PORT=str(API_PORT),
        API_URL=API_URL, API_PUBLIC_URL=API_URL,
        PYTHON_EXE=str(Path(sys.executable).with_name("python.exe")),
        FINANCE_ENGINE="python", LP_SOLVER="highs", DATA_DIR=str(ROOT / "data"),
        ARCHIVE_DIR=str(ROOT / ".archive"),
        WORKER_CONCURRENCY="1", HEAVY_CONCURRENCY="1", HIGHS_THREADS="2",
        RETAIN_OUTPUT_DAYS="365000", RETAIN_UPLOAD_DAYS="365000", RETAIN_DB_DAYS="365000",
        PYTHONUTF8="1", PYTHONNOUSERSITE="1", NO_PROXY="127.0.0.1,localhost",
        PYTHONPATH=str(ROOT / "desktop-deps"),
        STREAMLIT_BROWSER_GATHER_USAGE_STATS="false",
    )
    python = env["PYTHON_EXE"]
    commands = [
        ("desktop-api", [python, "run_api.py"], f"{API_URL}/health"),
        ("desktop-web", [python, "-m", "streamlit", "run", "app.py",
                         "--server.address", "127.0.0.1", "--server.port", str(WEB_PORT),
                         "--server.headless", "true"], f"{WEB_URL}/_stcore/health"),
    ]
    job = win32job.CreateJobObject(None, "")
    limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    limits["BasicLimitInformation"]["LimitFlags"] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
    services = []
    try:
        for name, command, url in commands:
            with (OUTPUT / f"{name}.log").open("wb") as log:
                process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log,
                                           stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                win32job.AssignProcessToJobObject(job, int(process._handle))
            except Exception:
                process.kill()
                process.wait()
                raise
            services.append((name, process, url))

        wait_for_services(services)
        open_edge(edge)
        # Edge may hand the window to another process and exit its launcher.
        # Keep the local services tied to our own exit control instead.
        stopped = threading.Event()
        threading.Thread(target=show_exit_dialog, args=(stopped,), daemon=True).start()
        while not stopped.wait(0.5):
            for name, process, _ in services:
                if process.poll() is not None:
                    raise RuntimeError(f"{name} 已退出，请查看 output/{name}.log。")
            time.sleep(0.5)
    finally:
        job.Close()
        for _, process, _ in services:
            process.wait()


if __name__ == "__main__":
    try:
        mutex = win32event.CreateMutex(None, False, "Local\\PVStorageDesktop18888")
        already_running = win32api.GetLastError() == 183
        try:
            if already_running:
                open_edge(find_edge())
            else:
                main()
        finally:
            mutex.Close()
    except Exception as error:
        ctypes.windll.user32.MessageBoxW(None, str(error), "光储一体测算", 0x10)
        sys.exit(1)
