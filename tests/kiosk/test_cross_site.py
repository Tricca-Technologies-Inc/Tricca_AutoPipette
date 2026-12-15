"""The kiosk refuses requests from other web sites.

It has no authentication: binding loopback is its only protection
(ADR-0002). That doesn't stop a web page open in a browser on the same
machine. A form can POST to a body-less route such as ``/home`` with no
CORS preflight, and DNS rebinding lets a page reach the kiosk under the
page's own host name. So the kiosk answers only to its own host names, and
refuses a state-changing request whose ``Origin`` is another site.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from autopipette_kiosk import main as kiosk_main


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(kiosk_main, "_control_client", None)
    return TestClient(kiosk_main.app, base_url="http://127.0.0.1:8000")


def test_a_foreign_host_is_refused(client: TestClient) -> None:
    response = client.get("/status", headers={"host": "evil.example"})

    assert response.status_code == 400


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost:8000", "localhost"])
def test_its_own_host_names_are_served(client: TestClient, host: str) -> None:
    assert client.get("/status", headers={"host": host}).status_code == 200


def test_a_cross_site_post_is_refused(client: TestClient) -> None:
    response = client.post("/home", headers={"origin": "http://evil.example"})

    assert response.status_code == 403


def test_another_local_port_is_another_site(client: TestClient) -> None:
    response = client.post("/home", headers={"origin": "http://127.0.0.1:3000"})

    assert response.status_code == 403


def test_a_same_origin_post_gets_through(client: TestClient) -> None:
    response = client.post("/home", headers={"origin": "http://127.0.0.1:8000"})

    assert response.status_code == 503  # past the check, to the missing daemon


def test_a_post_with_no_origin_gets_through(client: TestClient) -> None:
    # curl and scripts send no Origin; only browsers do.
    assert client.post("/home").status_code == 503


# ── LAN host names behind the rig's proxy (issue #384) ──────────────────────
def test_a_configured_host_is_served(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        kiosk_main, "ALLOWED_HOSTS", kiosk_main.ALLOWED_HOSTS | {"nick.local"}
    )

    assert client.get("/status", headers={"host": "nick.local"}).status_code == 200


def test_an_https_origin_on_its_own_host_gets_through(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Behind a TLS-terminating proxy the kiosk sees http, the browser https.
    monkeypatch.setattr(
        kiosk_main, "ALLOWED_HOSTS", kiosk_main.ALLOWED_HOSTS | {"nick.tricca.ca"}
    )

    response = client.post(
        "/home",
        headers={"host": "nick.tricca.ca", "origin": "https://nick.tricca.ca"},
    )

    assert response.status_code == 503


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, {"127.0.0.1", "localhost"}),
        ("", {"127.0.0.1", "localhost"}),
        (
            " nick , nick.local,192.168.0.111 ",
            {"127.0.0.1", "localhost", "nick", "nick.local", "192.168.0.111"},
        ),
    ],
)
def test_allowed_hosts_come_from_the_environment(
    value: str | None, expected: set[str]
) -> None:
    assert kiosk_main.allowed_hosts(value) == expected


@pytest.mark.parametrize(
    ("url", "host", "expected"),
    [
        # Through the proxy: the browser's host, the stream's own port.
        (
            "http://localhost/webcam/?action=stream",
            "nick.local",
            "http://nick.local/webcam/?action=stream",
        ),
        (
            "http://127.0.0.1:8080/?action=stream",
            "192.168.0.111:80",
            "http://192.168.0.111:8080/?action=stream",
        ),
        # The bench browser keeps today's URL.
        (
            "http://localhost/webcam/?action=stream",
            "127.0.0.1:8000",
            "http://localhost/webcam/?action=stream",
        ),
        # A camera on another machine is left alone.
        (
            "http://cam.lab/stream",
            "nick.local",
            "http://cam.lab/stream",
        ),
    ],
)
def test_camera_urls_follow_the_browser_host(
    url: str, host: str, expected: str
) -> None:
    assert kiosk_main.camera_url_for_host(url, host) == expected


@pytest.mark.parametrize("host", ["192.168.0.111", "192.168.0.111:80", "[fd00::1]"])
def test_an_ip_address_host_is_served(client: TestClient, host: str) -> None:
    # Rebinding needs the attacker's own domain name in Host; an address
    # literal means the browser is on the rig's own origin. A rig's address
    # can change (DHCP, Wi-Fi up after the kiosk), so none is listed.
    assert client.get("/status", headers={"host": host}).status_code == 200


def test_a_post_from_another_address_is_still_refused(client: TestClient) -> None:
    response = client.post(
        "/home",
        headers={"host": "192.168.0.111", "origin": "http://192.168.0.50"},
    )

    assert response.status_code == 403
