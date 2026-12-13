from __future__ import annotations

import os
import socket
import sys
import threading


def _parse_proxy(spec: str) -> tuple[str, int]:
    spec = spec.strip()
    if "://" in spec:
        spec = spec.split("://", 1)[1]
    spec = spec.split("/", 1)[0]
    host, _, port_str = spec.rpartition(":")
    return (host or "127.0.0.1"), int(port_str or "7897")


def main() -> int:
    if len(sys.argv) < 3:
        sys.stderr.write("Usage: ssh_http_proxy.py <target_host> <target_port> [proxy_host:proxy_port]\n")
        return 2

    target_host = sys.argv[1]
    target_port = int(sys.argv[2])
    proxy_spec = sys.argv[3] if len(sys.argv) >= 4 else os.environ.get("LZX_SSH_PROXY", "127.0.0.1:7897")
    proxy_host, proxy_port = _parse_proxy(proxy_spec)

    if sys.platform == "win32":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)

    sock = socket.create_connection((proxy_host, proxy_port), timeout=15)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    sock.settimeout(15)

    req = (
        f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
        f"Host: {target_host}:{target_port}\r\n"
        f"Proxy-Connection: keep-alive\r\n\r\n"
    ).encode("ascii")
    sock.sendall(req)

    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            sys.stderr.write("Proxy closed connection before CONNECT response\n")
            return 1
        buf += chunk
        if len(buf) > 65536:
            sys.stderr.write("Proxy CONNECT response header too large\n")
            return 1

    header, _, leftover = buf.partition(b"\r\n\r\n")
    status_line = header.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
    parts = status_line.split(" ", 2)
    if len(parts) < 2 or parts[1] != "200":
        sys.stderr.write(f"Proxy CONNECT failed: {status_line}\n")
        return 1

    sock.settimeout(None)
    stdout_fd = sys.stdout.fileno()
    stdin_fd = sys.stdin.fileno()

    if leftover:
        os.write(stdout_fd, leftover)

    def stdin_to_sock() -> None:
        try:
            while True:
                data = os.read(stdin_fd, 32768)
                if not data:
                    break
                sock.sendall(data)
        except OSError:
            pass
        finally:
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    t = threading.Thread(target=stdin_to_sock, daemon=True)
    t.start()

    try:
        while True:
            data = sock.recv(32768)
            if not data:
                break
            os.write(stdout_fd, data)
    except OSError:
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
