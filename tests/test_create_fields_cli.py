"""`create-fields` against a fake ERPNext served over HTTP."""

import os
import threading
from collections.abc import Callable, Iterator
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from custom_field_site import ALL_FIELDS, DUPLICATE_BODY, FakeSite, stored_row

from shopify_erpnext_connector import cli
from shopify_erpnext_connector.erpnext import CONNECTOR_KEY_FIELD

ADMIN_KEY = "test-admin-key"
ADMIN_SECRET = "test-admin-secret"
USAGE_ERROR = 2


class Served:
    """A FakeSite behind a local HTTP server; the site can be swapped, or
    every request answered by `override` instead."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.site = FakeSite()
        self.override: Callable[[httpx.Request], httpx.Response] | None = None


@pytest.fixture
def erpnext() -> Iterator[Served]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    served = Served(f"http://127.0.0.1:{server.server_port}")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            request = httpx.Request(
                self.command,
                served.url + self.path,
                headers=dict(self.headers.items()),
                content=self.rfile.read(length),
            )
            response = (served.override or served.site)(request)
            body = response.read()
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

        def log_message(self, format: str, *args: object) -> None:
            pass

    server.RequestHandlerClass = Handler
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield served
    server.shutdown()
    server.server_close()


@pytest.fixture
def key_files(tmp_path: Path) -> tuple[Path, Path]:
    key = tmp_path / "admin_api_key"
    secret = tmp_path / "admin_api_secret"
    key.write_text(ADMIN_KEY + "\n")
    secret.write_text(ADMIN_SECRET + "\n")
    return key, secret


@pytest.fixture
def remote(monkeypatch: pytest.MonkeyPatch) -> FakeSite:
    """A FakeSite answering every request the CLI sends, whatever its host."""
    site = FakeSite()

    def send(
        _client: httpx.Client, request: httpx.Request, **_options: object
    ) -> httpx.Response:
        return site(request)

    monkeypatch.setattr(httpx.Client, "send", send)
    return site


def create(
    capsys: pytest.CaptureFixture[str],
    url: str,
    key_files: tuple[Path, Path],
    *options: str,
) -> tuple[int, list[str], str]:
    key, secret = key_files
    code = cli.main(
        [
            "create-fields",
            "--erpnext-url",
            url,
            "--api-key-file",
            str(key),
            "--api-secret-file",
            str(secret),
            *options,
        ]
    )
    out, err = capsys.readouterr()
    assert ADMIN_KEY not in out + err
    assert ADMIN_SECRET not in out + err
    return code, out.splitlines(), err


def test_a_fresh_site_gets_every_field(
    erpnext: Served,
    key_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, lines, err = create(capsys, erpnext.url, key_files)

    assert code == os.EX_OK
    assert lines == [f"{doctype} {field}: created" for doctype, field in ALL_FIELDS]
    assert err == ""
    assert len(erpnext.site.rows) == len(ALL_FIELDS)


def test_requests_carry_the_keys_from_the_files(
    erpnext: Served,
    key_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    create(capsys, erpnext.url, key_files)

    expected = f"token {ADMIN_KEY}:{ADMIN_SECRET}"
    assert {r.headers.get("Authorization") for r in erpnext.site.requests} == {expected}


def test_a_site_with_every_field_is_left_alone(
    erpnext: Served,
    key_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    erpnext.site = FakeSite([stored_row(d, f) for d, f in ALL_FIELDS])

    code, lines, _err = create(capsys, erpnext.url, key_files)

    assert code == os.EX_OK
    assert lines == [f"{doctype} {field}: exists" for doctype, field in ALL_FIELDS]
    assert erpnext.site.inserts == []


def test_a_differing_field_is_reported_with_its_differences(
    erpnext: Served,
    key_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    erpnext.site = FakeSite(
        [stored_row("Sales Order", "shopify_order_id", fieldtype="Data")]
    )

    code, lines, _err = create(capsys, erpnext.url, key_files)

    assert code == os.EX_OK
    assert (
        "Sales Order shopify_order_id: exists, differs: fieldtype is Data,"
        " not Small Text"
    ) in lines


def test_a_refused_create_fails_the_run_after_trying_the_rest(
    erpnext: Served,
    key_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    refusal = httpx.Response(HTTPStatus.EXPECTATION_FAILED, json=DUPLICATE_BODY)
    erpnext.site = FakeSite(refuse={("Customer", CONNECTOR_KEY_FIELD): refusal})

    code, lines, err = create(capsys, erpnext.url, key_files)

    assert code == cli.EXIT_FAILURE
    assert (
        f"Customer {CONNECTOR_KEY_FIELD}: failed: Duplicate values in Connector Key"
    ) in lines
    assert len([line for line in lines if line.endswith(": created")]) == (
        len(ALL_FIELDS) - 1
    )
    assert "1 field could not be created" in err


def test_an_unknown_create_is_told_apart_from_a_refused_one(
    erpnext: Served,
    key_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    refusal = httpx.Response(HTTPStatus.EXPECTATION_FAILED, json=DUPLICATE_BODY)
    lost = httpx.Response(HTTPStatus.SERVICE_UNAVAILABLE, text="unavailable")
    erpnext.site = FakeSite(
        refuse={
            ("Customer", CONNECTOR_KEY_FIELD): refusal,
            ("Address", CONNECTOR_KEY_FIELD): lost,
            ("Sales Order", CONNECTOR_KEY_FIELD): lost,
        }
    )

    code, lines, err = create(capsys, erpnext.url, key_files)

    assert code == cli.EXIT_FAILURE
    assert (
        f"Address {CONNECTOR_KEY_FIELD}: unknown: POST 127.0.0.1"
        " /api/resource/Custom Field 503; it may have been created; run"
        " create-fields again to check"
    ) in lines
    assert (
        "1 field could not be created; 2 fields have an unknown outcome, run"
        " create-fields again to check"
    ) in err


def test_an_unknown_create_alone_fails_the_run(
    erpnext: Served,
    key_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    lost = httpx.Response(HTTPStatus.SERVICE_UNAVAILABLE, text="unavailable")
    erpnext.site = FakeSite(refuse={("Address", CONNECTOR_KEY_FIELD): lost})

    code, _lines, err = create(capsys, erpnext.url, key_files)

    assert code == cli.EXIT_FAILURE
    assert "could not be created" not in err
    assert "1 field has an unknown outcome, run create-fields again to check" in err


def test_a_create_that_committed_before_a_5xx_is_reported_created(
    erpnext: Served,
    key_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    field = ("Address", CONNECTOR_KEY_FIELD)
    lost = httpx.Response(HTTPStatus.BAD_GATEWAY, text="Bad Gateway")
    erpnext.site = FakeSite(refuse={field: lost}, commit_refused=frozenset({field}))

    code, lines, err = create(capsys, erpnext.url, key_files)

    assert code == os.EX_OK
    assert f"Address {CONNECTOR_KEY_FIELD}: created" in lines
    assert err == ""


def test_a_refused_lookup_is_reported_and_nothing_created(
    erpnext: Served,
    key_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(HTTPStatus.FORBIDDEN, json={})

    erpnext.override = refuse

    code, lines, err = create(capsys, erpnext.url, key_files)

    assert code == cli.EXIT_FAILURE
    assert lines == []
    assert "403" in err


def test_an_unreachable_erpnext_is_reported(
    key_files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    url = f"http://127.0.0.1:{server.server_port}"
    server.server_close()

    code, _lines, err = create(capsys, url, key_files)

    assert code == cli.EXIT_FAILURE
    assert "ConnectError" in err


@pytest.mark.parametrize(
    "url",
    [
        "erpnext.example.com",
        "ftp://erpnext.example.com",
        "https://x/api",
        "https://[v1.example]",
    ],
)
def test_a_url_that_is_not_a_base_url_is_refused(
    url: str, key_files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _lines, err = create(capsys, url, key_files)

    assert code == cli.EXIT_FAILURE
    assert "--erpnext-url must be an http(s) base URL" in err


def test_a_url_carrying_credentials_is_refused_without_echoing_them(
    erpnext: Served, key_files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    url = erpnext.url.replace("http://", "http://user:test-password@")

    code, _lines, err = create(capsys, url, key_files)

    assert code == cli.EXIT_FAILURE
    assert (
        "--erpnext-url must not carry credentials; they belong in secret files" in err
    )
    assert "test-password" not in err
    assert erpnext.site.requests == []


def test_plain_http_to_another_host_is_refused_before_any_request(
    remote: FakeSite, key_files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _lines, err = create(capsys, "http://erpnext.example.com", key_files)

    assert code == cli.EXIT_FAILURE
    assert "unencrypted" in err
    assert "--allow-http" in err
    assert remote.requests == []


def test_plain_http_to_another_host_is_sent_with_allow_http(
    remote: FakeSite, key_files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _lines, err = create(
        capsys, "http://erpnext.example.com", key_files, "--allow-http"
    )

    assert code == os.EX_OK
    assert err == ""
    assert {request.url.host for request in remote.requests} == {"erpnext.example.com"}


@pytest.mark.parametrize(
    "url", ["http://localhost:8000", "http://127.0.0.1:8000", "http://[::1]:8000"]
)
def test_plain_http_to_this_machine_needs_no_flag(
    url: str,
    remote: FakeSite,
    key_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, _lines, err = create(capsys, url, key_files)

    assert code == os.EX_OK
    assert err == ""
    assert remote.requests != []


def test_a_missing_key_file_is_named_before_any_request(
    erpnext: Served, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = tmp_path / "admin_api_secret"
    secret.write_text(ADMIN_SECRET)
    missing = tmp_path / "absent"

    code, _lines, err = create(capsys, erpnext.url, (missing, secret))

    assert code == cli.EXIT_FAILURE
    assert str(missing) in err
    assert erpnext.site.requests == []


def test_a_key_a_header_cannot_carry_is_refused_without_echoing_it(
    erpnext: Served, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key = tmp_path / "admin_api_key"
    key.write_text("test-admin key")
    secret = tmp_path / "admin_api_secret"
    secret.write_text(ADMIN_SECRET)

    code, _lines, err = create(capsys, erpnext.url, (key, secret))

    assert code == cli.EXIT_FAILURE
    assert str(key) in err
    assert "test-admin key" not in err
    assert erpnext.site.requests == []


@pytest.mark.parametrize("missing", ["--api-key-file", "--api-secret-file"])
def test_the_keys_come_only_from_files(
    missing: str,
    monkeypatch: pytest.MonkeyPatch,
    key_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ERPNEXT_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("ERPNEXT_API_SECRET", ADMIN_SECRET)
    key, secret = key_files
    argv = {
        "--erpnext-url": "https://erpnext.example.com",
        "--api-key-file": str(key),
        "--api-secret-file": str(secret),
    }
    del argv[missing]

    with pytest.raises(SystemExit) as exit_info:
        cli.main(["create-fields", *(part for pair in argv.items() for part in pair)])

    assert exit_info.value.code == USAGE_ERROR
    assert missing in capsys.readouterr().err


@pytest.mark.parametrize("option", [["--env", "staging"], ["--json"]])
def test_connector_options_are_refused(
    option: list[str],
    key_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    key, secret = key_files
    with pytest.raises(SystemExit) as exit_info:
        cli.main(
            [
                *option,
                "create-fields",
                "--erpnext-url",
                "https://erpnext.example.com",
                "--api-key-file",
                str(key),
                "--api-secret-file",
                str(secret),
            ]
        )

    assert exit_info.value.code == USAGE_ERROR
    assert "create-fields" in capsys.readouterr().err
