import asyncio
import json
import subprocess
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.quota_signals import QuotaSignal
from app.models.delegate import AgentStatus, JobRequest
from app.models.provider import ProviderRegistry
from app.models.smart import DEFAULT_CLI_AGENTS, CliAgent, DelegationConfig
from app.services import health_service, providers_service, usage_tracker
from app.services.cli_agents import broker, registry as agents_registry


def _agents(*ids) -> list[CliAgent]:
    return [CliAgent(**{**d, "enabled": d["id"] in ids}) for d in DEFAULT_CLI_AGENTS]


@pytest.fixture
def env(tmp_path, monkeypatch):
    from app.core import config as cfg

    class FakeSettings:
        litellm_config_dir = str(tmp_path / "config")

    (tmp_path / "config").mkdir()
    workspace = tmp_path / "repo"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    for mod in (cfg, health_service, broker):
        monkeypatch.setattr(mod, "get_settings", lambda: FakeSettings())
    monkeypatch.setattr(broker.session, "interactive_session", lambda: True)
    health_service.reload_for_tests()
    broker.reset_for_tests()
    registry = ProviderRegistry(
        active_provider_id="copilot",
        providers=[],
        cli_agents=_agents("claude", "codex"),
        delegation=DelegationConfig(
            enabled=True,
            workspace_allowlist=[str(workspace)],
            max_attempts=3,
            review_default=False,
            idle_timeout_s=600,
            tier_order={
                "trivial": ["codex", "claude"],
                "simple": ["codex", "claude"],
                "standard": ["codex", "claude"],
                "complex": ["codex", "claude"],
            },
        ),
    )
    monkeypatch.setattr(providers_service, "load_registry", lambda: registry)
    monkeypatch.setattr(
        agents_registry,
        "probe",
        lambda agent, force=False: asyncio.sleep(0, result=AgentStatus(id=agent.id, installed=True, auth="unknown")),
    )
    monkeypatch.setattr(agents_registry, "resolve_exe", lambda agent: f"{agent.id}.exe")
    monkeypatch.setattr(usage_tracker, "record", lambda *args, **kwargs: asyncio.sleep(0))
    yield {"registry": registry, "workspace": workspace, "tmp": tmp_path}
    broker.reset_for_tests()
    health_service.reload_for_tests()


def _runtime(env) -> broker.JobRuntime:
    job = broker.Job(id="watchdog", created_at=broker._now(), agent_id="codex")
    req = JobRequest(task="x", workspace=str(env["workspace"]))
    return broker.JobRuntime(job=job, request=req, workspace=env["workspace"], current_task="x")


def _python_spec(code: str, cwd=None, timeout_s=30):
    return SimpleNamespace(
        argv=[sys.executable, "-c", code],
        cwd=cwd,
        env=None,
        stdin_payload=None,
        timeout_s=timeout_s,
        pointer_file=None,
        redacted=[sys.executable, "-c", code],
        out_file=None,
    )


@pytest.mark.asyncio
async def test_watchdog_mata_proceso_sin_salida_ni_cambios(env, monkeypatch):
    monkeypatch.setattr(broker, "IDLE_POLL_S", 0.05)
    rt = _runtime(env)
    spec = _python_spec("import time; time.sleep(30)", cwd=str(env["workspace"]))
    sub_result, stalled = await asyncio.wait_for(
        asyncio.gather(
            broker._run_subprocess(rt, spec),
            broker._idle_watchdog(rt, 1),
        ),
        timeout=10,
    )
    rc, stdout, stderr, timed_out = sub_result
    assert stalled is True
    assert rc != 0
    assert timed_out is False


@pytest.mark.asyncio
async def test_watchdog_no_mata_si_hay_salida(env, monkeypatch):
    monkeypatch.setattr(broker, "IDLE_POLL_S", 0.05)
    rt = _runtime(env)
    spec = _python_spec(
        "import time\nfor _ in range(10):\n print('viva', flush=True)\n time.sleep(.2)",
        cwd=str(env["workspace"]),
    )
    task = asyncio.create_task(broker._idle_watchdog(rt, 1))
    rc, stdout, stderr, timed_out = await asyncio.wait_for(broker._run_subprocess(rt, spec), timeout=10)
    stopped = await broker._stop_watchdog(task)
    assert rc == 0 and not stopped


@pytest.mark.asyncio
async def test_watchdog_no_mata_si_cambia_el_workspace(env, monkeypatch):
    monkeypatch.setattr(broker, "IDLE_POLL_S", 0.05)
    rt = _runtime(env)
    code = (
        "import time\n"
        f"p={str(env['workspace'] / 'avance.txt')!r}\n"
        "for i in range(10):\n"
        " open(p,'a').write(str(i)); open(p,'a').flush(); time.sleep(.2)"
    )
    spec = _python_spec(code, cwd=str(env["workspace"]))
    task = asyncio.create_task(broker._idle_watchdog(rt, 1))
    rc, stdout, stderr, timed_out = await asyncio.wait_for(broker._run_subprocess(rt, spec), timeout=10)
    stopped = await broker._stop_watchdog(task)
    assert rc == 0 and not stopped


@pytest.mark.asyncio
async def test_watchdog_sin_git_no_vigila(tmp_path):
    workspace = tmp_path / "sin-git"
    workspace.mkdir()
    job = broker.Job(id="nogit", created_at=broker._now())
    rt = broker.JobRuntime(
        job=job,
        request=JobRequest(task="x", workspace=str(workspace)),
        workspace=workspace,
    )
    assert await asyncio.wait_for(broker._idle_watchdog(rt, 1), timeout=0.5) is False


@pytest.mark.asyncio
async def test_run_attempt_estancado_devuelve_senal_stalled(env, monkeypatch):
    rt = _runtime(env)
    agent = next(a for a in env["registry"].cli_agents if a.id == "codex")

    async def idle_watchdog(*args):
        return True

    async def run_subprocess(*args):
        await asyncio.sleep(0.05)
        return 1, "", "", False

    monkeypatch.setattr(broker, "_idle_watchdog", idle_watchdog)
    monkeypatch.setattr(broker, "_run_subprocess", run_subprocess)
    outcome = await broker._run_attempt(rt, agent, "m", 30, idle_timeout_s=600)
    assert outcome.ok is False
    assert outcome.error == "stalled"
    assert outcome.signal.kind == "stalled"
    assert "600" in outcome.signal.excerpt
    assert any(event.get("event") == "stalled" for event in rt.lines)


@pytest.mark.asyncio
async def test_run_attempt_read_only_no_arranca_watchdog(env, monkeypatch):
    rt = _runtime(env)
    agent = next(a for a in env["registry"].cli_agents if a.id == "codex")
    calls = []

    async def idle_watchdog(*args):
        calls.append(args)
        return True

    async def run_subprocess(*args):
        return 0, "", "", False

    monkeypatch.setattr(broker, "_idle_watchdog", idle_watchdog)
    monkeypatch.setattr(broker, "_run_subprocess", run_subprocess)
    await broker._run_attempt(rt, agent, "m", 30, read_only=True, idle_timeout_s=600)
    assert calls == []
    await broker._run_attempt(rt, agent, "m", 30, idle_timeout_s=0)
    assert calls == []


@pytest.mark.asyncio
async def test_job_estancado_pasa_al_siguiente_agente(env, monkeypatch):
    async def idle_watchdog(rt, idle_timeout_s):
        if rt.job.agent_id == "codex":
            return True
        await asyncio.Event().wait()

    async def run_subprocess(rt, spec):
        if rt.job.agent_id == "codex":
            await asyncio.sleep(0.05)
            return 1, "", "", False
        return 0, json.dumps({"result": "listo", "is_error": False, "usage": {"input_tokens": 3, "output_tokens": 1}}), "", False

    monkeypatch.setattr(broker, "IDLE_POLL_S", 0.05)
    monkeypatch.setattr(broker, "_idle_watchdog", idle_watchdog)
    monkeypatch.setattr(broker, "_run_subprocess", run_subprocess)
    job = await broker.submit(JobRequest(task="hazlo", workspace=str(env["workspace"]), tier_hint="standard"))
    finished = await asyncio.wait_for(broker.wait_job(job.id, 10), timeout=5)
    assert finished.status == "succeeded"
    assert finished.agent_id == "claude"
    entry = health_service.get("cli:codex")
    assert entry.state == "cooling"
    assert entry.last_signal == "stalled"


def test_stalled_health_signal(tmp_path, monkeypatch):
    from app.core import config as cfg

    class FakeSettings:
        litellm_config_dir = str(tmp_path)

    monkeypatch.setattr(cfg, "get_settings", lambda: FakeSettings())
    monkeypatch.setattr(health_service, "get_settings", lambda: FakeSettings())
    health_service.reload_for_tests()
    now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    health_service.mark_signal(
        "cli:codex",
        QuotaSignal("stalled", None, "x"),
        cooldown_s=900,
        now=now,
    )
    entry = health_service.get("cli:codex", now)
    assert entry.state == "cooling"
    assert entry.last_signal == "stalled"
    assert 890 < (datetime.fromisoformat(entry.until) - now).total_seconds() <= 900


def test_delegation_idle_timeout_validation():
    assert DelegationConfig().idle_timeout_s == 600
    with pytest.raises(ValidationError):
        DelegationConfig(idle_timeout_s=-1)
    with pytest.raises(ValidationError):
        DelegationConfig(idle_timeout_s=3601)


def test_nvidia_stalled_fallback_eligible():
    agent = next(d for d in DEFAULT_CLI_AGENTS if d["id"] == "nvidia")
    cli = CliAgent(**{**agent, "fallback_models": ["nvidia/nemotron-3-ultra-550b-a55b"]})
    assert broker._nvidia_fallback_eligible(cli, QuotaSignal("stalled", None, "x")) is True
