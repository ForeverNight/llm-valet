"""llama.cpp service profile. No real llama-server is spawned."""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import svcmgr.linux as linux
import svcmgr.macos as macos
import svcmgr.proc as proc
import svcmgr.windows as windows
from svcmgr.profiles import controller_for
from svcmgr.profiles.llamacpp import LAUNCHD_LABEL, SYSTEMD_UNIT, LlamaCppProfile


def _profile(tmp_path: Path, **kwargs: object) -> LlamaCppProfile:
    binary = tmp_path / "llama-server"
    binary.write_bytes(b"")
    settings: dict[str, object] = {"base_url": "http://127.0.0.1:9931", "server_bin": str(binary)}
    settings.update(kwargs)
    return LlamaCppProfile(**settings)  # type: ignore[arg-type]


class TestLlamaProfile:
    def test_spawn_puts_the_api_key_in_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profile = _profile(
            tmp_path,
            api_key="router-secret-value",
            memory_margin_mib=0,
        )
        seen: list[tuple[list[str], dict[str, Any]]] = []

        def popen(argv: list[str], **kwargs: Any) -> SimpleNamespace:
            seen.append((list(argv), kwargs))
            return SimpleNamespace(pid=5)

        monkeypatch.setattr(proc.subprocess, "Popen", popen)
        assert controller_for(profile).start() is True

        argv, kwargs = seen[0]
        assert "--no-models-autoload" in argv
        assert "--models-memory-margin" not in argv
        assert "--api-key" not in argv
        assert "-m" not in argv
        assert "--hf" not in argv
        assert kwargs["env"]["LLAMA_API_KEY"] == "router-secret-value"
        assert kwargs["shell"] is False

    def test_remote_url_does_not_spawn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profile = _profile(tmp_path, base_url="http://192.168.1.20:9931")

        def popen(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
            raise AssertionError("spawn")

        monkeypatch.setattr(proc.subprocess, "Popen", popen)
        controller = controller_for(profile)
        assert controller.start() is False
        assert controller.stop() is False
        assert profile.find_router(None) is None

    def test_managed_plist_keeps_the_key_out_of_argv(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profile = _profile(
            tmp_path,
            api_key="router-secret-value",
            manage_service=True,
            unit_dir=tmp_path,
            platform="darwin",
        )
        calls: list[list[str]] = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert kwargs.get("shell", False) is False
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
        monkeypatch.setattr(macos.subprocess, "run", run)
        controller = controller_for(profile, "darwin")
        assert controller.start() is True
        assert controller.stop() is True

        plist_path = tmp_path / f"{LAUNCHD_LABEL}.plist"
        payload = plistlib.loads(plist_path.read_bytes())
        assert "--api-key" not in payload["ProgramArguments"]
        assert "--no-models-autoload" in payload["ProgramArguments"]
        assert payload["EnvironmentVariables"]["LLAMA_API_KEY"] == "router-secret-value"
        assert payload["KeepAlive"] is True
        assert ["launchctl", "bootout", f"gui/501/{LAUNCHD_LABEL}"] in calls
        if os.name == "posix":
            assert plist_path.stat().st_mode & 0o777 == 0o600

    def test_rejected_key_does_not_write_a_unit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        unit_dir = tmp_path / "units"
        profile = _profile(
            tmp_path,
            api_key="bad key",
            manage_service=True,
            unit_dir=unit_dir,
            platform="darwin",
        )
        monkeypatch.setattr(proc.subprocess, "Popen", _forbid_spawn)
        with caplog.at_level("ERROR"):
            assert controller_for(profile, "darwin").start() is False
        assert not unit_dir.exists()
        assert "llama_api_key rejected for service unit" in caplog.text
        assert "bad key" not in caplog.text

    def test_linux_unit_is_started_with_systemctl_user(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profile = _profile(
            tmp_path,
            api_key="router-secret-value",
            manage_service=True,
            unit_dir=tmp_path,
            platform="linux",
        )
        calls: list[list[str]] = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert kwargs.get("shell", False) is False
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(linux.subprocess, "run", run)
        assert controller_for(profile, "linux").start() is True

        text = (tmp_path / SYSTEMD_UNIT).read_text(encoding="utf-8")
        assert "systemctl" not in text
        assert "--api-key" not in text
        assert "Environment=LLAMA_API_KEY=router-secret-value" in text
        assert text.index("ExecStart=") < text.index("Environment=") < text.index("Restart=")
        assert ["systemctl", "--user", "daemon-reload"] in calls
        assert ["systemctl", "--user", "start", SYSTEMD_UNIT] in calls
        assert all(argv[0] != "systemctl" or argv[1] == "--user" for argv in calls)

    def test_windows_manage_flag_spawns_and_does_not_create_a_service(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profile = _profile(tmp_path, manage_service=True, platform="win32")
        calls: list[list[str]] = []
        spawned: list[list[str]] = []

        def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 1, "", "")

        def popen(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
            spawned.append(list(argv))
            return SimpleNamespace(pid=4)

        monkeypatch.setattr(windows.subprocess, "run", run)
        monkeypatch.setattr(proc.subprocess, "Popen", popen)
        assert controller_for(profile, "win32").start() is True
        assert spawned
        assert all("create" not in argv for argv in calls)

    def test_existing_unit_is_not_rewritten_when_the_flag_is_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plist_path = tmp_path / f"{LAUNCHD_LABEL}.plist"
        plist_path.write_bytes(b"original-plist")
        profile = _profile(
            tmp_path,
            manage_service=False,
            unit_dir=tmp_path,
            platform="darwin",
        )
        calls: list[list[str]] = []

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert kwargs.get("shell", False) is False
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
        monkeypatch.setattr(macos.subprocess, "run", run)
        assert controller_for(profile, "darwin").start() is True
        assert plist_path.read_bytes() == b"original-plist"
        assert calls[0][:2] == ["launchctl", "bootstrap"]


def _forbid_spawn(*_args: Any, **_kwargs: Any) -> None:
    raise AssertionError("spawn")


@pytest.mark.parametrize(
    ("platform", "bad_name"),
    [
        ("linux", "llama\nserver"),
        ("linux", "llama%server"),
        ("darwin", "llama\nserver"),
    ],
)
def test_unsafe_binary_path_does_not_write_a_unit(
    platform: str,
    bad_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newline or a systemd % in the binary path must not write a unit or spawn."""
    unit_dir = tmp_path / "units"
    profile = _profile(
        tmp_path,
        manage_service=True,
        unit_dir=unit_dir,
        platform=platform,
    )
    profile.resolve_bin = lambda log=True: bad_name  # type: ignore[method-assign]
    monkeypatch.setattr(proc.subprocess, "Popen", _forbid_spawn)
    monkeypatch.setattr(linux.subprocess, "run", _forbid_spawn)
    monkeypatch.setattr(macos.subprocess, "run", _forbid_spawn)

    assert controller_for(profile, platform).start() is False

    written = list(unit_dir.iterdir()) if unit_dir.is_dir() else []
    assert written == []
