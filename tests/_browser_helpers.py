"""Shared headless Chromium discovery, launch, and teardown helpers for browser tests.

Prefers Playwright's bundled Chromium over system ``google-chrome`` (which on
Flatpak hosts invokes ``flatpak run`` / ``zypak-helper``), isolates XDG config
and cache directories inside the test's temporary workspace so Crashpad works
even when ``$HOME/.config`` is read-only (e.g. inside an OS sandbox), and
launches Chrome in its own session so teardown closes via CDP ``Browser.close``
and reaps the entire process group with zero leaked children.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
import urllib.request
from collections.abc import Sequence
from pathlib import Path

_REV_RE = re.compile(r"chromium-(\d+)")


def _chromium_sort_key(path: Path) -> tuple[int, str]:
    match = _REV_RE.search(str(path))
    return (int(match.group(1)) if match else -1, str(path))


def find_chromium() -> str | None:
    """Return a Playwright Chromium executable if installed, else a system browser."""
    cache_roots: list[Path] = []
    env_browsers = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if env_browsers and env_browsers != "0":
        cache_roots.append(Path(env_browsers))
    home_cache = Path.home() / ".cache" / "ms-playwright"
    if home_cache not in cache_roots:
        cache_roots.append(home_cache)

    for root in cache_roots:
        if not root.is_dir():
            continue
        candidates = sorted(
            root.glob("chromium-*/chrome-linux*/chrome"),
            key=_chromium_sort_key,
            reverse=True,
        )
        for cand in candidates:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)

    for binary in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(binary)
        if found:
            return found
    return None


def launch_chromium(
    chrome_bin: str,
    debug_port: int,
    work_dir: Path,
    *,
    extra_args: Sequence[str] = (),
) -> tuple[subprocess.Popen, Path]:
    """Launch headless Chromium in its own process group with writable XDG dirs."""
    profile_dir = work_dir / "chrome_profile"
    xdg_config_dir = work_dir / "xdg_config"
    xdg_cache_dir = work_dir / "xdg_cache"
    profile_dir.mkdir(parents=True, exist_ok=True)
    xdg_config_dir.mkdir(parents=True, exist_ok=True)
    xdg_cache_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(xdg_config_dir)
    env["XDG_CACHE_HOME"] = str(xdg_cache_dir)

    stderr_log = work_dir / "chrome_stderr.log"
    cmd = [
        chrome_bin,
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        f"--remote-debugging-port={debug_port}",
        f"--user-data-dir={profile_dir}",
        *extra_args,
        "about:blank",
    ]
    with stderr_log.open("wb") as err_fh:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=err_fh,
            start_new_session=True,
        )
    return proc, stderr_log


def wait_for_cdp_page(
    debug_port: int,
    chrome_proc: subprocess.Popen,
    stderr_log: Path | None = None,
    timeout: float = 15.0,
) -> str:
    """Wait until Chromium exposes a page CDP WebSocket URL."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if chrome_proc.poll() is not None:
            err = ""
            if stderr_log is not None and stderr_log.is_file():
                err = stderr_log.read_text(encoding="utf-8", errors="replace")[-2000:]
            raise RuntimeError(
                f"Chromium exited early (code={chrome_proc.returncode}): {err}"
            )
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{debug_port}/json/list", timeout=1
            ) as resp:
                targets = json.loads(resp.read().decode("utf-8"))
            for target in targets:
                if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                    return str(target["webSocketDebuggerUrl"])
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("Timed out waiting for Chromium CDP target")


def _try_cdp_browser_close(page) -> None:
    """Send CDP Browser.close best-effort without blocking teardown."""
    ws = getattr(page, "_ws", None)
    if ws is not None:
        try:
            ws.send(json.dumps({"id": 999_999, "method": "Browser.close", "params": {}}))
            ws.recv(timeout=1.5)
        except Exception:
            pass


def _close_pipes(proc: subprocess.Popen) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def stop_chromium(chrome_proc: subprocess.Popen | None, page=None) -> None:
    """Gracefully close Chromium via CDP Browser.close, then reap its process group."""
    if page is not None:
        _try_cdp_browser_close(page)
        try:
            page.close()
        except Exception:
            pass

    if chrome_proc is None:
        return

    pgid = chrome_proc.pid
    if page is not None and chrome_proc.poll() is None:
        try:
            chrome_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass

    term_delivered = False
    try:
        os.killpg(pgid, signal.SIGTERM)
        term_delivered = True
    except (ProcessLookupError, PermissionError):
        if chrome_proc.poll() is None:
            try:
                chrome_proc.terminate()
            except OSError:
                pass

    if chrome_proc.poll() is None:
        try:
            chrome_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    elif term_delivered:
        # Give any lingering helper process in the group a brief beat to exit on SIGTERM.
        time.sleep(0.05)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        if chrome_proc.poll() is None:
            try:
                chrome_proc.kill()
            except OSError:
                pass

    if chrome_proc.poll() is None:
        try:
            chrome_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    _close_pipes(chrome_proc)


def stop_process(proc: subprocess.Popen | None) -> None:
    """Terminate and reap a child subprocess cleanly."""
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    _close_pipes(proc)
