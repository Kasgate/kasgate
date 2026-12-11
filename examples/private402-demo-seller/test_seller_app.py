"""Local tests for the demo seller. A throwaway key is generated per test (tmp_path); no real key is read or printed.

    PYTHONDONTWRITEBYTECODE=1 python -m pytest -q
BUYER_SDK_DIR defaults to ../../packages/buyer-sdk relative to this file.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

HERE = Path(__file__).resolve().parent
SDK = os.environ.get("BUYER_SDK_DIR", str(HERE.parents[1] / "packages" / "buyer-sdk"))
sys.path.insert(0, SDK)
sys.path.insert(0, str(HERE))

from kasgate_client.private402 import InnerMessage, open_response, seal_request  # noqa: E402
from kasgate_client.private_seller import SellerKey  # noqa: E402

import seller_app  # noqa: E402

TARGET = "/p/demo/echo?a=1&b=%2F"
SECRET_TEXT = "buyer-secret-note-for-the-test"


@pytest.fixture
def key_path(tmp_path: Path) -> Path:
    path = tmp_path / "seller.key"
    SellerKey.generate_file(path)
    return path


@pytest.fixture
def app(key_path: Path):
    return seller_app.create_app(key_path)


def client_for(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://seller.test")


async def test_private_round_trip_through_the_helper(app) -> None:
    sealed = seal_request(
        app.info,
        "POST",
        TARGET,
        InnerMessage(body=json.dumps({"note": SECRET_TEXT}).encode(), content_type="application/json"),
    )
    headers = {
        "content-type": "application/kasgate-encrypted+json",
        "x-kasgate-encrypted": "1",
        "x-kasgate-request-target": TARGET,
        "x-kasgate-private-index": "7",
    }
    async with client_for(app) as http:
        response = await http.post("/echo?a=1&b=%2F", content=sealed.envelope, headers=headers)
    assert response.status_code == 200
    assert response.headers["x-kasgate-encrypted"] == "1"
    assert response.headers["content-type"] == "application/kasgate-encrypted+json"
    assert SECRET_TEXT.encode() not in response.content  # the wire never shows the plaintext
    inner = open_response(sealed, 200, response.content)
    assert inner.content_type == "application/json"
    echoed = json.loads(inner.body)
    assert echoed["method"] == "POST" and echoed["path"] == "/echo"
    assert echoed["json"] == {"note": SECRET_TEXT}
    assert echoed["query_params"] == {"a": ["1"], "b": ["/"]}
    assert echoed["headers"]["x-kasgate-private-index"] == "7"
    assert echoed["headers"]["x-kasgate-request-target"] == TARGET


async def test_private_get_without_body_round_trips(app) -> None:
    sealed = seal_request(app.info, "GET", "/p/demo/echo?x=1", InnerMessage(body=b"", content_type=None))
    headers = {"x-kasgate-encrypted": "1", "x-kasgate-request-target": "/p/demo/echo?x=1"}
    async with client_for(app) as http:
        response = await http.request("GET", "/echo?x=1", content=sealed.envelope, headers=headers)
    assert response.status_code == 200
    echoed = json.loads(open_response(sealed, 200, response.content).body)
    assert echoed["method"] == "GET" and echoed["body_bytes"] == 0 and echoed["query"] == "x=1"


async def test_plaintext_request_passes_through_untouched(app) -> None:
    async with client_for(app) as http:
        response = await http.post("/echo?a=1", json={"note": SECRET_TEXT})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert "x-kasgate-encrypted" not in response.headers  # not an envelope
    echoed = response.json()  # readable without any key: normal JSON
    assert echoed["method"] == "POST" and echoed["path"] == "/echo" and echoed["query"] == "a=1"
    assert echoed["json"] == {"note": SECRET_TEXT} and echoed["body"] == '{"note":"' + SECRET_TEXT + '"}'
    assert echoed["headers"].get("content-type") == "application/json"


async def test_plaintext_get_and_other_status_codes_are_unchanged(app) -> None:
    async with client_for(app) as http:
        get = await http.get("/echo?q=hello")
        missing = await http.get("/nope")
        too_big = await http.post("/echo", content=b"x" * (seller_app.MAX_ECHO_BODY_BYTES + 1))
    assert get.status_code == 200 and get.json()["query_params"] == {"q": ["hello"]}
    assert missing.status_code == 404 and "x-kasgate-encrypted" not in missing.headers
    assert too_big.status_code == 413 and too_big.json()["error"] == "request_too_large"


@pytest.mark.parametrize("value", ["yes", "true", "0", "1 ", ""])
async def test_non_strict_encrypted_header_values_are_plaintext(app, value: str) -> None:
    async with client_for(app) as http:
        response = await http.post("/echo", json={"a": 1}, headers={"x-kasgate-encrypted": value})
    assert response.status_code == 200 and response.json()["json"] == {"a": 1}
    assert "x-kasgate-encrypted" not in response.headers


async def test_healthz_is_plaintext_and_publishes_only_public_values(app, key_path: Path) -> None:
    async with client_for(app) as http:
        response = await http.get("/healthz")
    body = response.json()
    assert response.status_code == 200 and body["status"] == "ok"
    assert body["private402"] == {"v": 1, "pubkey": app.key.pubkey, "kid": app.key.kid}
    assert key_path.read_text().strip() not in response.text  # the private key never appears


async def test_encrypted_request_without_a_target_header_is_refused(app) -> None:
    sealed = seal_request(app.info, "POST", TARGET, InnerMessage(body=b"{}", content_type="application/json"))
    async with client_for(app) as http:
        response = await http.post("/echo", content=sealed.envelope, headers={"x-kasgate-encrypted": "1"})
    assert response.status_code == 400 and response.json()["error"] == "private_request_target_missing"


def test_key_file_must_be_private_and_error_never_shows_contents(tmp_path: Path) -> None:
    path = tmp_path / "loose.key"
    SellerKey.generate_file(path)
    path.chmod(0o644)
    with pytest.raises(Exception) as caught:
        seller_app.create_app(path)
    assert path.read_text().strip() not in str(caught.value)


def test_gen_keys_prints_only_public_values(tmp_path: Path) -> None:
    seller_file, hd_file = tmp_path / "s.key", tmp_path / "hd.seed"
    env = {**os.environ, "PYTHONPATH": SDK, "PYTHONDONTWRITEBYTECODE": "1"}
    out = subprocess.run(
        [sys.executable, str(HERE / "gen_keys.py"), "seller-key", str(seller_file)],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    ).stdout
    assert seller_file.read_text().strip() not in out and oct(seller_file.stat().st_mode & 0o777) == "0o600"
    assert f"private_pubkey: {SellerKey.from_file(seller_file).pubkey}" in out
    out2 = subprocess.run(
        [sys.executable, str(HERE / "gen_keys.py"), "hd-account", str(hd_file)],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    ).stdout
    assert out2.startswith(("private_hd_xpub: ktub", "private_hd_xpub: kpub"))
    assert (
        not any(word in out2 for word in hd_file.read_text().split()) and oct(hd_file.stat().st_mode & 0o777) == "0o600"
    )
    (tmp_path / "xpub.txt").write_text(out2)
    refuse = subprocess.run(
        [sys.executable, str(HERE / "gen_keys.py"), "seller-key", str(seller_file)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert refuse.returncode != 0  # never overwrites
