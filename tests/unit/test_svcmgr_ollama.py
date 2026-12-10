"""Lock today's Ollama svcmgr results. Subprocess and service probes are mocked."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import svcmgr.linux as linux
import svcmgr.macos as macos
import svcmgr.proc as proc
import svcmgr.profiles.ollama as ollama_profile
import svcmgr.windows as windows


def _done(
    argv: list[str],
    code: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, code, stdout, stderr)


def _forbid_spawn(*_args: Any, **_kwargs: Any) -> None:
    raise AssertionError("spawn")


def _record_run(calls: list[list[str]]) -> Any:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("shell", False) is False
        calls.append(list(argv))
        return _done(list(argv))

    return run


class TestMacOS:
    def test_app_wins_over_brew_plist(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = tmp_path / "Ollama.app"
        app.mkdir()
        plist = tmp_path / "homebrew.mxcl.ollama.plist"
        plist.write_text("plist", encoding="utf-8")
        monkeypatch.setattr(ollama_profile, "_APP_BUNDLE", app)
        monkeypatch.setattr(ollama_profile, "_BREW_VARIANTS", [("homebrew.mxcl.ollama", plist)])
        calls: list[list[str]] = []
        monkeypatch.setattr(macos.subprocess, "run", _record_run(calls))

        assert macos.start_service() is True

        assert calls == [["open", "-a", "Ollama"]]

    def test_brew_prefers_homebrew_plist_then_legacy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "homebrew.mxcl.ollama.plist"
        legacy = tmp_path / "com.ollama.ollama.plist"
        home.write_text("home", encoding="utf-8")
        legacy.write_text("legacy", encoding="utf-8")
        monkeypatch.setattr(ollama_profile, "_APP_BUNDLE", tmp_path / "missing.app")
        monkeypatch.setattr(
            ollama_profile,
            "_BREW_VARIANTS",
            [("homebrew.mxcl.ollama", home), ("com.ollama.ollama", legacy)],
        )
        monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
        calls: list[list[str]] = []
        monkeypatch.setattr(macos.subprocess, "run", _record_run(calls))

        assert macos.start_service() is True
        assert macos.stop_service() is True

        assert calls[0] == ["launchctl", "bootstrap", "gui/501", str(home)]
        assert calls[1] == ["launchctl", "bootout", "gui/501/homebrew.mxcl.ollama"]

    def test_legacy_plist_is_used_when_it_is_the_only_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        legacy = tmp_path / "com.ollama.ollama.plist"
        legacy.write_text("legacy", encoding="utf-8")
        monkeypatch.setattr(ollama_profile, "_APP_BUNDLE", tmp_path / "missing.app")
        monkeypatch.setattr(
            ollama_profile,
            "_BREW_VARIANTS",
            [
                ("homebrew.mxcl.ollama", tmp_path / "absent.plist"),
                ("com.ollama.ollama", legacy),
            ],
        )
        monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
        calls: list[list[str]] = []
        monkeypatch.setattr(macos.subprocess, "run", _record_run(calls))

        assert macos.start_service() is True

        assert calls == [["launchctl", "bootstrap", "gui/501", str(legacy)]]

    def test_bootout_already_stopped_is_success(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plist = tmp_path / "homebrew.mxcl.ollama.plist"
        plist.write_text("plist", encoding="utf-8")
        monkeypatch.setattr(ollama_profile, "_APP_BUNDLE", tmp_path / "missing.app")
        monkeypatch.setattr(ollama_profile, "_BREW_VARIANTS", [("homebrew.mxcl.ollama", plist)])
        monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert kwargs.get("shell", False) is False
            return _done(list(argv), code=3, stderr="No such process")

        monkeypatch.setattr(macos.subprocess, "run", run)

        assert macos.stop_service() is True

    def test_missing_install_start_fails_and_stop_is_noop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ollama_profile, "_APP_BUNDLE", tmp_path / "missing.app")
        monkeypatch.setattr(
            ollama_profile,
            "_BREW_VARIANTS",
            [
                ("homebrew.mxcl.ollama", tmp_path / "a.plist"),
                ("com.ollama.ollama", tmp_path / "b.plist"),
            ],
        )

        def run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            raise AssertionError("subprocess should not run when Ollama is absent")

        monkeypatch.setattr(macos.subprocess, "run", run)

        assert macos.start_service() is False
        assert macos.stop_service() is True


class TestLinux:
    def test_user_unit_uses_systemctl_user_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert kwargs.get("shell", False) is False
            calls.append(list(argv))
            return _done(list(argv))

        monkeypatch.setattr(linux.subprocess, "run", run)
        monkeypatch.setattr(proc.subprocess, "Popen", _forbid_spawn)

        assert linux.start_service() is True
        assert linux.stop_service() is True

        assert ["systemctl", "--user", "start", "ollama.service"] in calls
        assert ["systemctl", "--user", "stop", "ollama.service"] in calls
        assert all(argv[0] != "systemctl" or argv[1] == "--user" for argv in calls)

    def test_no_unit_spawns_serve_and_stop_returns_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        binary = tmp_path / "ollama"
        binary.write_bytes(b"")
        calls: list[list[str]] = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert kwargs.get("shell", False) is False
            calls.append(list(argv))
            return _done(list(argv), code=1, stderr="No files found")

        popen_args: list[tuple[list[str], dict[str, Any]]] = []

        def popen(argv: list[str], **kwargs: Any) -> SimpleNamespace:
            popen_args.append((list(argv), kwargs))
            return SimpleNamespace(pid=1)

        monkeypatch.setattr(linux.subprocess, "run", run)
        monkeypatch.setattr(proc.subprocess, "Popen", popen)
        monkeypatch.setattr(ollama_profile.shutil, "which", lambda _name: str(binary))

        assert linux.start_service() is True
        assert linux.stop_service() is False

        assert popen_args[0][0] == [str(binary), "serve"]
        assert popen_args[0][1]["start_new_session"] is True
        assert popen_args[0][1].get("shell", False) is False
        assert all("stop" not in argv for argv in calls)


class TestWindows:
    def test_existing_service_uses_sc(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert kwargs.get("shell", False) is False
            calls.append(list(argv))
            return _done(list(argv))

        monkeypatch.setattr(windows.subprocess, "run", run)
        monkeypatch.setattr(proc.subprocess, "Popen", _forbid_spawn)

        assert windows.start_service() is True
        assert windows.stop_service() is True

        assert ["sc", "query", "Ollama"] in calls
        assert ["sc", "start", "Ollama"] in calls
        assert ["sc", "stop", "Ollama"] in calls

    def test_sc_stop_1062_is_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert kwargs.get("shell", False) is False
            if list(argv)[1] == "query":
                return _done(list(argv))
            return _done(list(argv), code=1, stdout="1062: The service has not been started")

        monkeypatch.setattr(windows.subprocess, "run", run)

        assert windows.stop_service() is True

    def test_no_service_spawns_detached_and_stop_returns_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe = tmp_path / "ollama.exe"
        exe.write_bytes(b"")
        monkeypatch.setattr(ollama_profile, "_OLLAMA_EXE", exe)
        calls: list[list[str]] = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert kwargs.get("shell", False) is False
            calls.append(list(argv))
            return _done(list(argv), code=1, stdout="1060")

        popen_args: list[tuple[list[str], dict[str, Any]]] = []

        def popen(argv: list[str], **kwargs: Any) -> SimpleNamespace:
            popen_args.append((list(argv), kwargs))
            return SimpleNamespace(pid=1)

        monkeypatch.setattr(windows.subprocess, "run", run)
        monkeypatch.setattr(proc.subprocess, "Popen", popen)

        assert windows.start_service() is True
        assert windows.stop_service() is False

        assert popen_args[0][0] == [str(exe)]
        assert popen_args[0][1]["creationflags"] == 0x00000008 | 0x08000000
        assert popen_args[0][1].get("shell", False) is False
        assert ["sc", "start", "Ollama"] not in calls
        assert ["sc", "stop", "Ollama"] not in calls
