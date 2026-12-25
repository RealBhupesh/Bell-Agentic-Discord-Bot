"""Time Bell's normal handlers against synthetic state and in-memory Discord objects."""

import argparse
import asyncio
import os
import random
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace


class Context:
    guild = SimpleNamespace(id=1, get_member=lambda _: None)
    author = SimpleNamespace(id=1)

    async def send(self, content):
        self.response = content


def seed_economy(bell, count):
    random.seed(42)
    state = bell._default_business_state()
    stocks = list(state["market"]["stocks"])[:3]
    for uid in range(1, count + 1):
        user = bell._default_business_user_state()
        user["cash"] = 20000 + 19 * uid
        user["portfolio"] = {symbol: {"qty": uid % 8 + 1} for symbol in stocks}
        user["loans"] = [{"balance": uid % 17}]
        state["users"][str(uid)] = user
    bell.BUSINESS_STATE = bell._sanitize_business_state(state)
    return state


async def measure(bell, size, repeats, aliases):
    state = seed_economy(bell, size)
    ctx = Context()
    leaderboard = bell.bot.get_command("bizleaderboard")
    prices = [asset["price"] for asset in list(state["market"]["stocks"].values())[:3]]
    expected = {
        uid: 20000 + 19 * uid + sum((uid % 8 + 1) * price for price in prices) - uid % 17
        for uid in range(1, size + 1)
    }
    top = sorted(expected, key=expected.get, reverse=True)[:10]
    expected_rows = [
        f"{rank}. **{uid}** - `{expected[uid]:,.0f}`" for rank, uid in enumerate(top, 1)
    ]

    async def run_leaderboard():
        bell.BUSINESS_LAST_COMMAND_TS.clear()
        start = time.perf_counter_ns()
        await leaderboard.callback(ctx)
        elapsed = time.perf_counter_ns() - start
        assert ctx.response.splitlines()[1:] == expected_rows
        assert all(state["users"][str(uid)]["last_networth"] == score for uid, score in expected.items())
        return elapsed

    await run_leaderboard()
    elapsed = [await run_leaderboard() for _ in range(repeats)]
    print(f"bizleaderboard, {size} users: {statistics.median(elapsed) / 1e6:.4f} ms/call")

    indexes = (bell.get_guild_aicrush_state, bell.get_guild_altfinder_state, bell.get_guild_socialintel_state)
    for uid in range(1, size + 1):
        for index in indexes:
            index(uid)
    guild = SimpleNamespace(id=1)
    author = bell.discord.Member(
        data={"user": {"id": "42", "username": "alex", "avatar": None, "discriminator": "0"},
              "roles": [], "flags": 0, "joined_at": None},
        guild=guild, state=bell.bot._connection,
    )
    guild.members = [author]
    message = SimpleNamespace(
        guild=guild, id=0, channel=SimpleNamespace(id=10, name="general"), author=author,
        clean_content="Who wants to play chess later?", attachments=[], mentions=[], reference=None,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    batch = 50

    def run_indexing():
        start = time.perf_counter_ns()
        for _ in range(batch):
            message.id += 1
            bell.index_aicrush_message(message)
            bell.index_altfinder_message(message)
            bell.index_socialintel_message(message)
        elapsed = time.perf_counter_ns() - start
        for index in indexes:
            assert index(1)["users"]["42"]["message_count"] == message.id
        return elapsed / batch

    run_indexing()
    elapsed = [run_indexing() for _ in range(repeats)]
    print(f"three message indexes, {size} guilds: {statistics.median(elapsed) / 1e6:.4f} ms/message")

    # Include an embedded match, an exact token and thousands of shared prefixes.
    guild = SimpleNamespace(id=size + 1, members=[
        SimpleNamespace(id=i, name=f"p{i:06}", display_name=f"Player {i:06}", bot=False)
        for i in range(1, aliases + 1)
    ])
    content = bell.normalize_aicrush_text(f"hello p{aliases:06} and Player {aliases:06}zzz")
    find = bell._aicrush_extract_name_hit_targets
    assert find(guild, 0, content, direct_target_ids=set()) == {aliases: 1.85}

    def run_aliases():
        start = time.perf_counter_ns()
        for _ in range(batch):
            result = find(guild, 0, content, direct_target_ids=set())
        elapsed = time.perf_counter_ns() - start
        assert result == {aliases: 1.85}
        return elapsed / batch

    elapsed = [run_aliases() for _ in range(repeats)]
    print(f"warm alias lookup, {aliases} members: {statistics.median(elapsed) / 1e6:.4f} ms/message")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--size", type=int, default=256)
    parser.add_argument("--aliases", type=int, default=5000)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if min(args.size, args.repeats, args.aliases) <= 0:
        parser.error("size, repeats and aliases must be positive")
    sys.path.insert(0, str(args.source.resolve()))
    with tempfile.TemporaryDirectory() as directory:
        previous = Path.cwd()
        try:
            os.chdir(directory)
            import bot

            bot.ensure_data_files()
            bot.save_mod_config({"1": {"business_enabled": True}})
            asyncio.run(measure(bot, args.size, args.repeats, args.aliases))
        finally:
            os.chdir(previous)


if __name__ == "__main__":
    main()
