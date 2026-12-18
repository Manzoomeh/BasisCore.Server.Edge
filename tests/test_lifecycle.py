"""Exercise Edge lifecycle on loopback without external services."""
import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from aiohttp import ClientSession, web

from bclib.dispatcher.lifecycle import Lifecycle
from bclib.listener.http.http_listener import HttpListener
from bclib.listener.tcp.tcp_listener import TcpListener


def test_lifecycle_defaults():
    async def check():
        listener = MagicMock()
        lifecycle = Lifecycle({}, MagicMock())
        await lifecycle.start([listener])
        assert lifecycle.runner is None
        await lifecycle.drain([listener])
        listener.drain_async.assert_not_called()

    asyncio.run(check())


def test_health_and_local_drain():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        unused_tcp_port = sock.getsockname()[1]

    async def check():
        options = {"healthCheck": {"enabled": True, "port": unused_tcp_port}}
        lifecycle = Lifecycle(options, MagicMock())
        listener = SimpleNamespace(is_ready=False)
        await lifecycle.start([listener])
        try:
            async with ClientSession(base_url=f"http://127.0.0.1:{unused_tcp_port}") as client:
                assert (await client.get("/ready")).status == 503
                listener.is_ready = True
                assert (await client.get("/ready")).status == 200
                assert (await client.get("/drain")).status == 405
                assert (await client.post("/drain")).status == 200
                assert (await client.get("/ready")).status == 503
                assert (await client.get("/live")).status == 200
        finally:
            await lifecycle.close()

    asyncio.run(check())


def test_health_port_conflicts_do_not_stop_the_application():
    async def check():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            lifecycle = Lifecycle({"healthCheck": {"enabled": True, "port": port}}, MagicMock())
            await lifecycle.start([SimpleNamespace(listen_port=port)])
            assert lifecycle.runner is None
            await lifecycle.start([SimpleNamespace(listen_port=0)])
            assert lifecycle.runner is None
            assert lifecycle.logger.error.call_count == 2

    asyncio.run(check())


@pytest.mark.parametrize("protocol", ["http", "tcp"])
def test_finish_inflight_request(protocol):
    async def check():
        loop = asyncio.get_running_loop()
        started, release = asyncio.Event(), asyncio.Event()

        async def receive(message):
            started.set()
            await release.wait()
            if protocol == "http":
                message.Response = web.Response(body=b"ok")
            else:
                message.writer.write(b"ok")

        handler = SimpleNamespace(on_message_receive_async=receive)
        endpoint = "127.0.0.1:0"
        if protocol == "http":
            listener = HttpListener(handler, MagicMock(), None, loop, endpoint)
        else:
            listener = TcpListener(handler, MagicMock(), loop, endpoint)
        listener.shutdown_timeout = 3
        listener.initialize_task()
        while not listener.is_ready:
            await asyncio.sleep(.01)
        lifecycle = Lifecycle({"gracefulShutdown": {"enabled": True, "timeout": 3}}, MagicMock())
        async with ClientSession() as client:
            if protocol == "http":
                port = listener._HttpListener__runner.addresses[0][1]
                response = asyncio.ensure_future(client.get(f"http://127.0.0.1:{port}/"))
            else:
                address = listener._TcpListener__server.sockets[0].getsockname()
                reader, writer = await asyncio.open_connection(*address)
                writer.write(b"\x04\x00\x00\x00\x01s\x00\x00\x00\x02{}")
                await writer.drain()
            await started.wait()
            drain = asyncio.create_task(lifecycle.drain([listener]))
            while listener.is_ready:
                await asyncio.sleep(.01)
            assert not drain.done()
            release.set()
            if protocol == "http":
                assert await (await response).read() == b"ok"
            else:
                assert await reader.read() == b"ok"
                writer.close()
                await writer.wait_closed()
            await drain
            lifecycle.logger.warning.assert_not_called()

    asyncio.run(asyncio.wait_for(check(), timeout=6))


def test_deadline_cancels_stalled_drain():
    async def check():
        lifecycle = Lifecycle({"gracefulShutdown": {"enabled": True, "timeout": .05}}, MagicMock())
        cancelled = asyncio.Event()

        async def stalled():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        await lifecycle.drain([SimpleNamespace(drain_async=stalled)])
        assert cancelled.is_set()

    asyncio.run(asyncio.wait_for(check(), timeout=2))
