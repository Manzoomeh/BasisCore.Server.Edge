"""Opt-in health endpoints and a shared shutdown budget for Edge listeners."""
import asyncio
import math
from ipaddress import ip_address


def enabled_options(options, key):
    value = options.get(key)
    if value is None:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("enabled", False), bool):
        raise ValueError(f"{key} must be an object with a boolean enabled flag")
    return value if value.get("enabled") else None


class Lifecycle:
    def __init__(self, options, logger):
        self.logger = logger
        self.health = enabled_options(options, "healthCheck")
        shutdown = enabled_options(options, "gracefulShutdown")
        self.timeout = None
        if shutdown:
            timeout = shutdown.get("timeout", 140)
            if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                    or not math.isfinite(timeout) or timeout <= 0):
                raise ValueError("gracefulShutdown.timeout must be positive seconds")
            self.timeout = timeout
        if self.health:
            self.host = self.health.get('host', '127.0.0.1')
            self.port = self.health.get('port', 9001)
            if not isinstance(self.host, str) or not self.host.strip():
                raise ValueError('healthCheck.host must be a non-empty address')
            if type(self.port) is not int or not 1 <= self.port <= 65535:
                raise ValueError('healthCheck.port must be between 1 and 65535')
        self.draining = False
        self.runner = None

    async def start(self, listeners):
        if not self.health:
            return

        from aiohttp import web

        host, port = self.host, self.port
        if any(getattr(listener, "listen_port", None) == port for listener in listeners):
            self.logger.error(f"Health port {port} conflicts with an application listener")
            return

        async def probe(request):
            if request.path == "/drain":
                if not request.remote or not ip_address(request.remote).is_loopback:
                    raise web.HTTPForbidden()
                self.draining = True
            ready = not self.draining and bool(listeners) and all(
                getattr(listener, "is_ready", True) for listener in listeners
            )
            return web.json_response(
                {"ready": ready}, headers={"Cache-Control": "no-store"},
                status=503 if request.path == "/ready" and not ready else 200,
            )

        app = web.Application()
        app.router.add_get("/live", probe)
        app.router.add_get("/ready", probe)
        app.router.add_post("/drain", probe)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await runner.setup()
        try:
            await web.TCPSite(runner, host, port).start()
        except OSError as exc:
            await runner.cleanup()
            self.logger.error(f"Health listener unavailable on {host}:{port}: {exc}")
            return
        self.runner = runner

    async def drain(self, listeners):
        self.draining = True
        if self.timeout is None:
            return
        tasks = [asyncio.create_task(listener.drain_async()) for listener in listeners
                 if hasattr(listener, "drain_async")]
        if not tasks:
            return
        done, pending = await asyncio.wait(tasks, timeout=self.timeout)
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                self.logger.error(f"Listener drain failed: {task.exception()}")
        if pending:
            self.logger.warning("Listener drain deadline reached")
            for task in pending:
                task.cancel()
            await asyncio.sleep(0)  # Deliver cancellation before dependencies stop.

    async def close(self):
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
