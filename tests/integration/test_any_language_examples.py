"""Offline harness for examples/any-language (Wave 1 PR D, KCOS-16).

A real local mock gateway (ThreadingHTTPServer on 127.0.0.1:0) speaks the prepaid HTTP 402 flow, and every example
is executed against it for each runtime installed on the machine:

    GET /p/kas-price                      -> 402 + PAYMENT-REQUIRED (Base64 JSON envelope) + JSON challenge body
    GET /p/kas-price + X-KasGate-Prepaid  -> 200 + X-KasGate-Prepaid-Receipt + X-KasGate-Response-Hash
    GET /v1/receipts/{txid}               -> 200 kasgate-receipt-v1 JSON (404 receipt_not_found otherwise)

curl/bash and python are always executed (a missing interpreter FAILS); node, go, rust (cargo), dotnet, java, php
and ruby are executed when present and skipped with a reason otherwise. No test needs the internet, a funded key, a
database or the real gateway: this file is safe in the offline CI tier.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = REPO_ROOT / "examples" / "any-language"

DEFAULT_GATEWAY = "https://gw-kasgate.dagvault.io"
ENDPOINT = "/p/kas-price"
RECEIPT_SCHEME = "kasgate-receipt-v1"

# language directory -> files that must exist (relative to examples/any-language/<lang>)
LANGUAGE_FILES: dict[str, list[str]] = {
    "curl": ["kasgate-402.sh"],
    "python": ["kasgate_402.py", "example.py"],
    "js-ts": ["kasgate402.mjs", "example.mjs"],
    "go": ["go.mod", "main.go", "kasgate/client.go"],
    "rust": ["Cargo.toml", "Cargo.lock", "src/lib.rs", "src/main.rs"],
    "csharp": ["KasGate402.csproj", "KasGateClient.cs", "Program.cs"],
    "java": ["KasGateClient.java", "KasGateExample.java"],
    "php": ["kasgate402.php", "example.php"],
    "ruby": ["kasgate402.rb", "example.rb"],
}
LANGS = list(LANGUAGE_FILES)
TIER_1 = ["curl", "python", "js-ts", "go", "rust"]
TIER_2 = ["csharp", "java", "php", "ruby"]
# the contract every language must mention in its sources
CONTRACT_STRINGS = [
    "KASGATE_GATEWAY_URL",
    "KASGATE_ENDPOINT_PATH",
    "KASGATE_PREPAID_TOKEN",
    "KASGATE_ENCRYPTED",
    "KASGATE_REQUEST_TARGET",
    DEFAULT_GATEWAY,
    ENDPOINT,
    "PAYMENT-REQUIRED",
    "X-KasGate-Prepaid",
    "X-KasGate-Prepaid-Receipt",
    "X-KasGate-Encrypted",
    "X-KasGate-Request-Target",
    "/v1/receipts/",
    RECEIPT_SCHEME,
]
SOURCE_SUFFIXES = {
    ".sh",
    ".py",
    ".mjs",
    ".go",
    ".rs",
    ".cs",
    ".java",
    ".php",
    ".rb",
    ".toml",
    ".csproj",
    ".mod",
    ".md",
}

DEBIT_ID = "0b6f5c1e-4f0e-4d6a-9a53-2f6f1c9d8e11"


# ------------------------------------------------------------------------------------------------ mock gateway


@dataclass
class Seen:
    method: str
    path: str  # raw request target, still percent-encoded
    headers: dict[str, str]  # lower-cased names


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def b64json(value: Any) -> str:
    return base64.b64encode(canonical(value).encode()).decode()


class _Server(ThreadingHTTPServer):
    daemon_threads = True


@dataclass
class MockGateway:
    """A tiny kasgate gateway: 402 -> prepaid retry -> signed receipt lookup, with knobs for hostile behaviour."""

    challenge_header: bool = (
        True  # False: prepaid-only endpoint, the challenge is only in the JSON body
    )
    debit_id: str = DEBIT_ID  # the receipt id the gateway hands out
    redirect_paid_to: str | None = (
        None  # answer the valid paid retry with a 302 to this URL
    )
    hang_seconds: float = 0.0  # stall the unpaid call
    receipts_enabled: bool = True  # False: GET /v1/receipts/{txid} -> 404
    token: str = field(default="", repr=False)
    nonce: str = field(default_factory=lambda: uuid.uuid4().hex)
    signature: str = "ab" * 64
    seen: list[Seen] = field(default_factory=list)
    receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    _used: set[str] = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _server: _Server | None = None
    base_url: str = ""

    def __post_init__(self) -> None:
        # X-KasGate-Prepaid is Base64(JSON{nonce, signature}); the signature is 128 hex (never a real key here)
        self.token = b64json({"nonce": self.nonce, "signature": self.signature})

    # ---- lifecycle
    def start(self) -> MockGateway:
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                gateway._handle(self)

        self._server = _Server(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    # ---- request handling
    def requests_to(self, prefix: str) -> list[Seen]:
        with self._lock:
            return [s for s in self.seen if s.path.startswith(prefix)]

    def _reply(
        self,
        h: BaseHTTPRequestHandler,
        status: int,
        body: bytes,
        headers: dict[str, str] | None = None,
    ) -> None:
        try:
            h.send_response(status)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                h.send_header(name, value)
            h.end_headers()
            h.wfile.write(body)
        except (
            BrokenPipeError,
            ConnectionResetError,
        ):  # the client gave up (timeout test)
            pass

    def _handle(self, h: BaseHTTPRequestHandler) -> None:
        headers = {k.lower(): v for k, v in h.headers.items()}
        with self._lock:
            self.seen.append(Seen("GET", h.path, headers))
        path = urlsplit(h.path).path
        if path == ENDPOINT:
            self._endpoint(h, headers)
        elif path.startswith("/v1/receipts/"):
            self._receipt(h, unquote(path[len("/v1/receipts/") :]))
        else:
            self._reply(h, 404, b'{"error":"not_found"}')

    def _challenge(self) -> dict[str, Any]:
        terms = {
            "amount": "60000000",
            "asset": "KAS",
            "network": "kaspa:testnet-10",
            "nonce": "n" * 32,
            "expiresAt": "2026-12-11T12:05:00Z",
            "payTo": "kaspatest:mock-merchant-address",
            "platformFee": {
                "feeAmount": "20000000",
                "feeTo": "kaspatest:mock-treasury-address",
            },
            "scheme": "kaspa-exact-v1",
        }
        prepaid = {
            "scheme": "kasgate-prepaid-v1",
            "network": "kaspa:testnet-10",
            "asset": "KAS",
            "amount": "1000000",
            "challengeUrl": f"{self.base_url}/v1/prepaid/challenge",
        }
        return {
            "x402Version": 2,
            "error": "payment_required",
            "resource": {"url": f"{self.base_url}{ENDPOINT}"},
            "accepts": [terms, prepaid],
            **terms,
        }

    def _endpoint(self, h: BaseHTTPRequestHandler, headers: dict[str, str]) -> None:
        sent = headers.get("x-kasgate-prepaid")
        if sent is None:
            if self.hang_seconds:
                time.sleep(self.hang_seconds)
            challenge = self._challenge()
            out = (
                {"PAYMENT-REQUIRED": b64json(challenge)}
                if self.challenge_header
                else {}
            )
            self._reply(h, 402, canonical(challenge).encode(), out)
            return
        with self._lock:
            valid = (
                sent == self.token and self.nonce not in self._used
            )  # a debit nonce is single-use
            if valid:
                self._used.add(self.nonce)
        if not valid:
            self._reply(
                h,
                402,
                b'{"error":"invalid_payment_header","message":"prepaid debit rejected"}',
            )
            return
        if self.redirect_paid_to:
            self._reply(h, 302, b"", {"Location": self.redirect_paid_to})
            return
        body = canonical(
            {"symbol": "KAS", "price_usd": "0.0421", "network": "kaspa:testnet-10"}
        ).encode()
        digest = hashlib.sha256(body).hexdigest()
        receipt: dict[str, Any] = {
            "scheme": RECEIPT_SCHEME,
            "txid": f"prepaid:{DEBIT_ID}",
            "endpoint_slug": "kas-price",
            "key_id": "11" * 32,
            "request_sha256": hashlib.sha256(b"GET\n" + ENDPOINT.encode()).hexdigest(),
            "response_sha256": digest,
            "response_status": 200,
            "settled_at": "2026-12-11T12:00:00.000Z",
            "gateway_signature": "cd" * 64,
        }
        if self.receipts_enabled:
            self.receipts[receipt["txid"]] = receipt
        prepaid_receipt = {
            "debitId": self.debit_id,
            "nonce": self.nonce,
            "amountSompi": "1000000",
            "balanceSompi": "99000000",
            "status": "debited",
            "receipt": receipt,
        }
        self._reply(
            h,
            200,
            body,
            {
                "X-KasGate-Prepaid-Receipt": b64json(prepaid_receipt),
                "X-KasGate-Response-Hash": digest,
            },
        )

    def _receipt(self, h: BaseHTTPRequestHandler, txid: str) -> None:
        receipt = self.receipts.get(txid)
        if receipt is None:
            self._reply(h, 404, b'{"error":"receipt_not_found"}')
        else:
            self._reply(
                h,
                200,
                canonical(receipt).encode(),
                {"Cache-Control": "public, max-age=60"},
            )


class Sink:
    """A second server that must never be contacted (redirect target)."""

    def __init__(self) -> None:
        self.hits: list[Seen] = []
        sink = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                sink.hits.append(
                    Seen(
                        "GET",
                        self.path,
                        {k.lower(): v for k, v in self.headers.items()},
                    )
                )
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = _Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/leak"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def gateway() -> Iterator[MockGateway]:
    mock = MockGateway().start()
    yield mock
    mock.stop()


def make_gateway(**kwargs: Any) -> Iterator[MockGateway]:
    mock = MockGateway(**kwargs).start()
    try:
        yield mock
    finally:
        mock.stop()


# ------------------------------------------------------------------------------------------------ runtimes


@dataclass(frozen=True)
class Command:
    argv: list[str]
    cwd: Path
    env: dict[str, str] = field(default_factory=dict)


_NETWORK_FAILURE = re.compile(
    r"failed to (get|download|fetch|load source)|could not resolve host|couldn't resolve host|"
    r"unable to update|spurious network|NU1301|NU1101|Unable to load the service index|network is unreachable",
    re.IGNORECASE,
)


def _version(argv: list[str]) -> str:
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
    return (done.stdout + done.stderr).strip()


def _build(
    argv: list[str], cwd: Path, env: dict[str, str], what: str, timeout: int = 900
) -> None:
    """Compile an example. A build that fails only because the registry is unreachable skips, anything else fails."""
    done = subprocess.run(
        argv,
        cwd=cwd,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if done.returncode != 0:
        output = (done.stdout + done.stderr)[-3000:]
        if _NETWORK_FAILURE.search(output):
            pytest.skip(f"{what}: dependencies could not be fetched (offline runner?)")
        pytest.fail(f"{what} failed to build:\n{output}")


def _prepare(lang: str, work: Path) -> Command:
    src = EXAMPLES / lang
    if lang == "curl":
        for tool in ("bash", "curl"):
            assert shutil.which(tool), (
                f"{tool} is required for the curl example and must not be skipped"
            )
        return Command(["bash", str(src / "kasgate-402.sh")], src)
    if lang == "python":
        return Command([sys.executable, str(src / "example.py")], src)
    if lang == "js-ts":
        node = shutil.which("node")
        if not node:
            pytest.skip("node is not installed")
        major = int(re.search(r"v(\d+)", _version([node, "--version"])).group(1))  # type: ignore[union-attr]
        if major < 18:
            pytest.skip(f"node {major} < 18 (no built-in fetch)")
        return Command([node, str(src / "example.mjs")], src)
    if lang == "go":
        go = shutil.which("go")
        if not go:
            pytest.skip("go is not installed")
        out = work / "kasgate402-go"
        _build(
            [go, "build", "-o", str(out), "."],
            src,
            {"GOTOOLCHAIN": "local", "GOFLAGS": "-mod=readonly"},
            "go build",
        )
        return Command([str(out)], src)
    if lang == "rust":
        cargo = shutil.which("cargo")
        if not (cargo and shutil.which("rustc")):
            pytest.skip("rustc/cargo are not installed")
        copy = work / "rust-src"
        shutil.copytree(src, copy, ignore=shutil.ignore_patterns("target"))
        target = work / "rust-target"
        _build(
            [cargo, "build", "--locked", "--quiet"],
            copy,
            {"CARGO_TARGET_DIR": str(target)},
            "cargo build",
        )
        return Command([str(target / "debug" / "kasgate402")], copy)
    if lang == "csharp":
        dotnet = shutil.which("dotnet")
        if not dotnet:
            pytest.skip("dotnet is not installed")
        copy = work / "csharp-src"
        shutil.copytree(src, copy, ignore=shutil.ignore_patterns("bin", "obj"))
        env = {
            "DOTNET_CLI_HOME": str(work / "dotnet-home"),
            "DOTNET_NOLOGO": "1",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
        }
        out = work / "csharp-out"
        _build(
            [dotnet, "build", "-c", "Release", "-o", str(out), "--nologo", "-v", "q"],
            copy,
            env,
            "dotnet build",
        )
        return Command([dotnet, str(out / "KasGate402.dll")], copy, env)
    if lang == "java":
        java, javac = shutil.which("java"), shutil.which("javac")
        if not (java and javac):
            pytest.skip("a JDK (java + javac) is not installed")
        classes = work / "java-classes"
        sources = sorted(str(p) for p in src.glob("*.java"))
        _build(
            [javac, "--release", "11", "-Xlint:all", "-d", str(classes), *sources],
            src,
            {},
            "javac",
        )
        return Command([java, "-cp", str(classes), "KasGateExample"], src)
    if lang == "php":
        php = shutil.which("php")
        if not php:
            pytest.skip("php is not installed")
        match = re.search(r"PHP (\d+)\.(\d+)", _version([php, "--version"]))
        if not match or (int(match.group(1)), int(match.group(2))) < (8, 1):
            pytest.skip("php 8.1+ is required")
        return Command([php, str(src / "example.php")], src)
    if lang == "ruby":
        ruby = shutil.which("ruby")
        if not ruby:
            pytest.skip("ruby is not installed")
        match = re.search(r"ruby (\d+)\.(\d+)", _version([ruby, "--version"]))
        if not match or int(match.group(1)) < 3:
            pytest.skip("ruby 3.0+ is required")
        return Command([ruby, str(src / "example.rb")], src)
    raise AssertionError(lang)


class Prepared:
    """Builds each runtime's example once per session and remembers skips."""

    def __init__(self, work: Path) -> None:
        self.work = work
        self.cache: dict[str, Command | BaseException] = {}

    def get(self, lang: str) -> Command:
        if lang not in self.cache:
            try:
                self.cache[lang] = _prepare(lang, self.work)
            except BaseException as exc:  # noqa: BLE001 - remember skips/failures for the other scenarios
                self.cache[lang] = exc
        cached = self.cache[lang]
        if isinstance(cached, BaseException):
            raise cached
        return cached


@pytest.fixture(scope="session")
def prepared(tmp_path_factory: pytest.TempPathFactory) -> Prepared:
    return Prepared(tmp_path_factory.mktemp("any-language"))


@dataclass
class Result:
    code: int
    stdout: str
    stderr: str
    seconds: float

    @property
    def output(self) -> str:
        return self.stdout + "\n" + self.stderr


def run(
    cmd: Command, gateway_url: str, token: str | None, timeout: float = 120, **env: str
) -> Result:
    clean = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("KASGATE_")
        and k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
    }
    clean.update(cmd.env)
    clean["NO_PROXY"] = clean["no_proxy"] = "127.0.0.1,localhost"
    clean["PYTHONDONTWRITEBYTECODE"] = "1"  # keep the source tree clean
    clean["KASGATE_GATEWAY_URL"] = gateway_url
    if token is not None:
        clean["KASGATE_PREPAID_TOKEN"] = token
    clean.update(env)
    started = time.monotonic()
    done = subprocess.run(
        cmd.argv,
        cwd=cmd.cwd,
        env=clean,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return Result(done.returncode, done.stdout, done.stderr, time.monotonic() - started)


def assert_no_leak(result: Result, mock: MockGateway) -> None:
    for secret in (mock.token, mock.signature, mock.nonce):
        assert secret not in result.output, (
            "the prepaid token (or part of it) was printed"
        )


def assert_clean_flow(mock: MockGateway) -> list[Seen]:
    """402 probe -> paid retry -> receipt lookup, nothing else."""
    assert [(s.method, urlsplit(s.path).path) for s in mock.seen] == [
        ("GET", ENDPOINT),
        ("GET", ENDPOINT),
        ("GET", f"/v1/receipts/prepaid%3A{DEBIT_ID}"),
    ], [s.path for s in mock.seen]
    probe, paid, receipt = mock.seen
    assert "x-kasgate-prepaid" not in probe.headers
    assert paid.headers["x-kasgate-prepaid"] == mock.token
    assert "x-kasgate-prepaid" not in receipt.headers, (
        "the token must not be sent to the receipt lookup"
    )
    return mock.seen


# ------------------------------------------------------------------------------------------------ static checks


def _sources(lang: str) -> list[Path]:
    skipped_dirs = {"target", "obj", "bin", "__pycache__"}
    return [
        p
        for p in (EXAMPLES / lang).rglob("*")
        if p.is_file() and not skipped_dirs & set(p.parts) and p.suffix != ".pyc"
    ]


def test_readme_indexes_every_language() -> None:
    readme = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    for lang in LANGS:
        assert f"({lang}/" in readme or f"[{lang}]" in readme or f"{lang}/" in readme, (
            lang
        )
    for tier in ("Tier 1", "Tier 2"):
        assert tier in readme
    for needle in (
        "PAYMENT-REQUIRED",
        "X-KasGate-Prepaid",
        "X-KasGate-Encrypted",
        "X-KasGate-Request-Target",
    ):
        assert needle in readme
    for sdk in ("packages/buyer-sdk", "packages/js-client"):
        assert sdk in readme
    assert "Testnet" in readme or "testnet" in readme


def test_tiers_cover_all_nine_languages() -> None:
    assert sorted(TIER_1 + TIER_2) == sorted(LANGS)
    assert len(LANGS) == 9


@pytest.mark.parametrize("lang", LANGS)
def test_files_exist(lang: str) -> None:
    for name in LANGUAGE_FILES[lang]:
        assert (EXAMPLES / lang / name).is_file(), f"{lang}/{name} is missing"


@pytest.mark.parametrize("lang", LANGS)
def test_sources_carry_the_contract(lang: str) -> None:
    text = "\n".join(
        p.read_text(encoding="utf-8")
        for p in _sources(lang)
        if p.suffix in SOURCE_SUFFIXES and p.name != "Cargo.lock"
    )
    missing = [needle for needle in CONTRACT_STRINGS if needle not in text]
    assert not missing, f"{lang} does not mention {missing}"
    assert "timeout" in text.lower() or "max-time" in text.lower(), (
        f"{lang} sets no explicit HTTP timeout"
    )


def test_example_scripts_are_executable_where_it_matters() -> None:
    assert os.access(EXAMPLES / "curl" / "kasgate-402.sh", os.X_OK)
    first = (
        (EXAMPLES / "curl" / "kasgate-402.sh")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    assert first == "#!/usr/bin/env bash"


MAINNET_ADDRESS = re.compile(r"\bkaspa:[a-z0-9]{20,}")
HARDCODED_TOKEN = re.compile(
    r"KASGATE_PREPAID_TOKEN\s*[=:]\s*[\"']?(?![<$\"'{(])[A-Za-z0-9+/=_-]{16,}"
)
PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:private[_-]?key|secret|mnemonic)\w*\s*[=:]\s*[\"'][^\"']{8,}",
    re.IGNORECASE,
)


def test_no_secrets_mainnet_addresses_or_js_kasgate_io() -> None:
    files = [p for lang in LANGS for p in _sources(lang)] + [EXAMPLES / "README.md"]
    for path in files:
        if path.name == "Cargo.lock" or path.suffix in {".dll", ".exe"}:
            continue
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(EXAMPLES)
        assert "js.kasgate.io" not in text, rel
        assert not MAINNET_ADDRESS.search(text), f"{rel}: mainnet kaspa: address"
        assert not HARDCODED_TOKEN.search(text), f"{rel}: hard-coded prepaid token"
        assert not PRIVATE_KEY.search(text), f"{rel}: looks like a hard-coded secret"


# ------------------------------------------------------------------------------------------------ mock self-test


def test_mock_gateway_speaks_the_402_flow(gateway: MockGateway) -> None:
    import urllib.error
    import urllib.request

    def get(
        path: str, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, str], bytes]:
        request = urllib.request.Request(gateway.base_url + path, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return (
                    response.status,
                    {k.lower(): v for k, v in response.headers.items()},
                    response.read(),
                )
        except urllib.error.HTTPError as exc:
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()

    status, headers, body = get(ENDPOINT)
    assert status == 402
    envelope = json.loads(base64.b64decode(headers["payment-required"]))
    assert envelope["x402Version"] == 2 and envelope["scheme"] == "kaspa-exact-v1"
    assert [a["scheme"] for a in envelope["accepts"]] == [
        "kaspa-exact-v1",
        "kasgate-prepaid-v1",
    ]
    assert json.loads(body)["accepts"] == envelope["accepts"]

    assert get(ENDPOINT, {"X-KasGate-Prepaid": "wrong"})[0] == 402
    status, headers, body = get(ENDPOINT, {"X-KasGate-Prepaid": gateway.token})
    assert status == 200 and json.loads(body)["symbol"] == "KAS"
    assert get(ENDPOINT, {"X-KasGate-Prepaid": gateway.token})[0] == 402, (
        "a debit nonce is single-use"
    )
    prepaid = json.loads(base64.b64decode(headers["x-kasgate-prepaid-receipt"]))
    assert prepaid["debitId"] == DEBIT_ID and prepaid["status"] == "debited"
    assert headers["x-kasgate-response-hash"] == hashlib.sha256(body).hexdigest()

    status, _, body = get(f"/v1/receipts/prepaid%3A{DEBIT_ID}")
    assert status == 200 and json.loads(body)["scheme"] == RECEIPT_SCHEME
    assert get("/v1/receipts/prepaid%3A00000000-0000-0000-0000-000000000000")[0] == 404
    assert get("/v1/receipts/" + "0" * 64)[0] == 404


# ------------------------------------------------------------------------------------------------ live execution


@pytest.mark.parametrize("lang", LANGS)
def test_runs_the_three_step_flow(
    lang: str, prepared: Prepared, gateway: MockGateway
) -> None:
    result = run(prepared.get(lang), gateway.base_url, gateway.token)
    assert result.code == 0, result.output
    seen = assert_clean_flow(gateway)
    for request in seen:  # no Private 402 header unless configured
        assert "x-kasgate-encrypted" not in request.headers
        assert "x-kasgate-request-target" not in request.headers
    out = result.stdout
    assert re.search(r"\[1/3\].*/p/kas-price -> 402", out), out
    assert re.search(
        r"PAYMENT-REQUIRED \(header\): x402Version=2 schemes=kaspa-exact-v1,kasgate-prepaid-v1\s*$",
        out,
        re.MULTILINE,
    ), out
    assert re.search(r"\[2/3\].*/p/kas-price \+ X-KasGate-Prepaid -> 200", out), out
    assert f"txid: prepaid:{DEBIT_ID}" in out
    assert re.search(rf"\[3/3\].*/v1/receipts/prepaid%3A{DEBIT_ID} -> 200", out), out
    assert out.strip().endswith("OK"), out
    assert_no_leak(result, gateway)


@pytest.mark.parametrize("lang", LANGS)
def test_sends_private_402_headers_when_configured(
    lang: str, prepared: Prepared, gateway: MockGateway
) -> None:
    target = "/p/kas-price?probe=1"
    result = run(
        prepared.get(lang),
        gateway.base_url,
        gateway.token,
        KASGATE_ENCRYPTED="1",
        KASGATE_REQUEST_TARGET=target,
    )
    assert result.code == 0, result.output
    probe, paid, receipt = assert_clean_flow(gateway)
    for request in (probe, paid):
        assert request.headers["x-kasgate-encrypted"] == "1"
        assert request.headers["x-kasgate-request-target"] == target
    assert "x-kasgate-encrypted" not in receipt.headers
    assert_no_leak(result, gateway)


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("value", ["true", "TRUE"])
def test_encrypted_accepts_true_and_sends_exactly_one(
    lang: str, value: str, prepared: Prepared, gateway: MockGateway
) -> None:
    result = run(
        prepared.get(lang), gateway.base_url, gateway.token, KASGATE_ENCRYPTED=value
    )
    assert result.code == 0, result.output
    probe, paid, _ = assert_clean_flow(gateway)
    assert (
        probe.headers["x-kasgate-encrypted"]
        == paid.headers["x-kasgate-encrypted"]
        == "1"
    )


@pytest.mark.parametrize("lang", LANGS)
def test_encrypted_off_values_send_nothing(
    lang: str, prepared: Prepared, gateway: MockGateway
) -> None:
    result = run(
        prepared.get(lang), gateway.base_url, gateway.token, KASGATE_ENCRYPTED="0"
    )
    assert result.code == 0, result.output
    assert all(
        "x-kasgate-encrypted" not in s.headers for s in assert_clean_flow(gateway)
    )


@pytest.mark.parametrize("lang", LANGS)
def test_custom_endpoint_path(
    lang: str, prepared: Prepared, gateway: MockGateway
) -> None:
    result = run(
        prepared.get(lang),
        gateway.base_url + "/",
        gateway.token,
        KASGATE_ENDPOINT_PATH="p/kas-price",
    )
    assert result.code == 0, (
        result.output
    )  # trailing slash on the base and a missing leading slash are both normalised
    assert_clean_flow(gateway)


@pytest.mark.parametrize("lang", LANGS)
def test_prepaid_only_challenge_without_header_is_read_from_the_body(
    lang: str, prepared: Prepared
) -> None:
    for mock in make_gateway(challenge_header=False):
        result = run(prepared.get(lang), mock.base_url, mock.token)
        assert result.code == 0, result.output
        assert "PAYMENT-REQUIRED (body)" in result.stdout, result.stdout
        assert_clean_flow(mock)


@pytest.mark.parametrize("lang", LANGS)
def test_missing_token_stops_after_the_402_with_exit_2(
    lang: str, prepared: Prepared, gateway: MockGateway
) -> None:
    result = run(prepared.get(lang), gateway.base_url, None)
    assert result.code == 2, result.output
    assert "KASGATE_PREPAID_TOKEN" in result.stderr
    assert "-> 402" in result.stdout
    assert [urlsplit(s.path).path for s in gateway.seen] == [ENDPOINT]


@pytest.mark.parametrize("lang", LANGS)
def test_rejected_token_fails_with_exit_1_and_no_receipt_lookup(
    lang: str, prepared: Prepared, gateway: MockGateway
) -> None:
    wrong = b64json({"nonce": "f" * 32, "signature": "ee" * 64})
    result = run(prepared.get(lang), gateway.base_url, wrong)
    assert result.code == 1, result.output
    assert not gateway.requests_to("/v1/receipts/")
    assert wrong not in result.output and "ee" * 64 not in result.output


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize(
    "bad_id",
    [
        "../../../etc/passwd",
        "0b6f5c1e-4f0e-4d6a-9a53-2f6f1c9d8e11/../../admin",
        "x?y=1#frag",
        "%2e%2e%2fadmin",
    ],
)
def test_hostile_receipt_id_is_never_put_in_a_url(
    lang: str, bad_id: str, prepared: Prepared
) -> None:
    for mock in make_gateway(debit_id=bad_id):
        result = run(prepared.get(lang), mock.base_url, mock.token)
        assert result.code == 1, result.output
        assert not mock.requests_to("/v1/receipts/"), [s.path for s in mock.seen]
        assert "unexpected format" in result.stderr, result.stderr
        assert_no_leak(result, mock)


@pytest.mark.parametrize("lang", LANGS)
def test_redirects_are_not_followed(lang: str, prepared: Prepared) -> None:
    sink = Sink()
    try:
        for mock in make_gateway(redirect_paid_to=sink.url):
            result = run(prepared.get(lang), mock.base_url, mock.token)
            assert result.code == 1, result.output
            assert not sink.hits, "the prepaid token was sent to a redirect target"
            assert_no_leak(result, mock)
    finally:
        sink.stop()


@pytest.mark.parametrize("lang", LANGS)
def test_missing_receipt_fails_with_exit_1(lang: str, prepared: Prepared) -> None:
    for mock in make_gateway(receipts_enabled=False):
        result = run(prepared.get(lang), mock.base_url, mock.token)
        assert result.code == 1, result.output
        assert "404" in result.stderr, result.stderr
        assert_no_leak(result, mock)


@pytest.mark.parametrize("lang", LANGS)
def test_http_timeout_is_enforced(lang: str, prepared: Prepared) -> None:
    for mock in make_gateway(hang_seconds=8):
        result = run(
            prepared.get(lang), mock.base_url, mock.token, KASGATE_TIMEOUT_SECONDS="1"
        )
        assert result.code == 1, result.output
        assert result.seconds < 7.5, (
            f"took {result.seconds:.1f}s, the 1s timeout was not applied"
        )


@pytest.mark.parametrize("lang", LANGS)
def test_refuses_cleartext_http_to_a_remote_host(
    lang: str, prepared: Prepared, gateway: MockGateway
) -> None:
    result = run(prepared.get(lang), "http://example.com", gateway.token)
    assert result.code == 2, result.output
    assert "https://" in result.stderr
    assert not gateway.seen
    assert_no_leak(result, gateway)
