"""Aurora Relay Discord gateway, voice sessions and playback controls."""
import asyncio
import logging
import os
import random
import ctypes.util
import shutil
import tempfile
import time
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from audio import EFFECTS, MusicError, Track, prepare, source

LOG = logging.getLogger("vibex")
QUEUE_LIMIT = 30
IDLE_SECONDS = 180
COLOR = 0x65F5DC


def display(title: str) -> str:
    return discord.utils.escape_mentions(discord.utils.escape_markdown(title))


class Session:
    def __init__(self, voice):
        self.voice = voice
        self.queue: list[Track] = []
        self.current: Track | None = None
        self.repeat = "Off"
        self.effect = "Studio"
        self.active_effect = "Studio"
        self.volume = 80
        self.votes: set[int] = set()
        self.generation = 0
        self.skipping = False
        self.idle_since = time.monotonic()
        self.empty_since = None
        self.last_error = ""
        self.panel = None

    def embed(self):
        track = self.current
        status = "SKIPPING" if self.skipping else "PAUSED" if self.voice.is_paused() else "ON AIR"
        heading = f"◈  {status}   /   {display(track.title)}" if track else "◈  Signal standby"
        embed = discord.Embed(title=heading, color=COLOR)
        if track:
            embed.description = f"Requested by <@{track.requester}>"
        if self.last_error:
            embed.description = "\n".join(filter(None, [embed.description, self.last_error]))
        profile = self.active_effect if track else self.effect
        if track and self.effect != profile:
            profile += f" → {self.effect} (next)"
        embed.add_field(name="Audio profile", value=profile)
        embed.add_field(name="Output", value=f"{self.volume}%")
        embed.add_field(name="Repeat", value=self.repeat)
        lines = [f"`{i:02}`  {display(item.title)}" for i, item in enumerate(self.queue[:6], 1)]
        embed.add_field(name=f"Up next · {len(self.queue)}", value="\n".join(lines) or "Queue empty", inline=False)
        embed.set_footer(text="VIBEX  /  Developed by WizardOG")
        return embed

    def start_next(self, finished):
        while self.queue:
            track = self.queue.pop(0)
            audio = None
            try:
                audio = source(track, self.effect, self.volume)
                self.generation += 1
                generation = self.generation
                loop = asyncio.get_running_loop()
                self.voice.play(
                    audio,
                    after=lambda error, generation=generation: loop.call_soon_threadsafe(
                        finished, generation, error
                    ),
                )
            except Exception:
                LOG.exception("Could not start playback")
                if audio:
                    audio.cleanup()
                track.path.unlink(missing_ok=True)
                self.last_error = f"Playback failed for **{display(track.title)}**."
                continue
            self.current = track
            self.active_effect = self.effect
            self.votes.clear()
            return
        self.idle_since = time.monotonic()

    def finish(self, error):
        track = self.current
        self.current = None
        self.votes.clear()
        if error:
            self.last_error = f"Playback failed for **{display(track.title)}**."
            LOG.error("Voice playback error: %s", error)
        if not error and not self.skipping and self.repeat == "Track":
            self.queue.insert(0, track)
        elif not error and not self.skipping and self.repeat == "Queue" and len(self.queue) < QUEUE_LIMIT:
            self.queue.append(track)
        else:
            track.path.unlink(missing_ok=True)
        self.skipping = False


class Panel(discord.ui.View):
    def __init__(self, bot, session):
        super().__init__(timeout=None)
        self.bot = bot
        self.session = session
        self.pause.label = "Resume" if session.voice.is_paused() else "Pause"
        self.pause.disabled = session.current is None or session.skipping
        self.skip.disabled = self.pause.disabled
        self.shuffle.disabled = len(session.queue) < 2

    async def control(self, interaction, action):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            reply = await self.bot.control(interaction.guild_id, interaction.user, action,
                                           expected=self.session)
        except MusicError as exc:
            reply = str(exc)
        await interaction.followup.send(reply, ephemeral=True)

    @discord.ui.button(label="Pause", emoji="⏯️", style=discord.ButtonStyle.primary)
    async def pause(self, interaction, button):
        await self.control(interaction, "pause")

    @discord.ui.button(label="Vote skip", emoji="⏭️")
    async def skip(self, interaction, button):
        await self.control(interaction, "skip")

    @discord.ui.button(label="Shuffle", emoji="🔀")
    async def shuffle(self, interaction, button):
        await self.control(interaction, "shuffle")

    @discord.ui.button(label="Repeat", emoji="🔁")
    async def repeat(self, interaction, button):
        await self.control(interaction, "repeat")

    @discord.ui.button(label="Disconnect", emoji="⏹️", style=discord.ButtonStyle.danger)
    async def disconnect(self, interaction, button):
        await self.control(interaction, "disconnect")


class Relay(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix="vb ",
            case_insensitive=True,
            strip_after_prefix=True,
            help_command=None,
            intents=discord.Intents(guilds=True, voice_states=True, guild_messages=True,
                                    message_content=True),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.sessions = {}
        self.locks = {}
        self.ingest = asyncio.Semaphore(2)
        self.pending = set()
        self.work = tempfile.TemporaryDirectory(prefix="vibex-")

    def lock(self, guild_id):
        return self.locks.setdefault(guild_id, asyncio.Lock())

    async def setup_hook(self):
        guild_id = os.getenv("DISCORD_TEST_GUILD_ID")
        if guild_id:
            guild = discord.Object(id=int(guild_id))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        self.reap.start()

    async def on_ready(self):
        LOG.info("Connected as %s", self.user)

    @staticmethod
    def channel_of(member):
        voice = getattr(member, "voice", None)
        if voice is None or not isinstance(voice.channel, discord.VoiceChannel):
            raise MusicError("Join a regular voice channel first.")
        return voice.channel

    async def refresh(self, session):
        if session.panel:
            message, old_view = session.panel
            new_view = Panel(self, session)
            try:
                await message.edit(embed=session.embed(), view=new_view)
            except discord.NotFound:
                old_view.stop()
                session.panel = None
            except discord.HTTPException:
                LOG.warning("Could not update a playback panel")
            else:
                old_view.stop()
                session.panel = message, new_view

    async def close_session(self, guild_id, session, reason):
        self.sessions.pop(guild_id, None)
        if session.panel:
            message, view = session.panel
            view.stop()
            try:
                await message.edit(embed=discord.Embed(title="◈  Session closed",
                                                       description=reason, color=COLOR).set_footer(
                                                           text="VIBEX  /  Developed by WizardOG"),
                                   view=None)
            except discord.HTTPException:
                pass
        try:
            session.voice.stop()
            await session.voice.disconnect(force=True)
        finally:
            for track in [session.current, *session.queue]:
                if track:
                    track.path.unlink(missing_ok=True)

    def advance(self, guild_id, session):
        def finished(generation, error):
            asyncio.create_task(self.after_track(guild_id, session, generation, error))
        session.start_next(finished)

    async def after_track(self, guild_id, session, generation, error):
        async with self.lock(guild_id):
            if self.sessions.get(guild_id) is not session or session.generation != generation:
                return
            session.finish(error)
            if session.voice.is_connected():
                self.advance(guild_id, session)
                await self.refresh(session)

    @tasks.loop(seconds=15)
    async def reap(self):
        for guild_id, session in list(self.sessions.items()):
            async with self.lock(guild_id):
                if self.sessions.get(guild_id) is not session:
                    continue
                now = time.monotonic()
                humans = any(not member.bot for member in session.voice.channel.members)
                if humans:
                    session.empty_since = None
                elif session.empty_since is None:
                    session.empty_since = now
                empty = session.empty_since is not None and now - session.empty_since >= IDLE_SECONDS
                idle = session.current is None and now - session.idle_since >= IDLE_SECONDS
                if empty or idle or not session.voice.is_connected():
                    try:
                        await self.close_session(guild_id, session, "Voice session ended.")
                    except Exception:
                        LOG.exception("Could not disconnect voice session")

    async def close(self):
        self.reap.cancel()
        await super().close()
        self.work.cleanup()

    async def add(self, ctx, file):
        await ctx.defer(ephemeral=True)
        guild_id = ctx.guild.id
        channel = self.channel_of(ctx.author)
        if guild_id in self.pending:
            raise MusicError("This server is preparing another upload. Try again in a moment.")
        async with self.lock(guild_id):
            existing = self.sessions.get(guild_id)
            if existing and existing.voice.is_connected() and existing.voice.channel != channel:
                raise MusicError("Join the bot’s voice channel to add tracks.")
        # Reserve the server's upload slot again after waiting for the session lock.
        if guild_id in self.pending:
            raise MusicError("This server is preparing another upload. Try again in a moment.")
        self.pending.add(guild_id)
        track = None
        accepted = False
        try:
            async with asyncio.timeout(60):
                async with self.ingest:
                    track = await prepare(file, Path(self.work.name), ctx.author.id)
            async with self.lock(guild_id):
                channel = self.channel_of(ctx.author)
                session = self.sessions.get(guild_id)
                if session and not session.voice.is_connected():
                    await self.close_session(guild_id, session, "Voice connection lost.")
                    session = None
                if session is None:
                    voice = await channel.connect(timeout=20, self_deaf=True)
                    session = self.sessions[guild_id] = Session(voice)
                if session.voice.channel != channel:
                    raise MusicError("Join the bot’s voice channel to add tracks.")
                if len(session.queue) >= QUEUE_LIMIT:
                    raise MusicError(f"The queue is full ({QUEUE_LIMIT} tracks).")
                session.last_error = ""
                session.queue.append(track)
                accepted = True
                if session.current is None:
                    self.advance(guild_id, session)
                if session.panel:
                    await self.refresh(session)
                if session.panel is None:
                    view = Panel(self, session)
                    try:
                        message = await ctx.channel.send(embed=session.embed(), view=view)
                    except discord.HTTPException:
                        view.stop()
                    else:
                        session.panel = message, view
                result = session.last_error or f"Added **{display(track.title)}**."
            await ctx.send(result, ephemeral=True)
        except TimeoutError as exc:
            raise MusicError("The audio or voice connection timed out. Try again.") from exc
        except (discord.Forbidden, discord.ClientException) as exc:
            raise MusicError("Could not connect to voice. Check the bot’s Connect and Speak permissions.") from exc
        finally:
            self.pending.discard(guild_id)
            if track and not accepted:
                track.path.unlink(missing_ok=True)

    async def control(self, guild_id, member, action, value=None, expected=None):
        async with self.lock(guild_id):
            session = self.sessions.get(guild_id)
            if session is None or not session.voice.is_connected():
                raise MusicError("Start a voice session with /play or vb play.")
            if expected is not None and session is not expected:
                raise MusicError("This panel belongs to an ended session.")
            if self.channel_of(member) != session.voice.channel:
                raise MusicError("Join the bot’s voice channel to use playback controls.")
            reply = await self.apply(guild_id, member, session, action, value)
            if action != "disconnect":
                await self.refresh(session)
            return reply

    async def apply(self, guild_id, member, session, action, value):
        track = session.current
        manager = member.guild_permissions.manage_guild
        if action in {"pause", "skip"} and (track is None or session.skipping):
            raise MusicError("There is no active track to control.")
        match action:
            case "pause":
                if session.voice.is_paused():
                    session.voice.resume()
                    return "Playback resumed."
                if session.voice.is_playing():
                    session.voice.pause()
                    return "Playback paused."
                raise MusicError("The track has already ended.")
            case "skip":
                listeners = {member.id for member in session.voice.channel.members if not member.bot}
                listeners.add(member.id)
                needed = len(listeners) // 2 + 1
                session.votes.intersection_update(listeners)
                session.votes.add(member.id)
                if not manager and member.id != track.requester and len(session.votes) < needed:
                    return f"Skip votes · {len(session.votes)}/{needed}"
                session.skipping = True
                session.voice.stop()
                return "Track skipped."
            case "shuffle":
                if len(session.queue) < 2:
                    raise MusicError("Add at least two upcoming tracks to shuffle.")
                random.shuffle(session.queue)
                return "Upcoming tracks shuffled."
            case "repeat":
                modes = {"Off": "Track", "Track": "Queue", "Queue": "Off"}
                session.repeat = modes[session.repeat]
                return f"Repeat set to **{session.repeat}**."
            case "effect":
                session.effect = value
                return f"**{value}** will apply when the next track starts."
            case "volume":
                session.volume = value
                current_source = session.voice.source
                if isinstance(current_source, discord.PCMVolumeTransformer):
                    current_source.volume = value / 100
                return f"Output set to **{value}%**."
            case "disconnect":
                if not manager and len([m for m in session.voice.channel.members if not m.bot]) > 1:
                    raise MusicError("Manage Server permission is required to disconnect while others are listening.")
                await self.close_session(guild_id, session, "Disconnected by a listener.")
                return "Voice session closed."
        raise ValueError(f"Unknown playback action: {action}")


bot = Relay()


@bot.hybrid_command(description="Upload audio and add it to the voice queue.")
@app_commands.guild_only()
@commands.guild_only()
@app_commands.describe(file="MP3, WAV, FLAC, OGG, Opus, M4A, or AAC up to 20 MiB")
async def play(ctx: commands.Context, file: discord.Attachment):
    await bot.add(ctx, file)


@bot.hybrid_command(description="See the current track and the full upcoming queue.")
@app_commands.guild_only()
@commands.guild_only()
async def queue(ctx: commands.Context):
    await ctx.defer(ephemeral=True)
    async with bot.lock(ctx.guild.id):
        session = bot.sessions.get(ctx.guild.id)
        if session is None:
            raise MusicError("Start a voice session with /play or vb play.")
        embed = session.embed()
        embed.remove_field(3)
        for start in range(0, len(session.queue), 7):
            lines = [
                f"`{i:02}`  {display(item.title)[:125]}"
                for i, item in enumerate(session.queue[start:start + 7], start + 1)
            ]
            embed.add_field(name=f"Queue · {start + 1}–{start + len(lines)}",
                            value="\n".join(lines), inline=False)
        if not session.queue:
            embed.add_field(name="Queue", value="No upcoming tracks.")
    await ctx.send(embed=embed, ephemeral=True)


async def run_control(ctx, action, value=None):
    await ctx.defer(ephemeral=True)
    reply = await bot.control(ctx.guild.id, ctx.author, action, value)
    await ctx.send(reply, ephemeral=True)


@bot.hybrid_command(description="Choose an audio profile for the next track.")
@app_commands.guild_only()
@commands.guild_only()
@app_commands.choices(profile=[app_commands.Choice(name=name, value=name) for name in EFFECTS])
async def effect(ctx: commands.Context, *, profile: str):
    selected = next((name for name in EFFECTS if name.casefold() == profile.casefold()), None)
    if selected is None:
        raise MusicError("Choose an audio profile: " + ", ".join(EFFECTS) + ".")
    await run_control(ctx, "effect", selected)


@bot.hybrid_command(description="Adjust audio output immediately.")
@app_commands.guild_only()
@commands.guild_only()
async def volume(ctx: commands.Context, percent: commands.Range[int, 0, 100]):
    await run_control(ctx, "volume", percent)


@bot.hybrid_command(description="Vote to skip the current track.")
@app_commands.guild_only()
@commands.guild_only()
async def skip(ctx: commands.Context):
    await run_control(ctx, "skip")


@bot.hybrid_command(description="Pause or resume the current track.")
@app_commands.guild_only()
@commands.guild_only()
async def pause(ctx: commands.Context):
    await run_control(ctx, "pause")


@bot.hybrid_command(description="Shuffle upcoming tracks.")
@app_commands.guild_only()
@commands.guild_only()
async def shuffle(ctx: commands.Context):
    await run_control(ctx, "shuffle")


@bot.hybrid_command(description="Cycle through Off, Track, and Queue repeat.")
@app_commands.guild_only()
@commands.guild_only()
async def repeat(ctx: commands.Context):
    await run_control(ctx, "repeat")


@bot.hybrid_command(description="End the voice session.")
@app_commands.guild_only()
@commands.guild_only()
async def disconnect(ctx: commands.Context):
    await run_control(ctx, "disconnect")


@bot.hybrid_command(description="Show the VibeX slash and prefix commands.")
async def help(ctx: commands.Context):
    embed = discord.Embed(title="◈  VibeX commands", color=COLOR)
    for command in sorted(bot.commands, key=lambda entry: entry.name):
        prefix = f"vb {command.name} {command.signature}".strip()
        if command.name == "play":
            prefix = "vb play (attach an audio file)"
        embed.add_field(name=f"/{command.name}  ·  {prefix}",
                        value=command.description, inline=False)
    embed.set_footer(text="Developed by WizardOG")
    await ctx.send(embed=embed, ephemeral=True)


@bot.event
async def on_command_error(ctx, error):
    original = getattr(error, "original", error)
    if isinstance(original, commands.CommandNotFound):
        await ctx.send("Unknown VibeX command. Try `vb help`.")
        return
    if isinstance(original, MusicError):
        message = str(original)
    elif isinstance(original, commands.MissingRequiredAttachment):
        message = "Attach an audio file to your `vb play` message."
    elif isinstance(original, commands.NoPrivateMessage):
        message = "Use this command in a server."
    elif isinstance(original, commands.UserInputError):
        message = "Usage: " + {
            "effect": "`vb effect Night Drive` or `/effect` with an audio profile.",
            "volume": "`vb volume 70` or `/volume` with an integer from 0 to 100.",
        }.get(ctx.command.name if ctx.command else "", "`vb help` or `/help`.")
    else:
        LOG.error("Command failed", exc_info=original)
        message = "The command failed. Check the bot’s logs."
    await ctx.send(message, ephemeral=True)


def main():
    load_dotenv()
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("Set DISCORD_TOKEN in .env before starting VibeX.")
    if not shutil.which("ffmpeg"):
        raise SystemExit("Install FFmpeg and make it available on PATH.")
    if not discord.opus.is_loaded():
        library = ctypes.util.find_library("opus")
        if library:
            discord.opus.load_opus(library)
    if not discord.opus.is_loaded():
        raise SystemExit("Install the Opus shared library (libopus).")
    bot.run(token)


if __name__ == "__main__":
    main()
