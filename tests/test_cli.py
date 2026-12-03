import re
import subprocess
from datetime import time, timedelta
from pathlib import Path

import httpx
import pytest

from finops_anthropic_import_agent import cli, config
from finops_anthropic_import_agent.anthropic import ME
from finops_anthropic_import_agent.config import default_run_time, load_config
from finops_anthropic_import_agent.scheduler import next_run_after, serve
from finops_anthropic_import_agent.storage import Storage
from tests.helpers import NOW, FakeAnthropic, FakeClock, base_env, client_factory, public_resolver

ROOT = Path(__file__).resolve().parents[1]


def test_req_2032_04_default_run_time_is_in_the_early_window() -> None:
    triples = [
        ("https://s3.a.example", "bucket-a", ""),
        ("https://s3.b.example", "bucket-b", "p"),
        ("https://x", "y", "z"),
    ]
    times = [default_run_time(*triple) for triple in triples]
    assert all(time(0, 0) <= value <= time(5, 59) for value in times)
    assert times == [default_run_time(*triple) for triple in triples]
    assert len(set(times)) > 1
    many = {default_run_time("https://s3.example", f"bucket-{n}", "") for n in range(200)}
    assert len(many) > 50
    assert all(time(0, 0) <= value <= time(5, 59) for value in many)


def test_req_2032_04_configured_run_time_is_used() -> None:
    loaded = load_config(base_env(AGENT_RUN_TIME="03:17"), NOW.date(), resolver=public_resolver)
    assert loaded.run_time == time(3, 17)
    unset = load_config(base_env(), NOW.date(), resolver=public_resolver)
    assert unset.run_time == default_run_time(unset.bucket.endpoint_url, unset.bucket.bucket, unset.bucket.prefix)


def test_req_2032_04_run_once_then_daily() -> None:
    clock = FakeClock()
    runs: list[str] = []
    serve(
        run_time=time(3, 17),
        run=lambda: runs.append(clock.now().strftime("%Y-%m-%d %H:%M")),
        check=lambda: None,
        now=clock.now,
        sleep=clock.sleep,
        max_runs=4,
    )
    assert runs == ["2026-11-24 02:03", "2026-11-24 03:17", "2026-11-25 03:17", "2026-11-26 03:17"]
    assert [round(seconds) for seconds in clock.sleeps] == [4436, 86400, 86400]


def test_req_2032_04_next_run_is_strictly_after_now() -> None:
    at = NOW.replace(hour=3, minute=17, second=0)
    assert next_run_after(at, time(3, 17)) == at + timedelta(days=1)
    assert next_run_after(at - timedelta(seconds=1), time(3, 17)) == at


def test_req_2032_04_only_the_run_time_is_configurable() -> None:
    assert not [name for name in vars(config) if "INTERVAL" in name or "FREQUENCY" in name or "SCHEDULE" in name]
    assert [a.dest for a in cli._parser()._actions if a.dest != "help"] == ["command"]  # noqa: SLF001


def test_req_2032_06_daily_runs_never_refetch(storage: Storage, clock: FakeClock, public_dns: None) -> None:
    env = base_env(AGENT_RUN_TIME="03:17")
    fake = FakeAnthropic()
    cli.main(
        ["serve"],
        env=env,
        now=clock.now,
        sleep=clock.sleep,
        storage_factory=lambda loaded: storage,
        make_client=client_factory(fake, clock),
        max_runs=3,
    )
    kinds = [item.path.split("/")[-1][:21] for item in storage.list_console() if item.path.startswith("console/raw/")]
    assert kinds.count("2026-10-25_2026-11-23") == 1
    assert kinds.count("2026-10-26_2026-11-24") == 1
    assert len(kinds) == 5


def test_req_2032_09_serve_survives_a_failed_run(storage: Storage, clock: FakeClock, public_dns: None) -> None:
    def fail_first_day(request: httpx.Request, index: int) -> httpx.Response:
        return httpx.Response(503) if index < 4 else httpx.Response(200, json={"id": "org-1", "name": "Acme"})

    fake = FakeAnthropic({ME: fail_first_day})
    runs: list[tuple[str, int]] = []
    original = clock.sleep

    def sleep(seconds: float) -> None:
        if seconds > 3600:
            runs.append((clock.now().strftime("%Y-%m-%d"), len(fake.requests)))
        original(seconds)

    cli.main(
        ["serve"],
        env=base_env(AGENT_RUN_TIME="03:17", AGENT_BACKFILL_START_DATE="2026-11-10"),
        now=clock.now,
        sleep=sleep,
        storage_factory=lambda loaded: storage,
        make_client=client_factory(fake, clock),
        max_runs=2,
    )
    assert runs[0] == ("2026-11-24", 4)
    status = storage.client.get_object(Bucket="agent-bucket", Key="status/agent.json")["Body"].read()
    assert b'"lastError": null' in status
    assert [item.path.split("/")[-1][:21] for item in storage.list_console()] == ["2026-11-10_2026-11-23"]
    assert len(fake.requests) == 4 + 6


def test_req_2032_09_serve_continues_after_an_unexpected_error() -> None:
    clock = FakeClock()
    calls: list[int] = []

    def run() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")

    serve(run_time=time(3, 17), run=run, check=lambda: None, now=clock.now, sleep=clock.sleep, max_runs=2)
    assert len(calls) == 2


def test_req_2032_09_exit_code_of_run(storage: Storage, clock: FakeClock, public_dns: None) -> None:
    def run_with(fake: FakeAnthropic, **env: str) -> int:
        return cli.main(
            ["run"],
            env=base_env(AGENT_BACKFILL_START_DATE="2026-11-10", **env),
            now=clock.now,
            sleep=clock.sleep,
            storage_factory=lambda loaded: storage,
            make_client=client_factory(fake, clock),
        )

    assert run_with(FakeAnthropic()) == 0
    assert run_with(FakeAnthropic({ME: lambda request, index: httpx.Response(503)})) == 1
    assert run_with(FakeAnthropic(), ANTHROPIC_ADMIN_API_KEY="") == 0
    status = storage.client.get_object(Bucket="agent-bucket", Key="status/agent.json")["Body"].read()
    assert b'"keyCheck": "NOT_CHECKED"' in status


def test_req_2032_06_refetch_command(storage: Storage, clock: FakeClock, public_dns: None) -> None:
    fake = FakeAnthropic()
    code = cli.main(
        ["refetch", "--from", "2026-10-12"],
        env=base_env(),
        now=clock.now,
        sleep=clock.sleep,
        storage_factory=lambda loaded: storage,
        make_client=client_factory(fake, clock),
    )
    assert code == 0
    assert [item.path.split("/")[-1][:21] for item in storage.list_console()] == [
        "2026-10-12_2026-10-31",
        "2026-11-01_2026-11-23",
    ]
    assert len(fake.requests) == 12


@pytest.mark.parametrize("argument", ["2026-11-24", "2026-13-01", "24.11.2026"])
def test_req_2032_06_refetch_date_is_validated(argument: str, clock: FakeClock, public_dns: None) -> None:
    code = cli.main(
        ["refetch", "--from", argument],
        env=base_env(),
        now=clock.now,
        storage_factory=lambda loaded: pytest.fail("no request before the date is valid"),
    )
    assert code == 2


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"AGENT_BUCKET_NAME": ""}, "AGENT_BUCKET_NAME is required"),
        ({"AGENT_BUCKET_ENDPOINT_URL": ""}, "AGENT_BUCKET_ENDPOINT_URL is required"),
        ({"AGENT_BUCKET_ENDPOINT_URL": "http://s3.example.com"}, "bucket endpoint URL must start with https://"),
        ({"AGENT_BUCKET_ACCESS_KEY_ID": ""}, "AGENT_BUCKET_ACCESS_KEY_ID is required"),
        ({"AGENT_BUCKET_SECRET_ACCESS_KEY": ""}, "AGENT_BUCKET_SECRET_ACCESS_KEY is required"),
        ({"AGENT_BACKFILL_START_DATE": ""}, "AGENT_BACKFILL_START_DATE is required"),
        ({"AGENT_BACKFILL_START_DATE": "15.09.2026"}, "AGENT_BACKFILL_START_DATE must be a date as YYYY-MM-DD"),
        ({"AGENT_BACKFILL_START_DATE": "2026-02-30"}, "AGENT_BACKFILL_START_DATE must be a date as YYYY-MM-DD"),
        ({"AGENT_BACKFILL_START_DATE": "2026-11-25"}, "AGENT_BACKFILL_START_DATE must not be after today (UTC)"),
        ({"AGENT_RUN_TIME": "25:00"}, "AGENT_RUN_TIME must be HH:MM (UTC)"),
        ({"AGENT_RUN_TIME": "3:17"}, "AGENT_RUN_TIME must be HH:MM (UTC)"),
        ({"AGENT_BUCKET_VIRTUAL_HOSTED": "maybe"}, "AGENT_BUCKET_VIRTUAL_HOSTED must be true or false"),
        (
            {"AGENT_KEY_SOURCE": "kubernetes"},
            "AGENT_KEY_SOURCE must be one of env, file, aws-secrets-manager, azure-key-vault",
        ),
        ({"AGENT_KEY_SOURCE": "file"}, "AGENT_KEY_FILE is required"),
        ({"AGENT_KEY_SOURCE": "aws-secrets-manager"}, "AGENT_KEY_AWS_SECRET_ID is required"),
        ({"AGENT_KEY_SOURCE": "azure-key-vault"}, "AGENT_KEY_AZURE_VAULT_URL is required"),
    ],
)
def test_req_2032_15_invalid_configuration_stops_before_any_request(
    overrides: dict[str, str],
    message: str,
    clock: FakeClock,
    public_dns: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeAnthropic()
    env = base_env(**overrides)
    for name, value in overrides.items():
        if value == "":
            env.pop(name, None)
    code = cli.main(
        ["run"],
        env=env,
        now=clock.now,
        storage_factory=lambda loaded: pytest.fail("the storage client must not be created"),
        make_client=client_factory(fake, clock),
    )
    assert code == 2
    assert capsys.readouterr().err == f"invalid configuration: {message}\n"
    assert fake.requests == []


def test_req_2032_15_invalid_configuration_with_key_file_mode(
    tmp_path: Path, clock: FakeClock, public_dns: None, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "admin.key"
    path.write_text("secret-key-value")
    path.chmod(0o644)
    code = cli.main(
        ["run"],
        env=base_env(AGENT_KEY_SOURCE="file", AGENT_KEY_FILE=str(path)),
        now=clock.now,
        storage_factory=lambda loaded: pytest.fail("the storage client must not be created"),
    )
    assert code == 2
    assert capsys.readouterr().err == f"invalid configuration: key file {path} has mode 0644; it must be 0600 or 0400\n"


def test_req_2032_15_readme_documents_every_variable() -> None:
    readme = (ROOT / "README.md").read_text()
    names: set[str] = {
        value
        for key, value in vars(config).items()
        if key.isupper() and isinstance(value, str) and re.fullmatch(r"[A-Z][A-Z_]+", value)
    }
    assert {"AGENT_KEY_SOURCE", "AGENT_BUCKET_ENDPOINT_URL", "AGENT_CA_BUNDLE", "HTTPS_PROXY", "NO_PROXY"} <= names
    assert [name for name in sorted(names) if f"`{name}`" not in readme] == []
    for command in ("serve", "run", "refetch --from", "set-key"):
        assert f"`{command}" in readme
    assert "docker run" in readme
    assert "finops-anthropic-import-agent refetch --from" in readme
    for heading in ("## Network destinations", "## System requirements", "## Configuration"):
        assert heading in readme
    for host in ("api.anthropic.com", "login.microsoftonline.com"):
        assert host in readme
    assert readme.startswith("# finops-anthropic-import-agent\n")


def test_req_2032_15_dockerfile() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    lines = [line.strip() for line in dockerfile.splitlines()]
    users = [line.split(maxsplit=1)[1] for line in lines if line.startswith("USER ")]
    assert users
    assert users[-1] not in ("root", "0")
    assert 'ENTRYPOINT ["finops-anthropic-import-agent"]' in lines
    assert 'CMD ["serve"]' in lines
    base = "FROM python:3.14-alpine@sha256:5862d971d1f0ae26b258cefa4e893556b1d3aba81bd2ff30888704ad378bab67"
    assert [line for line in lines if line.startswith("FROM ")] == [f"{base} AS build", base]
    assert "-name s3 ! -name secretsmanager ! -name sts ! -name sso ! -name sso-oidc" in dockerfile
    final = dockerfile.rsplit(f"{base}\n", 1)[1]
    assert "site-packages/pip*" in final
    assert "/ensurepip" in final
    assert "/usr/local/bin/pip*" in final
    assert not [line for line in lines if line.startswith(("ARG ", "ENV ")) and re.search(r"KEY|SECRET|TOKEN", line)]


def test_req_2032_15_dependencies_come_from_pypi() -> None:
    lock = (ROOT / "uv.lock").read_text()
    registries = set(re.findall(r'registry = "([^"]+)"', lock))
    assert registries == {"https://pypi.org/simple"}
    assert "[[tool.uv.index]]" not in (ROOT / "pyproject.toml").read_text()


def test_req_2032_15_lock_matches_project() -> None:
    result = subprocess.run(["uv", "lock", "--check"], cwd=ROOT, capture_output=True, text=True, check=False)  # noqa: S607
    assert result.returncode == 0, result.stderr
