"""The user docs name every CLI command and flag, config key, metric and
problem kind the code defines.

A name counts as documented when it appears as a whole word inside inline code
or a code block of README.md or docs/*.md; prose words such as "status" or
"report" do not count. A subcommand must appear after its parent command, as
in `problems show`.
"""

import argparse
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from erpnext_documents import FakeDocuments, fake_erpnext
from helpers import FakeWorker, make_config

from shopify_erpnext_connector.api import ApiServer
from shopify_erpnext_connector.cli import _parser
from shopify_erpnext_connector.config import _SCHEMA, ApiConfig, Secret, _Schema
from shopify_erpnext_connector.problems import ProblemKind
from shopify_erpnext_connector.store import open_store

ROOT = Path(__file__).parent.parent
DOC_PATHS = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
CODE = re.compile(r"```.*?```|`[^`\n]+`", re.DOTALL)
METRIC_TYPE = re.compile(r"^# TYPE (\S+) ", re.MULTILINE)
METRICS_TOKEN = "test-metrics-token"
AUTH_HEADER = "Authorization"
HELP_FLAG = "--help"


@pytest.fixture(scope="module")
def docs_code() -> str:
    text = "\n".join(path.read_text(encoding="utf-8") for path in DOC_PATHS)
    return "\n".join(CODE.findall(text))


def assert_documented(
    category: str, names: Iterable[str], docs_code: str, not_after: str = r"\w-"
) -> None:
    """Each name must appear in code with none of the `not_after` characters
    (a regex character class body) just before it."""
    missing = sorted(
        str(name)
        for name in set(names)
        if not re.search(rf"(?<![{not_after}]){re.escape(name)}(?![\w-])", docs_code)
    )
    assert not missing, (
        f"{category} not named in code in README.md or docs/*.md: " + ", ".join(missing)
    )


def cli_names(
    parser: argparse.ArgumentParser, command: tuple[str, ...] = ()
) -> Iterator[str]:
    """Every command as its full path, such as `problems show`, and every flag."""
    for action in parser._actions:
        yield from (
            option
            for option in action.option_strings
            if option.startswith("--") and option != HELP_FLAG
        )
        if isinstance(action, argparse._SubParsersAction):
            for name, subparser in action.choices.items():
                path = (*command, name)
                yield " ".join(path)
                yield from cli_names(subparser, path)


def config_keys(schema: _Schema, prefix: str = "") -> Iterator[str]:
    """Every dotted leaf key; a table whose keys are data counts as one key."""
    for key, value in schema.items():
        if isinstance(value, Mapping):
            yield from config_keys(value, f"{prefix}{key}.")
        else:
            yield prefix + key


def metric_names(tmp_path: Path) -> list[str]:
    store_path = tmp_path / "connector.sqlite3"
    open_store(store_path).close()
    config = make_config()
    config = replace(
        config,
        store_path=store_path,
        api=ApiConfig(port=0),
        secrets=replace(config.secrets, metrics_token=Secret(METRICS_TOKEN)),
    )
    server = ApiServer(config, FakeWorker(), fake_erpnext(config, FakeDocuments()))
    server.start()
    try:
        response = httpx.get(
            f"http://127.0.0.1:{server.port}/metrics",
            headers={AUTH_HEADER: f"Bearer {METRICS_TOKEN}"},
        )
    finally:
        server.close()
    response.raise_for_status()
    return METRIC_TYPE.findall(response.text)


def test_docs_name_every_cli_command_and_flag(docs_code: str) -> None:
    # Not after "/": an API route such as `/status` does not document the
    # CLI command of the same name.
    assert_documented(
        "CLI commands and flags", cli_names(_parser()), docs_code, not_after=r"\w/-"
    )


def test_docs_name_every_config_key(docs_code: str) -> None:
    assert_documented("config keys", config_keys(_SCHEMA), docs_code)


def test_docs_name_every_metric(docs_code: str, tmp_path: Path) -> None:
    names = metric_names(tmp_path)

    assert names
    assert_documented("metrics", names, docs_code)


def test_docs_name_every_problem_and_notice_kind(docs_code: str) -> None:
    assert_documented("problem and notice kinds", ProblemKind, docs_code)
