import io
import os
import stat
import sys
from pathlib import Path
from typing import Any

import boto3
import httpx
import pytest
from moto import mock_aws

from finops_anthropic_import_agent import cli
from finops_anthropic_import_agent.config import load_config
from finops_anthropic_import_agent.errors import ConfigError, RunError
from finops_anthropic_import_agent.masking import mask
from finops_anthropic_import_agent.secrets import KeySource, check_key_file_mode, read_key
from finops_anthropic_import_agent.storage import Storage
from tests.helpers import KEY, NOW, TODAY, FakeAnthropic, FakeClock, base_env, client_factory, public_resolver

SERVE_ENV = {"AGENT_RUN_TIME": "03:17"}


def no_proxy(url: str) -> None:
    return None


def key_file(tmp_path: Path, mode: int, content: str = KEY + "\n") -> Path:
    path = tmp_path / "admin.key"
    path.write_text(content)
    path.chmod(mode)
    return path


def file_env(path: Path, **extra: str) -> dict[str, str]:
    return base_env(AGENT_KEY_SOURCE="file", AGENT_KEY_FILE=str(path), ANTHROPIC_ADMIN_API_KEY="", **extra)


def test_req_2032_03_key_from_env() -> None:
    key = read_key(KeySource("env", env_var="MY_KEY"), env={"MY_KEY": f" {KEY}\n"}, proxy_for=no_proxy)
    assert key is not None
    assert key.reveal() == KEY
    assert read_key(KeySource("env", env_var="MY_KEY"), env={}, proxy_for=no_proxy) is None


def test_req_2032_03_key_from_file(tmp_path: Path) -> None:
    path = key_file(tmp_path, 0o600)
    key = read_key(KeySource("file", file_path=str(path)), env={}, proxy_for=no_proxy)
    assert key is not None
    assert key.reveal() == KEY
    assert read_key(KeySource("file", file_path=str(tmp_path / "none")), env={}, proxy_for=no_proxy) is None


def test_req_2032_03_key_from_aws_secrets_manager() -> None:
    with mock_aws():
        client = boto3.client("secretsmanager", region_name="eu-west-1")
        client.create_secret(Name="anthropic/admin", SecretString=KEY)
        source = KeySource("aws-secrets-manager", aws_secret_id="anthropic/admin", aws_region="eu-west-1")
        key = read_key(source, env={}, proxy_for=no_proxy)
        assert key is not None
        assert key.reveal() == KEY
        missing = KeySource("aws-secrets-manager", aws_secret_id="absent", aws_region="eu-west-1")
        assert read_key(missing, env={}, proxy_for=no_proxy) is None


def test_req_2032_03_key_from_azure_key_vault(monkeypatch: pytest.MonkeyPatch) -> None:
    import azure.identity
    import azure.keyvault.secrets

    created: list[dict[str, Any]] = []

    class FakeSecret:
        value = KEY

    class FakeVault:
        def __init__(self, vault_url: str, credential: object, **options: Any) -> None:
            created.append({"vault_url": vault_url, **options})

        def get_secret(self, name: str) -> FakeSecret:
            assert name == "admin-key"
            return FakeSecret()

    monkeypatch.setattr(azure.keyvault.secrets, "SecretClient", FakeVault)
    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", lambda **options: object())
    source = KeySource("azure-key-vault", azure_vault_url="https://vault.example.net", azure_secret_name="admin-key")
    key = read_key(source, env={}, proxy_for=no_proxy)
    assert key is not None
    assert key.reveal() == KEY
    assert created[0]["vault_url"] == "https://vault.example.net"
    assert created[0]["use_env_settings"] is False


def test_req_2032_03_unknown_source_rejected_at_start() -> None:
    env = base_env(AGENT_KEY_SOURCE="kubernetes-api")
    with pytest.raises(ConfigError) as error:
        load_config(env, TODAY, resolver=public_resolver)
    assert str(error.value) == "AGENT_KEY_SOURCE must be one of env, file, aws-secrets-manager, azure-key-vault"


def test_req_2032_03_key_file_mode_at_start(tmp_path: Path) -> None:
    path = key_file(tmp_path, 0o644)
    env = file_env(path)
    with pytest.raises(ConfigError) as error:
        load_config(env, TODAY, resolver=public_resolver)
    assert str(error.value) == f"key file {path} has mode 0644; it must be 0600 or 0400"
    assert KEY not in str(error.value)
    for mode in (0o600, 0o400):
        path.chmod(mode)
        assert load_config(file_env(path), NOW.date(), resolver=public_resolver).key_source.file_path == str(path)
    path.unlink()
    load_config(file_env(path), NOW.date(), resolver=public_resolver)
    check_key_file_mode(str(path))


def test_req_2032_03_mode_checked_before_every_serve_run(
    tmp_path: Path, storage: Storage, clock: FakeClock, public_dns: None, capsys: pytest.CaptureFixture[str]
) -> None:
    path = key_file(tmp_path, 0o600)
    fake = FakeAnthropic()
    runs: list[int] = []

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        runs.append(len(fake.requests))
        path.chmod(0o644)

    code = cli.main(
        ["serve"],
        env=file_env(path, **SERVE_ENV),
        now=clock.now,
        sleep=sleep,
        storage_factory=lambda config: storage,
        make_client=client_factory(fake, clock),
        max_runs=5,
    )
    assert code == 2
    assert runs == [18]
    assert len(fake.requests) == 18
    stderr = capsys.readouterr().err
    assert f"key file {path} has mode 0644" in stderr
    assert KEY not in stderr
    assert len([i for i in storage.list_console() if i.path.startswith("console/raw/")]) == 3


def test_req_2032_03_serve_continues_while_mode_is_valid(
    tmp_path: Path, storage: Storage, clock: FakeClock, public_dns: None
) -> None:
    path = key_file(tmp_path, 0o400)
    fake = FakeAnthropic()
    cli.main(
        ["serve"],
        env=file_env(path, **SERVE_ENV),
        now=clock.now,
        sleep=clock.sleep,
        storage_factory=lambda config: storage,
        make_client=client_factory(fake, clock),
        max_runs=2,
    )
    assert len(fake.requests) == 18 + 6


def test_req_2032_03_set_key_writes_file_and_starts_run(
    tmp_path: Path, storage: Storage, clock: FakeClock, public_dns: None
) -> None:
    path = tmp_path / "admin.key"
    fake = FakeAnthropic()
    env = file_env(path, AGENT_BACKFILL_START_DATE="2026-11-10")
    code = cli.main(
        ["set-key"],
        env=env,
        now=clock.now,
        sleep=clock.sleep,
        stdin_text=lambda: KEY + "\n",
        storage_factory=lambda config: storage,
        make_client=client_factory(fake, clock),
    )
    assert code == 0
    assert path.read_text() == KEY
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert len(fake.requests) == 6
    assert fake.requests[0].headers["x-api-key"] == KEY


def test_req_2032_03_set_key_rewrites_a_loose_file(
    tmp_path: Path, storage: Storage, clock: FakeClock, public_dns: None
) -> None:
    path = key_file(tmp_path, 0o644, "old")
    env = file_env(path, AGENT_BACKFILL_START_DATE="2026-11-10")
    code = cli.main(
        ["set-key"],
        env=env,
        now=clock.now,
        sleep=clock.sleep,
        stdin_text=lambda: KEY,
        storage_factory=lambda config: storage,
        make_client=client_factory(FakeAnthropic(), clock),
    )
    assert code == 0
    assert (path.read_text(), stat.S_IMODE(os.stat(path).st_mode)) == (KEY, 0o600)


def test_req_2032_03_run_after_set_key_passes_the_mode_check(
    tmp_path: Path, storage: Storage, clock: FakeClock, public_dns: None
) -> None:
    path = tmp_path / "admin.key"
    env = file_env(path, AGENT_BACKFILL_START_DATE="2026-11-10")
    kwargs: dict[str, Any] = {"storage_factory": lambda config: storage, "now": clock.now, "sleep": clock.sleep}
    cli.main(["set-key"], env=env, stdin_text=lambda: KEY, make_client=client_factory(FakeAnthropic(), clock), **kwargs)
    fake = FakeAnthropic()
    assert cli.main(["run"], env=env, make_client=client_factory(fake, clock), **kwargs) == 0
    assert len(fake.requests) == 6
    assert fake.requests[0].headers["x-api-key"] == KEY


def test_req_2032_03_set_key_reads_stdin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, storage: Storage, clock: FakeClock, public_dns: None
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{KEY}\n"))
    path = tmp_path / "admin.key"
    code = cli.main(
        ["set-key"],
        env=file_env(path, AGENT_BACKFILL_START_DATE="2026-11-10"),
        now=clock.now,
        sleep=clock.sleep,
        storage_factory=lambda config: storage,
        make_client=client_factory(FakeAnthropic(), clock),
    )
    assert code == 0
    assert path.read_text() == KEY


def test_req_2032_03_set_key_with_empty_stdin_is_rejected(
    tmp_path: Path, clock: FakeClock, public_dns: None, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "admin.key"
    code = cli.main(["set-key"], env=file_env(path), now=clock.now, stdin_text=lambda: "\n")
    assert code == 2
    assert not path.exists()
    assert "stdin" in capsys.readouterr().err


def test_req_2032_03_masking_in_errors(clock: FakeClock) -> None:
    from finops_anthropic_import_agent.anthropic import ME, AnthropicClient
    from finops_anthropic_import_agent.masking import SecretValue

    fake = FakeAnthropic({ME: lambda request, index: httpx.Response(400, text=f"bad key {KEY}")})
    client = AnthropicClient(SecretValue(KEY), transport=fake.transport, sleep=clock.sleep)
    day = NOW.date()
    with pytest.raises(RunError) as error:
        client.fetch(ME, day, day)
    assert KEY not in str(error.value)
    assert KEY not in repr(error.value)
    assert "bad key ***" in str(error.value)
    assert mask(f"x {KEY} y") == "x *** y"
    assert KEY not in repr(SecretValue(KEY))
    assert KEY not in f"{SecretValue(KEY)}"


@pytest.mark.parametrize("failing", ["write", "fsync", "replace"])
def test_req_2032_03_failed_set_key_keeps_the_old_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    path = key_file(tmp_path, 0o600, "old-key")

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise OSError(28, "No space left on device")

    if failing == "write":
        real_fdopen = os.fdopen

        def fdopen(fd: int, *args: Any, **kwargs: Any) -> Any:
            handle = real_fdopen(fd, *args, **kwargs)
            handle.write = fail
            return handle

        monkeypatch.setattr(cli.os, "fdopen", fdopen)
    else:
        monkeypatch.setattr(cli.os, failing, fail)
    with pytest.raises(OSError, match="No space left on device"):
        cli.write_key_file(str(path), KEY)
    monkeypatch.undo()
    assert path.read_text() == "old-key"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert sorted(item.name for item in tmp_path.iterdir()) == ["admin.key"]


def test_req_2032_03_interrupted_set_key_keeps_the_old_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = key_file(tmp_path, 0o600, "old-key")

    def interrupt(*args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.os, "fsync", interrupt)
    with pytest.raises(KeyboardInterrupt):
        cli.write_key_file(str(path), KEY)
    monkeypatch.undo()
    assert path.read_text() == "old-key"
    assert sorted(item.name for item in tmp_path.iterdir()) == ["admin.key"]


def test_req_2032_03_set_key_replaces_the_file_with_a_new_one(tmp_path: Path) -> None:
    path = key_file(tmp_path, 0o644, "old-key")
    before = os.stat(path).st_ino
    cli.write_key_file(str(path), KEY)
    assert path.read_text() == KEY
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert os.stat(path).st_ino != before
    assert sorted(item.name for item in tmp_path.iterdir()) == ["admin.key"]


def test_req_2032_03_mode_check_is_on_the_opened_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loose = key_file(tmp_path, 0o644)
    real_stat = os.stat

    def stat_says_0600(path: Any, *args: Any, **kwargs: Any) -> Any:
        result = real_stat(path, *args, **kwargs)
        return os.stat_result((stat.S_IFREG | 0o600, *tuple(result)[1:]))

    monkeypatch.setattr(os, "stat", stat_says_0600)
    with pytest.raises(ConfigError, match="has mode 0644; it must be 0600 or 0400"):
        check_key_file_mode(str(loose))
    assert read_key(KeySource("file", file_path=str(loose)), env={}, proxy_for=no_proxy) is None


def test_req_2032_03_key_read_from_the_checked_descriptor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = key_file(tmp_path, 0o600, "checked-key")
    swapped = tmp_path / "swapped.key"
    swapped.write_text("swapped-key")
    swapped.chmod(0o644)
    real_fstat = os.fstat

    def fstat_then_swap(fd: int) -> Any:
        result = real_fstat(fd)
        if swapped.exists():
            os.replace(swapped, path)
        return result

    monkeypatch.setattr(os, "fstat", fstat_then_swap)
    key = read_key(KeySource("file", file_path=str(path)), env={}, proxy_for=no_proxy)
    assert key is not None
    assert key.reveal() == "checked-key"
    assert path.read_text() == "swapped-key"


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_req_2032_03_key_file_must_be_a_regular_file(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "admin.key"
    if kind == "directory":
        path.mkdir(mode=0o700)
    else:
        os.mkfifo(path, 0o600)
    with pytest.raises(ConfigError, match="is not a regular file"):
        check_key_file_mode(str(path))
