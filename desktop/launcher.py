"""Lyceum 学园 · 桌面版启动器。

在一个空闲端口（只绑 127.0.0.1）的线程里起现有的 server.py，再用 pywebview 开原生窗口
（Windows 用 WebView2 / EdgeChromium，macOS 用 WKWebView）。关掉窗口，服务随之退出。

数据目录：LYCEUM_DATA 有值就用它；否则 Windows %APPDATA%\\Lyceum，macOS ~/Library/Application Support/Lyceum，
Linux ~/.local/share/lyceum。首次启动自动建库。模型设置存在数据目录的 config.json（只在本机）。

    python desktop/launcher.py                   # 开窗口
    python desktop/launcher.py --headless-check  # 不开窗口：起服务、把首页引用到的静态资源全部取一遍，验证离线可用
"""
import argparse
import errno
import json
import os
import re
import sys
import tempfile
import threading
import urllib.error
import urllib.request

FROZEN = getattr(sys, "frozen", False)
ROOT = getattr(sys, "_MEIPASS", None) if FROZEN else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lyceum import config as cfgmod  # noqa: E402
from lyceum import winchrome  # noqa: E402

TITLE = "Lyceum 学园"
from lyceum import __version__ as VERSION  # noqa: E402
# 允许的外部地址：只有中文网页字体（Google Fonts，非阻塞加载；离线时回退系统字体）
ALLOWED_EXTERNAL = ("https://fonts.googleapis.com", "https://fonts.gstatic.com")


def _redirect_std(data_dir, name="lyceum.log"):
    """打包成窗口程序后没有控制台，stdout/stderr 是 None，写日志会抛错；改写到数据目录的 lyceum.log。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        os.makedirs(data_dir, exist_ok=True)
        f = open(os.path.join(data_dir, name), "a", encoding="utf-8", buffering=1)
    except OSError:
        f = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = f
    if sys.stderr is None:
        sys.stderr = f


def prepare_data_dir(env=None):
    """确定数据目录并通过 LYCEUM_DATA 交给 server.py（server 在 import 时读取）。"""
    env = os.environ if env is None else env
    d = cfgmod.resolve_data_dir(env)
    os.makedirs(d, exist_ok=True)
    env["LYCEUM_DATA"] = d
    return d


def start_server():
    """import server（建库、读配置），在随机空闲端口起服务线程。返回 (srv, url, server 模块)。"""
    import importlib
    if "server" in sys.modules:  # 同一进程里第二次起（测试）：按新的 LYCEUM_DATA 重新加载
        server = importlib.reload(sys.modules["server"])
    else:
        server = importlib.import_module("server")  # 必须在 LYCEUM_DATA 设好之后
    srv = server.make_server("127.0.0.1", 0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, name="lyceum-http", daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}", server


# ---------------- 自检：不开窗口 ----------------
_REF = [
    re.compile(r'''(?:src|href)\s*=\s*["']([^"'#]+)["']'''),
    re.compile(r'''url\(\s*["']?([^"')]+)["']?\s*\)'''),
    re.compile(r'''(?:import|from)\s*\(?\s*["']([^"']+)["']'''),
    re.compile(r'''"imports"\s*:\s*\{([^}]*)\}'''),
]


def _get(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=10) as r:
        return r.status, r.headers.get("Content-Type", ""), r.read()


def _refs(text, base):
    out = []
    for i, rx in enumerate(_REF):
        for m in rx.finditer(text):
            v = m.group(1)
            if i == 3:  # importmap
                out += re.findall(r'"[^"]+"\s*:\s*"([^"]+)"', v)
                continue
            out.append(v)
    res = []
    for v in out:
        v = v.strip()
        if not v or v.startswith(("data:", "blob:", "#", "mailto:", "javascript:")) or "${" in v:
            continue
        if v.startswith(("http://", "https://", "//")):
            res.append(v)
        elif v.startswith("/"):
            res.append(v)
        elif re.match(r"^[\w./-]+\.(js|mjs|css|woff2?|ttf|png|svg|ico|webp|jpe?g)(\?[^\s]*)?$", v):
            v = v.split("?")[0]
            res.append(os.path.normpath(os.path.join(os.path.dirname(base), v)).replace("\\", "/"))
        # 其余（裸模块名 three、普通文字）略过
    return res


def headless_check(verbose=True):
    """在临时数据目录起服务，爬首页引用的全部本地资源。返回 (ok, 报告 dict)。"""
    tmp = tempfile.mkdtemp(prefix="lyceum-check-")
    os.environ["LYCEUM_DATA"] = tmp
    if sys.stdout is None or sys.stderr is None:  # 打包后的窗口程序：输出写到 LYCEUM_CHECK_LOG（CI 读它）
        log = os.environ.get("LYCEUM_CHECK_LOG")
        _redirect_std(os.path.dirname(log) if log else tmp, os.path.basename(log) if log else "lyceum.log")
    for k in cfgmod.ENV.values():
        os.environ.pop(k, None)  # 自检永远是离线演示模式，不碰真实模型
    srv, url, server = start_server()
    report = {"url": url, "data_dir": tmp, "fetched": [], "external": [], "errors": []}
    try:
        seen, queue = set(), ["/"]
        while queue:
            p = queue.pop(0)
            if p in seen:
                continue
            seen.add(p)
            try:
                st, ct, body = _get(url + p)
            except urllib.error.HTTPError as e:
                report["errors"].append(f"{p} → HTTP {e.code}")
                continue
            report["fetched"].append({"path": p, "type": ct.split(";")[0], "bytes": len(body)})
            if p.endswith((".js", ".mjs")) and "javascript" not in ct:
                report["errors"].append(f"{p} 的 Content-Type 是 {ct}，ES module 会被拒绝")
            if p == "/" or p.endswith((".html", ".css", ".js", ".mjs")):
                base = "/index.html" if p == "/" else p
                for r in _refs(body.decode("utf-8", "ignore"), base):
                    if r.startswith(("http", "//")):
                        if r not in report["external"]:
                            report["external"].append(r)
                    elif r not in seen:
                        queue.append(r)
        bad_ext = [e for e in report["external"]
                   if not e.startswith(ALLOWED_EXTERNAL) and "w3.org" not in e and not e.startswith("http://127.")]
        # three.js 里有一两处文档链接字符串，不是加载；只拦 html/css 里引用的外部资源
        bad_ext = [e for e in bad_ext if not re.search(r"threejs\.org|github\.com|mozilla\.org|khronos\.org", e)]
        if bad_ext:
            report["errors"].append("从网络加载的资源：" + ", ".join(bad_ext))
        for need in ("/js/settings.js", "/js/i18n.js", "/js/titlebar.js", "/css/settings.css", "/vendor/three.module.min.js", "/vendor/katex/katex.min.js", "/vendor/fonts/fonts.css",
                     "/vendor/fonts/noto-serif-sc.css", "/vendor/fonts/NotoSerifSC-500-common.woff2",
                     "/vendor/fonts/NotoSerifSC-600-common.woff2", "/js/app.js", "/css/app.css"):
            if need not in seen:
                report["errors"].append(f"首页没有引用到 {need}")
        st, _, body = _get(url + "/api/profile")
        prof = json.loads(body)
        if prof.get("llm"):
            report["errors"].append("自检应处于离线演示模式")
        st, _, body = _get(url + "/api/settings")
        s = json.loads(body)
        if s.get("mode") != "offline" or "api_key" in s or not s.get("presets") or "ui" not in s:
            report["errors"].append("/api/settings 返回不对")
        st, ct, body = _get(url + "/api/backup")
        if "zip" not in ct or not body.startswith(b"PK"):
            report["errors"].append("/api/backup 导出不对")
        if not os.path.isfile(os.path.join(tmp, "lyceum.db")):
            report["errors"].append("没有自动建库")
    finally:
        srv.shutdown()
        server.db.conn.close()
    ok = not report["errors"]
    if verbose:
        total = sum(f["bytes"] for f in report["fetched"])
        print(f"[headless-check] {url}  资源 {len(report['fetched'])} 个，共 {total / 1024:.0f} KB")
        for f in report["fetched"]:
            print(f"  200  {f['type']:<22} {f['bytes']:>9}  {f['path']}")
        print("  外部引用（允许，非阻塞）：", report["external"] or "无")
        print("[headless-check]", "OK" if ok else "失败：\n  " + "\n  ".join(report["errors"]))
    return ok, report


# ---------------- 冒烟：真开一次窗口（CI 用） ----------------
def smoke_window(timeout=90):
    """临时数据目录、离线模式，开一次真窗口，等页面跑起来（#modelTag 有字）就关。验证 pywebview / WebView2 能用。"""
    import time
    tmp = tempfile.mkdtemp(prefix="lyceum-smoke-")
    os.environ["LYCEUM_DATA"] = tmp
    for k in cfgmod.ENV.values():
        os.environ.pop(k, None)
    log = os.environ.get("LYCEUM_CHECK_LOG")
    if sys.stdout is None or sys.stderr is None:
        _redirect_std(os.path.dirname(log) if log else tmp, os.path.basename(log) if log else "lyceum.log")
    threading.Thread(target=lambda: (time.sleep(timeout + 30), os._exit(3)), daemon=True).start()  # 看门狗
    import webview
    srv, url, server = start_server()
    result = {}
    custom = winchrome.use_custom_frame()
    api = winchrome.WinChrome(TITLE)
    win = webview.create_window(TITLE, winchrome.frame_url(url, custom), width=1280, height=800, min_size=(1200, 760),
                                frameless=custom, easy_drag=False, js_api=api)
    api.bind(win)

    def probe():
        try:
            win.events.loaded.wait(timeout)
            for _ in range(int(timeout * 2)):
                tag = win.evaluate_js("(document.querySelector('#modelTag')||{}).textContent || ''")
                if tag:
                    result["modelTag"] = tag
                    break
                time.sleep(0.5)
            result["title"] = win.evaluate_js("document.title")
            result["three"] = win.evaluate_js("!!document.querySelector('canvas')")
            result["frameless"] = custom
            if custom:  # 无边框：自绘标题栏要显示出来，js_api 要能调到窗口控制
                result["titlebar"] = win.evaluate_js("!!document.querySelector('.titlebar') && "
                                                     "getComputedStyle(document.querySelector('.titlebar')).display !== 'none'")
                result["js_api"] = win.evaluate_js("!!(window.pywebview && window.pywebview.api && window.pywebview.api.is_max)")
        except Exception as e:  # noqa: BLE001
            result["error"] = repr(e)
        finally:
            win.destroy()

    webview.start(probe, gui="edgechromium" if sys.platform.startswith("win") else None)
    srv.shutdown()
    ok = bool(result.get("modelTag")) and (not result.get("frameless") or bool(result.get("titlebar")))
    print("[smoke-window]", "OK" if ok else "失败", json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if ok else 1


# ---------------- 开窗口 ----------------
def _claim_window(file):
    """第 0 字节作锁，后面是唤醒用的 PID。文件常驻，进程退出（包括崩溃）自动解锁。"""
    try:
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise
        file.seek(1)
        pid = file.read(16).strip()
        if pid.isdigit():
            winchrome.activate(TITLE, int(pid))
        return False
    file.seek(1)
    file.write(str(os.getpid()).encode("ascii").ljust(16))
    return True


def run_window():
    data_dir = prepare_data_dir()
    _redirect_std(data_dir)
    # 先占用数据目录，再导入 server（导入会打开数据库）和 webview。
    fd = os.open(os.path.join(data_dir, ".lyceum-window.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+b", buffering=0) as file:
        if _claim_window(file):
            _open_window(data_dir)


def _open_window(data_dir):
    import webview  # pywebview

    try:
        webview.settings["ALLOW_DOWNLOADS"] = True  # 设置 · 导出备份
    except Exception:
        pass
    srv, url, server = start_server()
    print(f"{TITLE} {VERSION} → {url} · 数据 {data_dir} · {server.mode_line()}", flush=True)
    custom = winchrome.use_custom_frame()  # Windows：无边框 + 页面自绘标题栏；LYCEUM_FRAME=native 退回系统标题栏
    api = winchrome.WinChrome(TITLE)
    win = webview.create_window(TITLE, winchrome.frame_url(url, custom), width=1440, height=900, min_size=(1200, 760),
                                resizable=True, background_color="#F5F3EE", text_select=True,
                                frameless=custom, easy_drag=False, js_api=api)
    api.bind(win)
    gui = "edgechromium" if sys.platform.startswith("win") else None
    try:
        webview.start(gui=gui, debug=False)
    finally:  # 窗口关了：停服务、关库
        srv.shutdown()
        try:
            server.db.conn.close()
        except Exception:
            pass


def _utf8_console():
    """Windows 控制台默认 cp1252 / GBK，打印中文会抛 UnicodeEncodeError：统一改成 UTF-8（替换不可编码字符）。"""
    for st in (sys.stdout, sys.stderr):
        if st is not None and hasattr(st, "reconfigure"):
            try:
                st.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv=None):
    _utf8_console()
    ap = argparse.ArgumentParser(description=TITLE)
    ap.add_argument("--headless-check", action="store_true", help="不开窗口，验证服务和静态资源")
    ap.add_argument("--smoke-window", action="store_true", help="开一次真窗口，页面跑起来就关（CI 冒烟）")
    ap.add_argument("--version", action="store_true")
    a = ap.parse_args(argv)
    if a.version:
        print(VERSION)
        return 0
    if a.headless_check:
        ok, _ = headless_check()
        return 0 if ok else 1
    if a.smoke_window:
        return smoke_window()
    run_window()
    return 0


if __name__ == "__main__":
    sys.exit(main())
