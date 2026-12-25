"""Boot the real Discord client against local HTTP and Gateway endpoints."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from aiohttp import web
import discord
from yarl import URL


ROOT = Path(__file__).resolve().parents[1]


class OfflineStartup(unittest.TestCase):
    def test_startup_reconnect_and_retry(self):
        # Isolate the Discord client's event loop and all persistent data from this test runner.
        env = {name: os.environ[name] for name in ("LANG", "PATH", "SYSTEMROOT") if name in os.environ}
        env.update(DISCORD_BOT_TOKEN="offline", PYTHON_DOTENV_DISABLED="1", SYNC_SLASH_COMMANDS="true",
                   MALE_ROLE_IDS="²,52,not-an-id", MOD_LOG_CHANNEL_ID="²", AICRUSH_MAX_CHANNELS="²",
                   THREADREVIVE_PROACTIVE_ENABLED="true")
        with TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())], cwd=directory,
                                    env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Offline startup passed", result.stdout)


async def simulate(bell, token):
    def response(data, status=200):
        # discord.py requires the exact Content-Type, without a charset suffix.
        return web.Response(body=json.dumps(data).encode(), status=status, content_type="application/json")

    client = bell.bot
    client._connection.guild_ready_timeout = 0.01
    user = {"id": "111111111111111111", "username": "Bell", "discriminator": "0", "avatar": None, "bot": True}
    application = {"id": user["id"], "flags": 0, "name": "Bell", "icon": None, "description": "",
                   "bot_public": False, "bot_require_code_grant": False, "verify_key": "0" * 64, "owner": user}
    attempts, registrations = [], []
    ready = asyncio.Event()

    async def gateway(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"op": 10, "d": {"heartbeat_interval": 45000}})
        async for frame in ws:
            data = frame.json()
            if data["op"] == 1:
                await ws.send_json({"op": 11, "d": None})
            elif data["op"] == 2:
                await ws.send_json({"op": 0, "s": 1, "t": "READY", "d": {
                    "v": 10, "user": user, "guilds": [], "application": application,
                    "session_id": "offline", "resume_gateway_url": gateway_url,
                }})
        return ws

    async def sync(request):
        attempts.append(await request.json())
        if len(attempts) == 1:
            return response({"message": "simulated transient refusal"}, status=403)
        rows = [dict(row, id=str(i), application_id=user["id"], version="1")
                for i, row in enumerate(attempts[-1], 1)]
        registrations.extend(row["name"] for row in rows)
        return response(rows)

    async def identity(request):
        return response(application if request.path.startswith("/oauth2") else user)

    app = web.Application()
    app.router.add_get("/gateway", gateway)
    app.router.add_get("/users/@me", identity)
    app.router.add_get("/oauth2/applications/@me", identity)
    app.router.add_put("/applications/{app_id}/commands", sync)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    host = f"127.0.0.1:{runner.addresses[0][1]}"
    discord.http.Route.BASE = f"http://{host}"
    gateway_url = f"ws://{host}/gateway"
    discord.gateway.DiscordWebSocket.DEFAULT_GATEWAY = URL(gateway_url)
    on_ready = client.on_ready

    async def first_ready():
        await on_ready()
        ready.set()

    client.on_ready = first_ready
    task = asyncio.create_task(client.start(token, reconnect=False))
    try:
        started = asyncio.create_task(ready.wait())
        done, _ = await asyncio.wait((task, started), return_when=asyncio.FIRST_COMPLETED, timeout=12)
        if task in done:
            await task
        assert started in done and client.is_ready(), "Gateway did not reach READY"
        assert not bell.APP_COMMANDS_SYNCED
        jobs = [loop.get_task() for loop in bell._BACKGROUND_LOOPS]
        assert jobs and all(jobs)
        await asyncio.gather(on_ready(), on_ready())
        await on_ready()
        assert bell.APP_COMMANDS_SYNCED and len(attempts) == 2
        assert sorted(registrations) == sorted(cmd.name for cmd in client.tree.get_commands())
        assert jobs == [loop.get_task() for loop in bell._BACKGROUND_LOOPS]
        assert all(loop.is_running() and not loop.failed() for loop in bell._BACKGROUND_LOOPS)
        assert bell.MALE_ROLE_IDS == {52}
    finally:
        for loop in bell._BACKGROUND_LOOPS:
            loop.cancel()
        await client.close()
        await asyncio.gather(task, return_exceptions=True)
        await runner.cleanup()
    bell.get_guild_engagement_state(123)["automation"]["marker"] = "after shutdown"


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    import bot

    bot.bot.run = lambda token: asyncio.run(simulate(bot, token))
    bot.main()
    saved = json.loads(bot.ENGAGEMENT_STATE_FILE.read_text())
    assert saved["guilds"]["123"]["automation"]["marker"] == "after shutdown"
    print("Offline startup passed")
