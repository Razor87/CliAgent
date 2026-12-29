from __future__ import annotations

import socket

import pytest

from agent.sandbox.proxy_server import (
    ProxyDenied,
    ProxyPolicy,
    _parse_authority,
    is_public_address,
)


def test_proxy_policy_allows_only_configured_domains_on_443() -> None:
    policy = ProxyPolicy(("example.com", "pypi.org"))

    assert policy.authorize("example.com", 443)
    assert policy.authorize("api.example.com.", 443)
    assert policy.authorize("files.pypi.org", 443)
    assert not policy.authorize("evil-example.com", 443)
    assert not policy.authorize("example.com", 80)
    assert not policy.authorize("127.0.0.1", 443)


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("8.8.8.8", True),
        ("2606:4700:4700::1111", True),
        ("127.0.0.1", False),
        ("10.0.0.1", False),
        ("169.254.1.1", False),
        ("::1", False),
        ("fc00::1", False),
        ("0.0.0.0", False),
    ],
)
def test_proxy_public_address_filter(address: str, expected: bool) -> None:
    assert is_public_address(address) is expected


def test_proxy_resolver_rejects_private_result(monkeypatch) -> None:
    policy = ProxyPolicy(("example.com",))
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                ("127.0.0.1", 443),
            )
        ],
    )

    with pytest.raises(ProxyDenied, match="private"):
        policy.resolve_public_addresses("example.com")


def test_proxy_resolver_returns_only_public_addresses(monkeypatch) -> None:
    policy = ProxyPolicy(("example.com",))
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                ("93.184.216.34", 443),
            ),
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                ("93.184.216.34", 443),
            ),
        ],
    )

    assert policy.resolve_public_addresses("example.com") == (
        "93.184.216.34",
    )


def test_proxy_authority_parser_rejects_paths_and_invalid_ports() -> None:
    assert _parse_authority("example.com:443") == ("example.com", 443)
    with pytest.raises(ValueError):
        _parse_authority("example.com/path:443")
    with pytest.raises(ValueError):
        _parse_authority("example.com:0")
