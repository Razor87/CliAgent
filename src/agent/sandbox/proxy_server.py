from __future__ import annotations

import ipaddress
import os
import re
import selectors
import socket
import socketserver
import time
from dataclasses import dataclass


_DOMAIN = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
_MAX_HEADER_BYTES = 8192
_RELAY_IDLE_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class ProxyPolicy:
    allowed_domains: tuple[str, ...]

    def authorize(self, host: str, port: int) -> bool:
        if port != 443:
            return False
        normalized = host.rstrip(".").casefold()
        if not _DOMAIN.fullmatch(normalized):
            return False
        try:
            ipaddress.ip_address(normalized)
            return False
        except ValueError:
            pass
        return any(
            normalized == domain
            or normalized.endswith("." + domain)
            for domain in self.allowed_domains
        )

    def resolve_public_addresses(self, host: str) -> tuple[str, ...]:
        try:
            infos = socket.getaddrinfo(
                host,
                443,
                family=socket.AF_UNSPEC,
                type=socket.SOCK_STREAM,
            )
        except socket.gaierror as exc:
            raise ProxyDenied("dns_failed") from exc
        addresses: list[str] = []
        for family, _, _, _, sockaddr in infos:
            if family not in {socket.AF_INET, socket.AF_INET6}:
                continue
            address = str(sockaddr[0])
            if not is_public_address(address):
                raise ProxyDenied("private_address")
            if address not in addresses:
                addresses.append(address)
        if not addresses:
            raise ProxyDenied("no_address")
        return tuple(addresses)


class ProxyDenied(Exception):
    pass


def is_public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


class _ProxyHandler(socketserver.BaseRequestHandler):
    server: "_ProxyServer"

    def handle(self) -> None:
        client: socket.socket = self.request
        client.settimeout(10)
        try:
            header = _read_header_block(client)
        except OSError:
            return
        if header is None:
            _send_error(client, 400, "Bad Request")
            return
        request_line = header.split(b"\r\n", 1)[0].decode(
            "ascii",
            errors="strict",
        )
        parts = request_line.split(" ")
        if (
            len(parts) != 3
            or parts[0] != "CONNECT"
            or parts[2] != "HTTP/1.1"
        ):
            _send_error(client, 405, "HTTPS CONNECT Only")
            return
        try:
            host, port = _parse_authority(parts[1])
        except ValueError:
            _send_error(client, 400, "Invalid Authority")
            return
        if not self.server.policy.authorize(host, port):
            _send_error(client, 403, "Domain or Port Not Allowed")
            return
        try:
            addresses = self.server.policy.resolve_public_addresses(host)
        except ProxyDenied as exc:
            status = 403 if str(exc) == "private_address" else 502
            _send_error(client, status, "Target Not Allowed")
            return
        upstream = _connect_first(addresses, port)
        if upstream is None:
            _send_error(client, 502, "Upstream Unavailable")
            return
        try:
            client.sendall(
                b"HTTP/1.1 200 Connection Established\r\n\r\n"
            )
            client.settimeout(None)
            upstream.settimeout(None)
            _relay(client, upstream)
        finally:
            upstream.close()


class _ProxyServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 32

    def __init__(
        self,
        server_address: tuple[str, int],
        policy: ProxyPolicy,
    ) -> None:
        self.policy = policy
        super().__init__(server_address, _ProxyHandler)


def _read_header_block(client: socket.socket) -> bytes | None:
    data = bytearray()
    while len(data) < _MAX_HEADER_BYTES:
        chunk = client.recv(1)
        if not chunk:
            return None
        data.extend(chunk)
        if data.endswith(b"\r\n\r\n"):
            return bytes(data)
    return None


def _parse_authority(value: str) -> tuple[str, int]:
    if "/" in value or "@" in value:
        raise ValueError("非法 authority")
    try:
        host, raw_port = value.rsplit(":", 1)
        port = int(raw_port)
    except (ValueError, TypeError) as exc:
        raise ValueError("缺少端口") from exc
    if not host or not 1 <= port <= 65535:
        raise ValueError("authority 非法")
    return host, port


def _connect_first(
    addresses: tuple[str, ...],
    port: int,
) -> socket.socket | None:
    for address in addresses:
        try:
            return socket.create_connection((address, port), timeout=10)
        except OSError:
            continue
    return None


def _relay(left: socket.socket, right: socket.socket) -> None:
    selector = selectors.DefaultSelector()
    selector.register(left, selectors.EVENT_READ, right)
    selector.register(right, selectors.EVENT_READ, left)
    last_activity = time.monotonic()
    try:
        while True:
            events = selector.select(timeout=0.5)
            if not events:
                if time.monotonic() - last_activity > _RELAY_IDLE_SECONDS:
                    return
                continue
            for key, _ in events:
                data = key.fileobj.recv(65536)
                if not data:
                    return
                key.data.sendall(data)
                last_activity = time.monotonic()
    except OSError:
        return
    finally:
        selector.close()


def _send_error(client: socket.socket, status: int, message: str) -> None:
    body = f"{status} {message}\n".encode("utf-8")
    response = (
        f"HTTP/1.1 {status} {message}\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii") + body
    try:
        client.sendall(response)
    except OSError:
        pass


def main() -> None:
    domains = tuple(
        domain.strip().casefold()
        for domain in os.environ.get(
            "AGENT_PROXY_ALLOWED_DOMAINS",
            "",
        ).split(",")
        if domain.strip()
    )
    if not domains:
        raise SystemExit("AGENT_PROXY_ALLOWED_DOMAINS 不能为空")
    policy = ProxyPolicy(domains)
    for domain in domains:
        if not policy.authorize(domain, 443):
            raise SystemExit(f"非法允许域名: {domain}")
    port = int(os.environ.get("AGENT_PROXY_LISTEN_PORT", "8080"))
    if not 1 <= port <= 65535:
        raise SystemExit("AGENT_PROXY_LISTEN_PORT 非法")
    with _ProxyServer(("0.0.0.0", port), policy) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
