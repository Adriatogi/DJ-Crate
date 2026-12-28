"""Entry point: start the local server and open the app window.

    uv run python -m djcrate.main            # native window
    uv run python -m djcrate.main --browser  # dev: open in your browser instead
    uv run python -m djcrate.main --fresh-start   # pretend it's a brand-new install (throwaway data)
    uv run python -m djcrate.main --fake-update 9.9.9   # pretend a new version is out
"""

import argparse
import logging
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

import httpx
import uvicorn

from . import APP_NAME, __version__, artists, backup, config, libraries, library, rekordbox, updates
from .api import app, auto_filler, clean_checker, downloads, edits_watcher, hooks, search_ahead
from .config import get_port, setup_logging
from .state import state

log = logging.getLogger("djcrate.main")


def probe_existing(port: int) -> bool:
    """Is DJ Crate already running on this port? If so, bring it forward."""
    try:
        r = httpx.get(f"http://127.0.0.1:{port}/api/ping", timeout=1.5)
        if r.status_code == 200 and r.json().get("app") == "djcrate":
            httpx.post(f"http://127.0.0.1:{port}/api/focus", timeout=1.5)
            return True
    except (httpx.HTTPError, ValueError):
        pass
    return False


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        # Same option the server uses: a port still cooling down from the last
        # run (TIME_WAIT) is fine to reuse; only a live listener counts as taken.
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def free_port_near(port: int, tries: int = 50) -> int | None:
    """The first free port after `port` (for the "port in use" screen)."""
    for p in range(port + 1, min(port + 1 + tries, 65536)):
        if port_free(p):
            return p
    return None


class PortFixApi:
    """The one button on the "port in use" screen: save another port and start again."""

    def use_port(self, port):
        port = int(port)
        if not 1024 <= port <= 65535:
            return False
        config.update_config(port=port)
        log.info("Port in use; switching to %d and restarting", port)
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])


def backup_loop():
    while True:
        try:
            backup.daily_backup(state)
        except Exception:
            log.exception("Daily backup failed")
        time.sleep(3600)


def on_library_opened():
    if state.read_only:
        return   # the Mac that has it open does all of this; read-only never writes
    try:
        library.rescan(state)
    except Exception:
        log.exception("Startup missing-file scan failed")
    try:
        backup.daily_backup(state)
    except Exception:
        log.exception("Daily backup failed")
    try:
        rekordbox.check_once(state)
    except Exception:
        log.exception("Rekordbox check failed")
    # Libraries from before AIFF/WAV support: note each file's format (reads headers only).
    threading.Thread(target=lambda: library.fill_formats(state), name="formats", daemon=True).start()
    # Libraries from before artists existed: link their songs to artists (see artists.py).
    threading.Thread(target=lambda: artists.backfill(state), name="artists", daemon=True).start()
    downloads.wake()


class JsApi:
    """Native bits the web UI can't do itself (exposed as window.pywebview.api)."""

    def __init__(self):
        self.window = None

    def _dialog(self, kind, file_types=()):
        import webview
        result = self.window.create_file_dialog(kind, directory=str(state.library or Path.home()), file_types=file_types)
        if not result:
            return None
        return result[0] if isinstance(result, (list, tuple)) else result

    def pick_folder(self):
        import webview
        return self._dialog(webview.FileDialog.FOLDER)

    def pick_file(self, kind="mp3"):
        import webview
        types = {"mp3": ("MP3 files (*.mp3)",), "audio": ("Audio files (*.mp3;*.aiff;*.aif;*.wav)",), "zip": ("DJ Crate export (*.zip)",), "xml": ("Rekordbox XML (*.xml)",), "djcrate": ("DJ Crate file (*.djcrate)",)}.get(kind, ())
        return self._dialog(webview.FileDialog.OPEN, types)

    def restart(self):
        log.info("Restarting")
        downloads.stop()
        state.release_lock()
        # Same interpreter, same arguments (the app's launcher settings carry over in the environment).
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])


def watch_file_drops(window):
    """Files dragged in from Finder: the page only learns their names, so the window (which knows the
    full paths) hands them over to the page, which knows where they were dropped (see importers.js)."""
    import json

    from webview.dom import DOMEventHandler

    def on_drop(event):
        files = (event.get("dataTransfer") or {}).get("files") or []
        paths = [f["pywebviewFullPath"] for f in files if f.get("pywebviewFullPath")]
        if paths:
            window.evaluate_js(f"window.djcFilesDropped && window.djcFilesDropped({json.dumps(paths)})")

    def on_loaded():
        try:
            window.dom.document.events.drop += DOMEventHandler(on_drop, prevent_default=True)
        except Exception:
            log.exception("Couldn't watch for files dragged in (adding files still works from + Add track)")

    window.events.loaded += on_loaded


def open_files_from_finder(window):
    """Double-clicking a .djcrate file in Finder (or "Open With → DJ Crate"): macOS asks the app to open it.
    pywebview's app delegate doesn't handle that, so this adds application:openFiles: to it. Files that
    arrive before the page has loaded wait for it."""
    import json
    pending, ready = [], {"page": False}

    def hand_over(paths):
        # Off the main thread: macOS calls us on it, and evaluate_js waits for the main thread (it would freeze).
        import threading
        threading.Thread(target=lambda: window.evaluate_js(f"window.djcOpenFiles && window.djcOpenFiles({json.dumps(paths)})"),
                         daemon=True).start()

    def on_files(paths):
        paths = [p for p in paths if p.lower().endswith(".djcrate")]
        if not paths:
            return
        if ready["page"]:
            hand_over(paths)
        else:
            pending.extend(paths)

    def on_loaded():
        ready["page"] = True
        if pending:
            hand_over(list(pending))
            pending.clear()

    window.events.loaded += on_loaded
    try:
        import objc
        from webview.platforms import cocoa

        def application_openFiles_(self, app, filenames):
            on_files([str(f) for f in filenames])
            app.replyToOpenOrPrint_(0)   # NSApplicationDelegateReplySuccess

        objc.classAddMethods(cocoa.BrowserView.AppDelegate, [
            objc.selector(application_openFiles_, selector=b"application:openFiles:", signature=b"v@:@@")])
    except Exception:
        log.exception("Couldn't take files opened from Finder (drag them onto the window instead)")


def macos_branding():
    """Show "DJ Crate" + our icon in the Dock/menu bar instead of "Python"."""
    try:
        from AppKit import NSApplication, NSImage
        from Foundation import NSBundle, NSProcessInfo
        info = NSBundle.mainBundle().infoDictionary()
        info["CFBundleName"] = APP_NAME
        info["CFBundleDisplayName"] = APP_NAME
        NSProcessInfo.processInfo().setProcessName_(APP_NAME)
        icon = Path(__file__).parent / "web" / "icon.png"
        if config.BUNDLED and (config.BUNDLE_DIR / "Contents" / "Resources" / "AppIcon.icns").exists():
            icon = config.BUNDLE_DIR / "Contents" / "Resources" / "AppIcon.icns"
        if icon.exists():
            NSApplication.sharedApplication().setApplicationIconImage_(NSImage.alloc().initWithContentsOfFile_(str(icon)))
    except Exception:
        log.exception("Couldn't set app name/icon (cosmetic only)")


def fresh_start():
    """Restart this process as if DJ Crate had just been installed: settings, logs and new libraries
    go to a new temp folder (Keychain logins are per library, so a new library starts logged out)."""
    import tempfile
    root = Path(tempfile.mkdtemp(prefix="djcrate-fresh-"))
    env = {**os.environ, "DJCRATE_FRESH": str(root), "DJCRATE_APP_SUPPORT": str(root / "Application Support"),
           "DJCRATE_LOG_DIR": str(root / "Logs"), "DJCRATE_LIBRARIES_DIR": str(root / "Libraries")}
    print(f"Fresh start: everything for this run lives in {root}\n(delete it when you're done; nothing else is touched)", flush=True)
    os.execve(sys.executable, [sys.executable, *sys.orig_argv[1:]], env)


ERROR_PAGE = """<!doctype html><meta charset=utf-8>
<body style="background:#121214;color:#eee;font:15px -apple-system,sans-serif;padding:40px">
<h2 style="color:#ff6b6b">DJ Crate can't start</h2><p>{message}</p>{action}</body>"""

PORT_BUTTON = """<p><button onclick="this.disabled=true;this.textContent='Starting…';pywebview.api.use_port({port})"
style="font:inherit;font-weight:600;padding:8px 16px;border:0;border-radius:6px;background:#7c5cff;color:#121214;cursor:pointer">
Use port {port}</button></p>
<p style="color:#9a9aa6;font-size:13px">If you use Spotify, also add <code>http://127.0.0.1:{port}/callback</code> as a
Redirect URI in your Spotify app (developer.spotify.com/dashboard). You can change the port later in Settings.</p>"""


def main():
    parser = argparse.ArgumentParser(prog="djcrate")
    parser.add_argument("--browser", action="store_true", help="open in the default browser instead of a window")
    parser.add_argument("--headless", action="store_true", help="only run the server (no window, no browser), for tests")
    parser.add_argument("--fresh-start", action="store_true",
                        help="pretend this is a brand-new install: throwaway settings and libraries in a temp folder "
                             "(your real libraries, settings and logins are untouched)")
    parser.add_argument("--fake-update", metavar="VERSION",
                        help="pretend DJ Crate VERSION is out (to see the update banner without a real release)")
    args = parser.parse_args()
    if args.fake_update:
        os.environ["DJCRATE_FAKE_UPDATE"] = args.fake_update
    if args.fresh_start and not os.environ.get("DJCRATE_FRESH"):
        fresh_start()

    setup_logging()
    if config.BUNDLED:
        # The bundled Python can't see the macOS certificate store; use certifi's (yt-dlp inherits it).
        import certifi
        os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    port = get_port()
    log.info("Starting %s %s on port %d (%s)", APP_NAME, __version__, port,
             f"app at {config.BUNDLE_DIR}" if config.BUNDLED else "source checkout")

    if os.environ.get("DJCRATE_FRESH") and probe_existing(port):
        print(f"DJ Crate is already running on port {port}. Quit it first: the fresh start uses the same port "
              "so Spotify login works.")
        sys.exit(1)
    if probe_existing(port):
        log.info("Already running; focused the existing window")
        if args.headless:
            sys.exit(1)
        if args.browser:
            webbrowser.open(f"http://127.0.0.1:{port}/")
        return
    if not port_free(port):
        other = free_port_near(port)
        log.error("Port %d in use (free: %s)", port, other)
        if args.browser or args.headless:
            print(f"Port {port} is in use by another app. Quit that app, or set a different \"port\" in "
                  f"{config.CONFIG_PATH}" + (f" (e.g. {other})" if other else "") + ".")
            sys.exit(1)
        message = (f"Port {port} is in use by another app. Quit that app and open DJ Crate again"
                   + (", or start DJ Crate on another port:" if other else "."))
        import webview
        webview.create_window(APP_NAME, html=ERROR_PAGE.format(message=message, action=PORT_BUTTON.format(port=other) if other else ""),
                              width=640, height=360, js_api=PortFixApi())
        webview.start()
        sys.exit(1)

    state.on_opened.append(on_library_opened)
    # Several people can share DJ Crate: by default it asks which library to
    # open (with "Don't ask again" to always open the last one).
    last = libraries.last_library()
    if last and not libraries.ask_on_launch():
        state.open(last)
    elif libraries.describe(None):
        state.status = "choose_library"
    downloads.start()
    search_ahead.start()
    clean_checker.start()
    auto_filler.start()
    edits_watcher.start()
    updates.start()
    threading.Thread(target=backup_loop, name="backups", daemon=True).start()
    threading.Thread(target=rekordbox.watch_loop, name="rekordbox", daemon=True).start()

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", log_config=None))
    server_thread = threading.Thread(target=server.run, name="server", daemon=True)
    server_thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    url = f"http://127.0.0.1:{port}/"

    try:
        if args.browser or args.headless:
            if args.browser:
                webbrowser.open(url)
            while server_thread.is_alive():
                server_thread.join(1)
        else:
            import webview
            macos_branding()
            api = JsApi()
            window = webview.create_window(
                APP_NAME, url, js_api=api, width=1440, height=900, min_size=(1000, 640),
                background_color="#121214", text_select=True,
            )
            api.window = window
            watch_file_drops(window)
            open_files_from_finder(window)

            def focus():
                window.restore()
                window.show()

            hooks["focus"] = focus
            webview.start()
    except KeyboardInterrupt:
        pass
    finally:
        log.info("Shutting down")
        downloads.stop()
        server.should_exit = True
        state.release_lock()


if __name__ == "__main__":
    main()
