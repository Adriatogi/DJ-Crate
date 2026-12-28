"""tools.py: the yt-dlp version check."""

import subprocess

from djcrate import tools


def test_failed_ytdlp_check_is_not_rerun_on_every_poll(monkeypatch):
    calls = []

    def broken(cmd, **k):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "broken")

    def works(cmd, **k):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "2026.11.01\n", "")

    monkeypatch.setattr(tools.subprocess, "run", broken)
    monkeypatch.setattr(tools, "_ytdlp_checked", False)
    monkeypatch.setattr(tools, "_ytdlp_version", None)
    assert tools.ytdlp_version() is None and tools.ytdlp_version() is None
    assert len(calls) == 1
    monkeypatch.setattr(tools.subprocess, "run", works)
    assert tools.ytdlp_version(refresh=True) == "2026.11.01" and len(calls) == 2   # Re-check runs it again
    assert tools.ytdlp_version() == "2026.11.01" and len(calls) == 2
