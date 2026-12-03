"""Command line: serve (default), run, refetch --from YYYY-MM-DD, set-key."""

import argparse
import contextlib
import logging
import os
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta

from finops_anthropic_import_agent.config import AgentConfig, load_config, parse_day
from finops_anthropic_import_agent.errors import ConfigError
from finops_anthropic_import_agent.masking import install_log_masking, mask
from finops_anthropic_import_agent.run import ClientFactory, KeyReader, run_once
from finops_anthropic_import_agent.scheduler import serve
from finops_anthropic_import_agent.secrets import SOURCE_FILE, check_key_file_mode
from finops_anthropic_import_agent.storage import Storage, validate_endpoint

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def build_storage(config: AgentConfig) -> Storage:
    return Storage(
        config.bucket,
        proxy=config.proxy_for(config.bucket.endpoint_url),
        ca_bundle=config.ca_bundle,
        validator=validate_endpoint,
    )


def write_key_file(path: str, key: str) -> None:
    """Store the key in `path` with mode 0600, replacing the file in one step.

    The key goes to a new 0600 file in the same directory, which then replaces `path`; a failed or interrupted write
    leaves the old key file as it was.
    """
    directory = os.path.dirname(os.path.abspath(path))
    fd, temporary = tempfile.mkstemp(prefix=".admin-key-", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="finops-anthropic-import-agent")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("serve", help="run at start, then once a day at the run time (default)")
    commands.add_parser("run", help="run once and exit")
    refetch = commands.add_parser("refetch", help="one-off run that fetches every month from a date again")
    refetch.add_argument("--from", dest="refetch_from", required=True, metavar="YYYY-MM-DD")
    commands.add_parser("set-key", help="read the Admin API key from stdin, store it in the key file, start a run")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    now: Clock = _utc_now,
    sleep: Callable[[float], None] = time.sleep,
    stdin_text: Callable[[], str] | None = None,
    storage_factory: Callable[[AgentConfig], Storage] = build_storage,
    make_client: ClientFactory | None = None,
    key_reader: KeyReader | None = None,
    max_runs: int | None = None,
) -> int:
    install_log_masking()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    args = _parser().parse_args(argv)
    command = args.command or "serve"
    environment = os.environ if env is None else env
    try:
        return _dispatch(
            command, args, environment, now, sleep, stdin_text, storage_factory, make_client, key_reader, max_runs
        )
    except ConfigError as exc:
        print(f"invalid configuration: {mask(str(exc))}", file=sys.stderr)
        return 2


def _dispatch(
    command: str,
    args: argparse.Namespace,
    env: Mapping[str, str],
    now: Clock,
    sleep: Callable[[float], None],
    stdin_text: Callable[[], str] | None,
    storage_factory: Callable[[AgentConfig], Storage],
    make_client: ClientFactory | None,
    key_reader: KeyReader | None,
    max_runs: int | None,
) -> int:
    today = now().date()
    refetch_from: date | None = None
    if command == "refetch":
        requested = parse_day(args.refetch_from, "--from")
        if requested > today - timedelta(days=1):
            raise ConfigError("--from must not be after yesterday (UTC)")
        refetch_from = requested
    if command == "set-key":
        config = load_config(env, today, check_key_file=False, force_file_source=True)
        key = (stdin_text or sys.stdin.read)().strip()
        if not key:
            raise ConfigError("set-key reads the Admin API key from stdin; it was empty")
        write_key_file(config.key_source.file_path, key)
    else:
        config = load_config(env, today)

    storage = storage_factory(config)

    def run() -> int:
        result = run_once(
            config, storage, now=now, refetch_from=refetch_from, make_client=make_client, key_reader=key_reader
        )
        return 0 if result.error is None else 1

    if command == "serve":

        def check() -> None:
            if config.key_source.kind == SOURCE_FILE:
                check_key_file_mode(config.key_source.file_path)

        serve(run_time=config.run_time, run=run, check=check, now=now, sleep=sleep, max_runs=max_runs)
        return 0
    return run()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
