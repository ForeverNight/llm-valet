"""Loopback process control for LlamaCppProvider. No real llama-server is spawned."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import psutil
import pytest

from llm_valet.providers.llamacpp import LlamaCppProvider


class _Proc:
    def __init__(self, pid: int, exe_name: str) -> None:
        self.pid = pid
        self._exe = exe_name
        self.killed = False
        self.terminated = False
        self._children: list[_Proc] = []

    def name(self) -> str:
        return self._exe

    def kill(self) -> None:
        self.killed = True

    def terminate(self) -> None:
        self.terminated = True

    def children(self, recursive: bool = True) -> list[_Proc]:
        return list(self._children)


class _Addr:
    def __init__(self, port: int) -> None:
        self.port = port


class _Conn:
    def __init__(self, port: int, pid: int) -> None:
        self.status = psutil.CONN_LISTEN
        self.laddr = _Addr(port)
        self.pid = pid


def _provider(**kwargs: object) -> LlamaCppProvider:
    return LlamaCppProvider(**kwargs)  # type: ignore[arg-type]


class TestSpawn:
    async def test_start_already_healthy_does_not_spawn(self) -> None:
        provider = _provider()
        provider.health_check = AsyncMock(return_value=True)  # type: ignore[method-assign]
        with patch("svcmgr.proc.subprocess.Popen") as popen:
            assert await provider.start() is True
        popen.assert_not_called()

    async def test_remote_start_and_stop_do_not_spawn_or_signal(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        provider = _provider(base_url="http://192.168.1.20:9931")
        provider.health_check = AsyncMock(return_value=True)  # type: ignore[method-assign]
        with (
            patch("svcmgr.proc.subprocess.Popen") as popen,
            patch("llm_valet.providers.llamacpp._signal") as signal,
            caplog.at_level("ERROR"),
        ):
            assert await provider.start() is False
            assert await provider.stop() is False
        popen.assert_not_called()
        signal.assert_not_called()
        provider.health_check.assert_not_awaited()
        assert "remote" in caplog.text

    async def test_spawn_argv_is_fixed_and_secrets_are_not_logged(
        self, tmp_path: pytest.TempPathFactory, caplog: pytest.LogCaptureFixture
    ) -> None:
        binary = tmp_path / "llama-server.exe"  # type: ignore[operator]
        binary.write_bytes(b"")
        models = tmp_path / "models"  # type: ignore[operator]
        models.mkdir()
        secret = "router-secret-value"
        provider = _provider(
            server_bin=str(binary),
            models_dir=str(models),
            api_key=secret,
            ctx_size=2048,
            n_gpu_layers=10,
            memory_margin_mib=512,
            model_name="ggml-org/demo:Q4_K_M",
        )
        provider.health_check = AsyncMock(side_effect=[False, True])  # type: ignore[method-assign]
        fake = MagicMock()
        fake.pid = 42
        with (
            patch("svcmgr.proc.subprocess.Popen", return_value=fake) as popen,
            patch("llm_valet.providers.llamacpp.asyncio.sleep", new_callable=AsyncMock),
            caplog.at_level("INFO"),
        ):
            assert await provider.start() is True
        argv = popen.call_args.args[0]
        assert argv == [
            str(binary),
            "--host",
            "127.0.0.1",
            "--port",
            "9931",
            "--no-models-autoload",
            "--models-memory-margin",
            "512",
            "--models-dir",
            str(models),
            "--ctx-size",
            "2048",
            "--n-gpu-layers",
            "10",
        ]
        assert "--api-key" not in argv
        assert popen.call_args.kwargs["env"]["LLAMA_API_KEY"] == secret
        assert popen.call_args.kwargs["shell"] is False
        assert "-m" not in argv
        assert "--hf" not in argv
        assert "ggml-org/demo:Q4_K_M" not in argv
        assert secret not in caplog.text
        assert str(binary) not in caplog.text
        if __import__("sys").platform == "win32":
            import subprocess

            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW
            assert popen.call_args.kwargs["creationflags"] == flags
        else:
            assert popen.call_args.kwargs["start_new_session"] is True

    async def test_zero_margin_omits_the_flag(self, tmp_path: pytest.TempPathFactory) -> None:
        binary = tmp_path / "llama-server.exe"  # type: ignore[operator]
        binary.write_bytes(b"")
        provider = _provider(server_bin=str(binary), memory_margin_mib=0)
        provider.health_check = AsyncMock(side_effect=[False, True])  # type: ignore[method-assign]
        with (
            patch("svcmgr.proc.subprocess.Popen", return_value=MagicMock(pid=1)) as popen,
            patch("llm_valet.providers.llamacpp.asyncio.sleep", new_callable=AsyncMock),
        ):
            assert await provider.start() is True
        argv = popen.call_args.args[0]
        assert "--models-memory-margin" not in argv
        assert "--no-models-autoload" in argv

    async def test_missing_configured_binary_does_not_search_path(
        self, tmp_path: pytest.TempPathFactory, caplog: pytest.LogCaptureFixture
    ) -> None:
        missing = tmp_path / "missing-llama-server.exe"  # type: ignore[operator]
        provider = _provider(server_bin=str(missing))
        provider.health_check = AsyncMock(return_value=False)  # type: ignore[method-assign]
        with (
            patch("svcmgr.profiles.llamacpp.shutil.which") as which,
            patch("svcmgr.proc.subprocess.Popen") as popen,
            caplog.at_level("ERROR"),
        ):
            assert await provider.start() is False
        which.assert_not_called()
        popen.assert_not_called()
        assert str(missing) not in caplog.text
        assert "binary not found" in caplog.text

    async def test_which_is_used_when_no_binary_configured(self, tmp_path: pytest.TempPathFactory) -> None:
        found = tmp_path / "llama-server"  # type: ignore[operator]
        provider = _provider()
        provider.health_check = AsyncMock(side_effect=[False, True])  # type: ignore[method-assign]
        with (
            patch("svcmgr.profiles.llamacpp.shutil.which", return_value=str(found)) as which,
            patch("svcmgr.proc.subprocess.Popen", return_value=MagicMock(pid=3)) as popen,
            patch("llm_valet.providers.llamacpp.asyncio.sleep", new_callable=AsyncMock),
        ):
            assert await provider.start() is True
        which.assert_called_once_with("llama-server")
        assert popen.call_args.args[0][0] == str(found)

    async def test_spawn_oserror_logs_type_only(
        self, tmp_path: pytest.TempPathFactory, caplog: pytest.LogCaptureFixture
    ) -> None:
        binary = tmp_path / "llama-server.exe"  # type: ignore[operator]
        binary.write_bytes(b"")
        provider = _provider(server_bin=str(binary), api_key="router-secret-value")
        provider.health_check = AsyncMock(return_value=False)  # type: ignore[method-assign]
        with (
            patch(
                "svcmgr.proc.subprocess.Popen",
                side_effect=OSError(str(binary)),
            ),
            caplog.at_level("ERROR"),
        ):
            assert await provider.start() is False
        assert "failed to spawn process" in caplog.text
        assert str(binary) not in caplog.text
        assert "router-secret-value" not in caplog.text
        assert any(getattr(record, "error", None) == "OSError" for record in caplog.records)

    async def test_start_times_out(self, tmp_path: pytest.TempPathFactory) -> None:
        binary = tmp_path / "llama-server.exe"  # type: ignore[operator]
        binary.write_bytes(b"")
        provider = _provider(server_bin=str(binary))
        provider.health_check = AsyncMock(return_value=False)  # type: ignore[method-assign]
        sleeps = AsyncMock()
        with (
            patch("svcmgr.proc.subprocess.Popen", return_value=MagicMock(pid=9)),
            patch("llm_valet.providers.llamacpp.asyncio.sleep", sleeps),
        ):
            assert await provider.start() is False
        assert sleeps.await_count == 30


class TestStopAndForcePause:
    async def test_stop_terminates_router_on_port_and_name(self) -> None:
        provider = _provider()
        router = _Proc(10, "llama-server.exe")
        provider.pause = AsyncMock(return_value=True)  # type: ignore[method-assign]
        provider.health_check = AsyncMock(return_value=False)  # type: ignore[method-assign]
        with (
            patch(
                "svcmgr.profiles.llamacpp.psutil.net_connections",
                return_value=[_Conn(9931, 10)],
            ),
            patch("svcmgr.profiles.llamacpp.psutil.Process", return_value=router),
        ):
            assert await provider.stop() is True
        assert router.terminated is True
        assert router.killed is False

    async def test_nginx_on_the_port_is_not_signaled(self) -> None:
        provider = _provider()
        nginx = _Proc(10, "nginx.exe")
        provider.pause = AsyncMock(return_value=True)  # type: ignore[method-assign]
        provider.health_check = AsyncMock(return_value=False)  # type: ignore[method-assign]
        with (
            patch(
                "svcmgr.profiles.llamacpp.psutil.net_connections",
                return_value=[_Conn(9931, 10)],
            ),
            patch("svcmgr.profiles.llamacpp.psutil.Process", return_value=nginx),
        ):
            assert await provider.stop() is True
        assert nginx.terminated is False
        assert nginx.killed is False

    async def test_access_denied_falls_back_to_spawned_pid(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        provider = _provider()
        provider._spawned_pid = 77
        spawned = _Proc(77, "llama-server")
        provider.pause = AsyncMock(return_value=True)  # type: ignore[method-assign]
        provider.health_check = AsyncMock(return_value=False)  # type: ignore[method-assign]

        def _process(pid: int) -> _Proc:
            if pid == 77:
                return spawned
            raise psutil.NoSuchProcess(pid)

        with (
            patch(
                "svcmgr.profiles.llamacpp.psutil.net_connections",
                side_effect=OSError(r"C:\secret\llama-server.exe"),
            ),
            patch("svcmgr.profiles.llamacpp.psutil.Process", side_effect=_process),
            caplog.at_level("WARNING"),
        ):
            assert await provider.stop() is True
        assert spawned.terminated is True
        assert r"C:\secret\llama-server.exe" not in caplog.text
        assert any(getattr(record, "error", None) == "OSError" for record in caplog.records)

    async def test_stop_kills_when_health_stays_up(self) -> None:
        provider = _provider()
        router = _Proc(10, "llama-server.exe")
        provider.pause = AsyncMock(return_value=True)  # type: ignore[method-assign]
        provider.health_check = AsyncMock(side_effect=[True] * 30 + [False])  # type: ignore[method-assign]
        with (
            patch(
                "svcmgr.profiles.llamacpp.psutil.net_connections",
                return_value=[_Conn(9931, 10)],
            ),
            patch("svcmgr.profiles.llamacpp.psutil.Process", return_value=router),
            patch("llm_valet.providers.llamacpp.asyncio.sleep", new_callable=AsyncMock),
        ):
            assert await provider.stop() is True
        assert router.terminated is True
        assert router.killed is True

    async def test_force_pause_kills_llama_children_not_the_router(self) -> None:
        provider = _provider()
        router = _Proc(10, "llama-server.exe")
        child = _Proc(11, "llama-server.exe")
        stranger = _Proc(12, "nginx.exe")
        router._children = [child, stranger]
        provider.pause = AsyncMock(return_value=True)  # type: ignore[method-assign]
        with patch.object(provider, "_find_router", return_value=router):
            assert await provider.force_pause() is True
        assert child.killed is True
        assert stranger.killed is False
        assert router.killed is False
        assert router.terminated is False

    async def test_force_pause_rechecks_name_before_kill(self) -> None:
        provider = _provider()
        router = _Proc(10, "llama-server.exe")
        child = _Proc(11, "nginx.exe")
        router._children = [child]
        provider.pause = AsyncMock(return_value=True)  # type: ignore[method-assign]
        with patch.object(provider, "_find_router", return_value=router):
            assert await provider.force_pause() is True
        assert child.killed is False

    async def test_remote_force_pause_is_http_only(self) -> None:
        provider = _provider(base_url="http://192.168.1.20:9931")
        provider.pause = AsyncMock(return_value=True)  # type: ignore[method-assign]
        with patch.object(provider, "_kill_children") as kill_children:
            assert await provider.force_pause() is True
        kill_children.assert_not_called()
        provider.pause.assert_awaited()
