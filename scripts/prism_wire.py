"""Container-side HTTP CONNECT socket and network self-test. No upstream secrets."""
import asyncio
import errno
import http.client
import os
import socket
import ssl
import sys

PORT = 17891
TARGET = "api.anthropic.com"
SOCKET = "proxy.sock"


async def relay(left, right):
    async def pump(reader, writer):
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                return
            writer.write(chunk)
            await writer.drain()

    tasks = [asyncio.create_task(pump(left[0], right[1])),
             asyncio.create_task(pump(right[0], left[1]))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def bridge(reader, writer, name=SOCKET):
    other = None
    try:
        remote, other = await asyncio.open_unix_connection("/run/prism/" + name)
        await relay((reader, writer), (remote, other))
    except OSError:
        pass
    finally:
        if other:
            other.close()
        writer.close()


async def serve():
    server = await asyncio.start_server(bridge, "127.0.0.1", PORT)
    async with server:
        if not os.path.isfile("/run/prism/model.enabled"):
            await server.serve_forever()
            return
        model = await asyncio.start_server(
            lambda r, w: bridge(r, w, "model.sock"), "127.0.0.1", PORT + 1
        )
        async with model:
            await asyncio.gather(server.serve_forever(), model.serve_forever())


def isolated():
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        return False
    # Documentation addresses only. UDP connect checks routing without sending data.
    for family, target in [(socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")]:
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                if s.connect_ex((target, 443)) not in (errno.ENETUNREACH, errno.EHOSTUNREACH,
                                                      errno.EADDRNOTAVAIL, errno.EACCES):
                    return False
        except OSError as exc:
            if family != socket.AF_INET6 or exc.errno != errno.EAFNOSUPPORT:
                raise
    return True


def check():
    if not isolated() or any(os.environ.get(k) != f"http://127.0.0.1:{PORT}"
                             for k in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY")):
        return "unsafe"
    if sys.argv[-1] == "isolation":
        return "isolated"
    # No model request, account data or token. Verify the end server's TLS certificate.
    with socket.create_connection(("127.0.0.1", PORT), timeout=9) as sock:
        sock.sendall(f"CONNECT {TARGET}:443 HTTP/1.1\r\nHost: {TARGET}:443\r\n\r\n".encode())
        reply = http.client.HTTPResponse(sock)
        reply.begin()
        if reply.status != 200:
            return "blocked"
        with ssl.create_default_context().wrap_socket(sock, server_hostname=TARGET) as tls:
            tls.sendall(f"HEAD / HTTP/1.1\r\nHost: {TARGET}\r\nConnection: close\r\n\r\n".encode())
            result = http.client.HTTPResponse(tls)
            result.begin()
            return "passed" if result.status in (200, 301, 302, 401, 404, 405) else "blocked"


if __name__ == "__main__":
    if sys.argv[-1] == "serve":
        asyncio.run(serve())
    else:
        try:
            print(check())
        except (OSError, http.client.HTTPException, ValueError):
            print("blocked")
