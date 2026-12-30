"""Unit tests for tests/_browser_helpers.py."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time

from tests._browser_helpers import find_chromium, launch_chromium, stop_chromium


def _make_exec(path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_find_chromium_prefers_highest_playwright_revision_over_path(tmp_path, monkeypatch):
    pw_root = tmp_path / "ms-playwright"
    old_bin = pw_root / "chromium-999" / "chrome-linux64" / "chrome"
    new_bin = pw_root / "chromium-1259" / "chrome-linux64" / "chrome"
    _make_exec(old_bin)
    _make_exec(new_bin)

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(pw_root))
    monkeypatch.setattr("tests._browser_helpers.shutil.which", lambda _: "/usr/bin/google-chrome")

    assert find_chromium() == str(new_bin)


def test_launch_and_stop_chromium_isolates_xdg_and_reaps_process_group(tmp_path):
    child_pid_file = tmp_path / "child.pid"
    xdg_dump_file = tmp_path / "xdg.txt"
    fake_chrome = tmp_path / "fake-chrome.sh"
    fake_chrome.write_text(
        f"""#!{sys.executable}
import os, pathlib, subprocess, time
pathlib.Path({str(xdg_dump_file)!r}).write_text(
    os.environ.get("XDG_CONFIG_HOME", "") + "\\n" + os.environ.get("XDG_CACHE_HOME", ""),
    encoding="utf-8",
)
child = subprocess.Popen([{sys.executable!r}, "-c", "import time; time.sleep(60)"])
pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
time.sleep(60)
""",
        encoding="utf-8",
    )
    fake_chrome.chmod(fake_chrome.stat().st_mode | stat.S_IXUSR)

    proc, _stderr_log = launch_chromium(str(fake_chrome), 0, tmp_path)
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not child_pid_file.is_file():
            time.sleep(0.05)
        assert child_pid_file.is_file(), "fake browser did not spawn child process"
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())

        # Verify own session / process group and isolated XDG dirs
        assert os.getpgid(proc.pid) == proc.pid
        assert os.getpgid(child_pid) == proc.pid
        xdg_lines = xdg_dump_file.read_text(encoding="utf-8").splitlines()
        assert xdg_lines == [str(tmp_path / "xdg_config"), str(tmp_path / "xdg_cache")]
    finally:
        stop_chromium(proc)

    assert proc.poll() is not None
    # Confirm grandchild in the same process group is gone (or a reaped/unreaped zombie)
    def _is_running(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        status_path = f"/proc/{pid}/status"
        try:
            with open(status_path, encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("State:"):
                        return not line.split()[1].startswith(("Z", "X"))
        except OSError:
            return False
        return True

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and _is_running(child_pid):
        time.sleep(0.05)
    assert not _is_running(child_pid), f"Child process {child_pid} leaked after stop_chromium"
