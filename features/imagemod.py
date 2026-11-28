"""AI image moderation: classify uploaded images with a vision model."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections import defaultdict, deque
from datetime import timedelta
from typing import Any

import discord
from discord.ext import commands

from .common import truncate
from .services import get_services

FEATURE_NAME = "imagemod"
FLAGGED_VERDICTS = {"nsfw", "gore", "hate"}
VALID_VERDICTS = FLAGGED_VERDICTS | {"safe", "unsure"}
ACTIONS = ("flag", "delete", "timeout")
DEFAULT_THRESHOLD = 0.7
MAX_IMAGES_PER_MESSAGE = 3
MAX_IMAGE_BYTES = 8 * 1024 * 1024
USER_IMAGES_PER_MINUTE = 5
TIMEOUT_MINUTES = 10
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

SYSTEM_PROMPT = (
    "You are an image safety classifier for a Discord server. Classify the image into exactly one "
    "verdict: safe, nsfw (sexual nudity/explicit content), gore (graphic violence, blood, injury), "
    "hate (hate symbols or hateful imagery), or unsure. Respond with ONLY a JSON object: "
    '{"verdict": "...", "confidence": 0.0-1.0, "reason": "short reason"}'
)


def parse_verdict(text: str) -> dict[str, Any]:
    """Extract {verdict, confidence, reason} from a model reply.

    Tolerates code fences, prose around the JSON, and plain-text answers.
    Unparseable replies become ``unsure`` with confidence 0.
    """
    result = {"verdict": "unsure", "confidence": 0.0, "reason": ""}
    raw = (text or "").strip()
    if not raw:
        return result
    raw = re.sub(r"```(?:json)?", "", raw, flags=re.IGNORECASE).strip()
    data: Any = None
    match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(0))
        except ValueError:
            data = None
    if isinstance(data, dict):
        verdict = str(data.get("verdict", "unsure")).strip().lower()
        try:
            confidence = float(data.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence > 1.0:  # model answered in percent
            confidence = confidence / 100.0
        result["verdict"] = verdict if verdict in VALID_VERDICTS else "unsure"
        result["confidence"] = max(0.0, min(1.0, confidence))
        result["reason"] = truncate(str(data.get("reason", "")), 300)
        return result
    lowered = raw.lower()
    for verdict in ("nsfw", "gore", "hate", "safe"):
        if re.search(rf"\b{verdict}\b", lowered):
            result["verdict"] = verdict
            result["confidence"] = 0.5
            result["reason"] = truncate(raw, 300)
            break
    return result


def should_act(verdict: dict[str, Any], threshold: float) -> bool:
    return verdict.get("verdict") in FLAGGED_VERDICTS and float(verdict.get("confidence", 0)) >= threshold


def collect_image_urls(message: discord.Message) -> list[str]:
    urls: list[str] = []
    for attachment in message.attachments:
        is_image = (attachment.content_type or "").startswith("image/") or attachment.filename.lower().endswith(
            IMAGE_EXTENSIONS
        )
        if is_image and attachment.size <= MAX_IMAGE_BYTES:
            urls.append(attachment.url)
    for embed in message.embeds:
        for candidate in (embed.image, embed.thumbnail):
            url = getattr(candidate, "url", None) if candidate else None
            if url and url not in urls:
                urls.append(url)
    return urls[:MAX_IMAGES_PER_MESSAGE]


class ImageModCog(commands.Cog, name="ImageMod"):
    FEATURE_NAME = FEATURE_NAME

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._semaphores: dict[int, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(2))
        self._user_hits: dict[tuple[int, int], deque[float]] = defaultdict(lambda: deque(maxlen=20))

    @property
    def svc(self):
        return get_services(self.bot)

    def _model(self, guild_id: int) -> str | None:
        return self.svc.db.get_setting(guild_id, "imagemod.model") or os.getenv("IMAGEMOD_MODEL") or None

    def config_summary(self, guild: discord.Guild) -> str:
        db = self.svc.db
        enabled = db.get_setting(guild.id, "imagemod.enabled", False)
        action = db.get_setting(guild.id, "imagemod.action", "flag")
        threshold = db.get_setting(guild.id, "imagemod.threshold", DEFAULT_THRESHOLD)
        model = self._model(guild.id) or "provider default (must support vision)"
        return f"{'on' if enabled else 'off'} · action: {action} · threshold: {threshold} · model: {model}"

    # -- commands ----------------------------------------------------------
    @commands.hybrid_group(name="imagemod", invoke_without_command=True, fallback="status")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def imagemod(self, ctx: commands.Context) -> None:
        note = ""
        if not self._model(ctx.guild.id):
            note = (
                "\n⚠️ No vision model configured. Set `IMAGEMOD_MODEL` or "
                f"`{self.svc.prefix}imagemod model <model id>` to a vision-capable model."
            )
        await ctx.send(f"**Image moderation:** {self.config_summary(ctx.guild)}{note}")

    @imagemod.command(name="on")
    @commands.has_permissions(manage_guild=True)
    async def imagemod_on(self, ctx: commands.Context) -> None:
        self.svc.db.set_setting(ctx.guild.id, "imagemod.enabled", True)
        await ctx.send("🖼️ Image moderation is **on**." + ("" if self._model(ctx.guild.id) else
                       " (No vision model set — the provider default will be used and may not support images.)"))

    @imagemod.command(name="off")
    @commands.has_permissions(manage_guild=True)
    async def imagemod_off(self, ctx: commands.Context) -> None:
        self.svc.db.set_setting(ctx.guild.id, "imagemod.enabled", False)
        await ctx.send("Image moderation is **off**.")

    @imagemod.command(name="action")
    @commands.has_permissions(manage_guild=True)
    async def imagemod_action(self, ctx: commands.Context, action: str) -> None:
        action = action.lower()
        if action not in ACTIONS:
            await ctx.send(f"Action must be one of: {', '.join(ACTIONS)}.")
            return
        self.svc.db.set_setting(ctx.guild.id, "imagemod.action", action)
        await ctx.send(f"Flagged images will now be handled with **{action}**.")

    @imagemod.command(name="threshold")
    @commands.has_permissions(manage_guild=True)
    async def imagemod_threshold(self, ctx: commands.Context, value: float) -> None:
        value = max(0.3, min(1.0, value))
        self.svc.db.set_setting(ctx.guild.id, "imagemod.threshold", value)
        await ctx.send(f"Confidence threshold set to **{value:.2f}**.")

    @imagemod.command(name="model")
    @commands.has_permissions(manage_guild=True)
    async def imagemod_model(self, ctx: commands.Context, model: str) -> None:
        if model.lower() == "default":
            self.svc.db.delete_setting(ctx.guild.id, "imagemod.model")
            await ctx.send("Image moderation model reset to `IMAGEMOD_MODEL` / provider default.")
            return
        self.svc.db.set_setting(ctx.guild.id, "imagemod.model", model.strip())
        await ctx.send(f"Image moderation model set to `{model.strip()}`.")

    # -- classification ---------------------------------------------------
    async def classify(self, guild_id: int, url: str) -> dict[str, Any]:
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Classify this image. Reply with JSON only."},
                    {"type": "image_url", "image_url": {"url": url}},
                ],
            },
        ]
        reply = await self.svc.ai_complete(
            messages,
            max_tokens=120,
            temperature=0.0,
            policy_key="imagemod",
            model_override=self._model(guild_id),
        )
        return parse_verdict(reply)

    def _rate_ok(self, guild_id: int, user_id: int, count: int) -> int:
        """Return how many images this user may still have checked this minute."""
        hits = self._user_hits[(guild_id, user_id)]
        now = time.monotonic()
        while hits and now - hits[0] > 60:
            hits.popleft()
        allowed = max(0, USER_IMAGES_PER_MINUTE - len(hits))
        allowed = min(allowed, count)
        for _ in range(allowed):
            hits.append(now)
        return allowed

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None or not isinstance(message.author, discord.Member):
            return
        try:
            db = self.svc.db
            if not db.get_setting(message.guild.id, "imagemod.enabled", False):
                return
            channel = message.channel
            if getattr(channel, "is_nsfw", lambda: False)():
                return
            if channel.permissions_for(message.author).manage_messages:
                return
            urls = collect_image_urls(message)
            if not urls:
                return
            urls = urls[: self._rate_ok(message.guild.id, message.author.id, len(urls))]
            threshold = float(db.get_setting(message.guild.id, "imagemod.threshold", DEFAULT_THRESHOLD))
            async with self._semaphores[message.guild.id]:
                for url in urls:
                    try:
                        verdict = await self.classify(message.guild.id, url)
                    except Exception as error:
                        print(f"[IMAGEMOD AI ERROR] {error}")
                        return
                    if should_act(verdict, threshold):
                        await self._enforce(message, url, verdict)
                        return
        except Exception as error:
            print(f"[IMAGEMOD LISTENER ERROR] {error}")

    async def _enforce(self, message: discord.Message, url: str, verdict: dict[str, Any]) -> None:
        guild = message.guild
        action = self.svc.db.get_setting(guild.id, "imagemod.action", "flag")
        reason = f"Image flagged as {verdict['verdict']} ({verdict['confidence']:.0%}): {verdict['reason'] or 'no reason given'}"
        details = f"[Jump to message]({message.jump_url})\nImage: {url}"
        taken = "flagged for review"
        if action in ("delete", "timeout"):
            try:
                await message.delete()
                taken = "message deleted"
                details = f"Image: {url}"
            except discord.HTTPException:
                taken = "flagged (could not delete)"
            try:
                await message.author.send(
                    f"An image you posted in **{guild.name}** was removed by automatic image moderation "
                    f"({verdict['verdict']}). If this was a mistake, contact the moderators."
                )
            except discord.HTTPException:
                pass
        if action == "timeout":
            try:
                await message.author.timeout(timedelta(minutes=TIMEOUT_MINUTES), reason=reason)
                taken += f" + {TIMEOUT_MINUTES}m timeout"
            except discord.HTTPException:
                taken += " (timeout failed)"
        await self.svc.send_mod_log(
            guild,
            f"Image moderation: {taken}",
            target=message.author,
            moderator=guild.me,
            reason=reason,
            channel=message.channel,
            details=details,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ImageModCog(bot))
