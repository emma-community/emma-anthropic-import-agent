"""HTTP CONNECT proxy for the image test: forwards only the targets in ROUTES and logs every CONNECT target.

ROUTES is `target=upstream,...` with host:port pairs, e.g. `api.anthropic.com:443=anthropic:443`.
"""

import asyncio
import os

ROUTES = dict(item.split("=", 1) for item in os.environ["ROUTES"].split(","))


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    request = await reader.readline()
    while (await reader.readline()).strip():
        pass
    parts = request.decode("latin-1").split()
    target = parts[1] if len(parts) > 1 and parts[0] == "CONNECT" else ""
    print(f"CONNECT {target}", flush=True)
    upstream = ROUTES.get(target)
    if upstream is None:
        writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        return
    host, port = upstream.rsplit(":", 1)
    remote_reader, remote_writer = await asyncio.open_connection(host, int(port))
    writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
    await writer.drain()
    await asyncio.gather(pipe(reader, remote_writer), pipe(remote_reader, writer))


async def main() -> None:
    server = await asyncio.start_server(handle, "0.0.0.0", 3128)
    print("listening", flush=True)
    async with server:
        await server.serve_forever()


asyncio.run(main())
