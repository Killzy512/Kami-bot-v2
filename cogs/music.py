# cogs/music.py — Slash-enabled + safer queue
from __future__ import annotations

import asyncio
from typing import Dict, List, Optional, Union, Iterable

import discord
from discord import app_commands
from discord.ext import commands
import wavelink

MAX_QUEUE_SIZE = 100  # per-guild queue cap

CtxLike = Union[commands.Context, discord.Interaction]


class Music(commands.Cog, name="Music"):
    """
    🎵 Kami Music: queue & play tracks in voice using Lavalink/Wavelink.

    Voice:
      • join      – Kami DJ joins your voice channel.
      • leave     – Kami DJ leaves voice.

    Playback:
      • play      – Play by URL or search. Queues if something’s already playing.
      • now       – Show the current track.
      • pause     – Pause playback.
      • resume    – Resume playback.
      • stop      – Stop playback.
      • skip      – Skip the current track.

    Queue:
      • queue (q) – Show the next 10 items.
      • clear     – Clear the queue.

    Node:
      • node      – Lavalink node status.
      • reconnect – Force reconnect the Lavalink pool (dev/admin).

    Tips:
      • Use `!play lofi hip hop` or paste a YouTube URL.
      • Spotify links aren’t supported by this cog; use search/YouTube instead.
      • Queue cap per guild: 100 items.
    """

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.queues: Dict[int, List[wavelink.Playable]] = {}
        self._locks: Dict[int, asyncio.Lock] = {}

    # ---------- helpers ----------
    def _q(self, gid: int) -> List[wavelink.Playable]:
        return self.queues.setdefault(gid, [])

    def _lock(self, gid: int) -> asyncio.Lock:
        lock = self._locks.get(gid)
        if not lock:
            lock = self._locks[gid] = asyncio.Lock()
        return lock

    async def _respond(self, target: CtxLike, content: str, *, ephemeral: bool = False) -> None:
        if isinstance(target, commands.Context):
            await target.send(content)
        else:
            # Interaction
            if target.response.is_done():
                await target.followup.send(content, ephemeral=ephemeral)
            else:
                await target.response.send_message(content, ephemeral=ephemeral)

    def _tracks_from_results(self, results: Iterable) -> List[wavelink.Playable]:
        """Flatten Wavelink search results into a list of tracks."""
        tracks: List[wavelink.Playable] = []
        if not results:
            return tracks
        if isinstance(results, (list, tuple)):
            for r in results:
                if hasattr(r, "tracks"):
                    tracks.extend(r.tracks)
                else:
                    tracks.append(r)
        else:
            if hasattr(results, "tracks"):
                tracks.extend(results.tracks)
            else:
                tracks.append(results)
        return tracks

    async def _ensure_connected_common(self, guild: discord.Guild, author: discord.Member) -> Optional[wavelink.Player]:
        """Connect to author's voice if needed and return a wavelink.Player."""
        vc = guild.voice_client
        if isinstance(vc, wavelink.Player):
            # If connected to a different channel than the author, move.
            try:
                author_ch = author.voice.channel if author.voice else None
                if author_ch and vc.channel.id != author_ch.id:
                    await vc.move_to(author_ch)
            except Exception:
                pass
            return vc

        # Not connected yet
        if not author.voice or not author.voice.channel:
            return None
        try:
            return await author.voice.channel.connect(cls=wavelink.Player)  # type: ignore
        except Exception:
            return None

    async def _ensure_connected_ctx(self, ctx: commands.Context) -> Optional[wavelink.Player]:
        vc = await self._ensure_connected_common(ctx.guild, ctx.author)  # type: ignore[arg-type]
        if not vc:
            await ctx.send("🔊 Join a voice channel first so **Kami DJ** knows where to spin!")
        else:
            if not ctx.voice_client:
                await ctx.send("🎧 **Kami DJ** connected. Time to vibe!")
        return vc

    async def _ensure_connected_inter(self, itx: discord.Interaction) -> Optional[wavelink.Player]:
        assert itx.guild and isinstance(itx.user, discord.Member)
        vc = await self._ensure_connected_common(itx.guild, itx.user)
        if not vc:
            await self._respond(itx, "🔊 Join a voice channel first so **Kami DJ** knows where to spin!", ephemeral=True)
        else:
            if not itx.guild.voice_client:
                await self._respond(itx, "🎧 **Kami DJ** connected. Time to vibe!", ephemeral=True)
        return vc

    # ---------- shared core ops ----------
    async def _op_play(self, target: CtxLike, query: str) -> None:
        guild = target.guild if isinstance(target, commands.Context) else target.guild  # type: ignore[attr-defined]
        assert guild is not None
        member = target.author if isinstance(target, commands.Context) else target.user  # type: ignore[attr-defined]
        assert isinstance(member, discord.Member)

        vc = await (self._ensure_connected_ctx(target) if isinstance(target, commands.Context) else self._ensure_connected_inter(target))
        if not vc:
            return

        if query.startswith(("https://open.spotify.com/", "http://open.spotify.com/")):
            return await self._respond(target, "⚠️ Spotify links aren’t supported here. Try a YouTube link or a search term.")

        is_url = query.startswith(("http://", "https://"))
        try:
            if is_url:
                results = await wavelink.Playable.search(query)
            else:
                yt_src = getattr(wavelink.TrackSource, "YouTube", None) or getattr(wavelink.TrackSource, "YOUTUBE", None)
                results = await wavelink.Playable.search(query, source=yt_src) if yt_src else await wavelink.Playable.search(query)

            tracks = self._tracks_from_results(results)
            if not tracks:
                return await self._respond(target, "🔍 No tracks found. Try different keywords, Nakama!")

            # If nothing is currently playing, try to start the first playable one.
            if not getattr(vc, "playing", False) and not getattr(vc, "paused", False):
                last_err: Exception | None = None
                for t in tracks:
                    try:
                        await vc.play(t)
                        title = getattr(t, "title", "Unknown Title")
                        uri = getattr(t, "uri", None)
                        pretty = f"**{title}**" + (f" <{uri}>" if uri else "")
                        await self._respond(target, f"▶️ Now playing: {pretty} | Powered by **Kami Radio** 📡")
                        break
                    except Exception as e:
                        last_err = e
                        continue
                else:
                    return await self._respond(target, f"❌ Couldn’t start any result: `{last_err!r}`")
            else:
                # Already playing -> queue only the top match (keeps your original behavior)
                top = tracks[0]
                q = self._q(guild.id)
                async with self._lock(guild.id):
                    if len(q) >= MAX_QUEUE_SIZE:
                        return await self._respond(target, f"📦 Queue is full (max {MAX_QUEUE_SIZE}).")
                    q.append(top)
                title = getattr(top, "title", "Unknown Title")
                await self._respond(target, f"➕ Queued: **{title}** • Your Kami playlist grows!")

        except Exception as e:
            await self._respond(target, f"❌ Search error: `{e!r}`")

    async def _op_queue_show(self, target: CtxLike) -> None:
        guild = target.guild if isinstance(target, commands.Context) else target.guild  # type: ignore[attr-defined]
        q = self._q(guild.id)
        if not q:
            return await self._respond(target, "📭 Queue is empty. Use `play` to summon tunes.")
        lines = []
        for i, t in enumerate(q[:10], start=1):
            title = getattr(t, "title", "Unknown Title")
            lines.append(f"{i}. {title}")
        extra = f"\n…and **{len(q)-10}** more in the Kami queue." if len(q) > 10 else ""
        await self._respond(target, "**🎼 Upcoming:**\n" + "\n".join(lines) + extra)

    async def _op_now(self, target: CtxLike) -> None:
        guild = target.guild if isinstance(target, commands.Context) else target.guild  # type: ignore[attr-defined]
        vc = guild.voice_client
        if not isinstance(vc, wavelink.Player) or not getattr(vc, "current", None):
            return await self._respond(target, "⏹️ Nothing is playing.")
        t = vc.current
        title = getattr(t, "title", "Unknown Title")
        uri = getattr(t, "uri", None)
        pretty = f"**{title}**" + (f" <{uri}>" if uri else "")
        await self._respond(target, f"🎶 Now playing: {pretty}")

    async def _op_clear(self, target: CtxLike) -> None:
        guild = target.guild if isinstance(target, commands.Context) else target.guild  # type: ignore[attr-defined]
        q = self._q(guild.id)
        async with self._lock(guild.id):
            n = len(q)
            q.clear()
        await self._respond(target, f"🧹 Cleared **{n}** queued track(s). The Kami deck is fresh.")

    # ---------- prefix commands ----------
    @commands.command(help="Join your voice channel. If not already connected, Kami DJ hops in.")
    async def join(self, ctx: commands.Context):
        await self._ensure_connected_ctx(ctx)

    @commands.command(help="Leave voice and clear any player state. Bye from Kami DJ! 👋")
    async def leave(self, ctx: commands.Context):
        vc = ctx.voice_client
        if isinstance(vc, wavelink.Player):
            await vc.disconnect()
            await ctx.send("🪄 Left voice. **Kami DJ** out!")
        else:
            await ctx.send("⚠️ Not connected.")

    @commands.command(help=(
        "Play a track by URL or search (YouTube). If something is already playing, "
        "Kami queues the top match. Tip: try `!play lofi hip hop`."
    ))
    async def play(self, ctx: commands.Context, *, query: str):
        await self._op_play(ctx, query)

    @commands.command(aliases=["q"], help="Show the upcoming queue (first 10). Use `!clear` to wipe the queue.")
    async def queue(self, ctx: commands.Context):
        await self._op_queue_show(ctx)

    @commands.command(aliases=["np", "curr", "playing"], help="Show the current track (Now Playing) as spun by Kami DJ.")
    async def now(self, ctx: commands.Context):
        await self._op_now(ctx)

    @commands.command(help="Pause playback. Use `!resume` to continue.")
    async def pause(self, ctx: commands.Context):
        vc = ctx.voice_client
        if isinstance(vc, wavelink.Player):
            await vc.pause()
            await ctx.send("⏸️ Paused. Kami DJ is catching a breath.")
        else:
            await ctx.send("⚠️ Not connected.")

    @commands.command(help="Resume playback if paused.")
    async def resume(self, ctx: commands.Context):
        vc = ctx.voice_client
        if isinstance(vc, wavelink.Player):
            await vc.resume()
            await ctx.send("▶️ Resumed. Kami vibes restored.")
        else:
            await ctx.send("⚠️ Not connected.")

    @commands.command(help="Stop playback and keep the queue intact.")
    async def stop(self, ctx: commands.Context):
        vc = ctx.voice_client
        if isinstance(vc, wavelink.Player):
            await vc.stop()
            await ctx.send("⏹️ Stopped.")
        else:
            await ctx.send("⚠️ Not connected.")

    @commands.command(name="skip", aliases=["next"], help="Skip the current track. Kami jumps to what’s next.")
    async def skip_song(self, ctx: commands.Context):
        vc = ctx.voice_client
        if isinstance(vc, wavelink.Player):
            await vc.stop()
            await ctx.send("⏭️ Skipped.")
        else:
            await ctx.send("⚠️ Not connected.")

    @commands.command(help="Clear the upcoming queue (doesn’t stop the current track).")
    async def clear(self, ctx: commands.Context):
        await self._op_clear(ctx)

    @commands.command(help="Show Lavalink node status (useful for diagnostics).")
    async def node(self, ctx: commands.Context):
        pool = getattr(wavelink, "Pool", None)
        if pool and pool.nodes:
            n = list(pool.nodes.values())[0]
            return await ctx.send(f"🛰️ Node status: **{n.status.name}**")
        await ctx.send("❓ No nodes in pool. Is Lavalink up?")

    @commands.command(help="Force reconnect to Lavalink (dev/admin). The bot’s setup handles the actual reconnect.")
    async def reconnect(self, ctx: commands.Context):
        pool = getattr(wavelink, "Pool", None)
        if pool:
            try:
                for n in list(pool.nodes.values()):
                    await n.disconnect()
            except Exception:
                pass
        if hasattr(self.bot, "_connect_lavalink_retry"):
            self.bot.loop.create_task(self.bot._connect_lavalink_retry())  # type: ignore
        await ctx.send("🔁 Reconnecting to Lavalink… Kami techs on it!")

    # ---------- Slash Commands (mirrors of the above) ----------
    @app_commands.command(name="join", description="Kami DJ joins your voice channel.")
    @app_commands.guild_only()
    async def s_join(self, interaction: discord.Interaction):
        await self._ensure_connected_inter(interaction)

    @app_commands.command(name="leave", description="Kami DJ leaves voice.")
    @app_commands.guild_only()
    async def s_leave(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client if interaction.guild else None
        if isinstance(vc, wavelink.Player):
            await vc.disconnect()
            await self._respond(interaction, "🪄 Left voice. **Kami DJ** out!", ephemeral=True)
        else:
            await self._respond(interaction, "⚠️ Not connected.", ephemeral=True)

    @app_commands.command(name="play", description="Play a URL or search YouTube.")
    @app_commands.describe(query="URL or search keywords")
    @app_commands.guild_only()
    async def s_play(self, interaction: discord.Interaction, query: str):
        await self._op_play(interaction, query)

    @app_commands.command(name="queue", description="Show the next 10 queued items.")
    @app_commands.guild_only()
    async def s_queue(self, interaction: discord.Interaction):
        await self._op_queue_show(interaction)

    @app_commands.command(name="now", description="Show the current track.")
    @app_commands.guild_only()
    async def s_now(self, interaction: discord.Interaction):
        await self._op_now(interaction)

    @app_commands.command(name="pause", description="Pause playback.")
    @app_commands.guild_only()
    async def s_pause(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client if interaction.guild else None
        if isinstance(vc, wavelink.Player):
            await vc.pause()
            await self._respond(interaction, "⏸️ Paused. Kami DJ is catching a breath.")
        else:
            await self._respond(interaction, "⚠️ Not connected.", ephemeral=True)

    @app_commands.command(name="resume", description="Resume playback.")
    @app_commands.guild_only()
    async def s_resume(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client if interaction.guild else None
        if isinstance(vc, wavelink.Player):
            await vc.resume()
            await self._respond(interaction, "▶️ Resumed. Kami vibes restored.")
        else:
            await self._respond(interaction, "⚠️ Not connected.", ephemeral=True)

    @app_commands.command(name="stop", description="Stop playback (keeps queue).")
    @app_commands.guild_only()
    async def s_stop(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client if interaction.guild else None
        if isinstance(vc, wavelink.Player):
            await vc.stop()
            await self._respond(interaction, "⏹️ Stopped.")
        else:
            await self._respond(interaction, "⚠️ Not connected.", ephemeral=True)

    @app_commands.command(name="skip", description="Skip the current track.")
    @app_commands.guild_only()
    async def s_skip(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client if interaction.guild else None
        if isinstance(vc, wavelink.Player):
            await vc.stop()
            await self._respond(interaction, "⏭️ Skipped.")
        else:
            await self._respond(interaction, "⚠️ Not connected.", ephemeral=True)

    @app_commands.command(name="clear", description="Clear the upcoming queue.")
    @app_commands.guild_only()
    async def s_clear(self, interaction: discord.Interaction):
        await self._op_clear(interaction)

    @app_commands.command(name="node", description="Show Lavalink node status.")
    @app_commands.guild_only()
    async def s_node(self, interaction: discord.Interaction):
        pool = getattr(wavelink, "Pool", None)
        if pool and pool.nodes:
            n = list(pool.nodes.values())[0]
            return await self._respond(interaction, f"🛰️ Node status: **{n.status.name}**", ephemeral=True)
        await self._respond(interaction, "❓ No nodes in pool. Is Lavalink up?", ephemeral=True)

    @app_commands.command(name="reconnect", description="Force reconnect Lavalink pool (dev/admin).")
    @app_commands.guild_only()
    async def s_reconnect(self, interaction: discord.Interaction):
        pool = getattr(wavelink, "Pool", None)
        if pool:
            try:
                for n in list(pool.nodes.values()):
                    await n.disconnect()
            except Exception:
                pass
        if hasattr(self.bot, "_connect_lavalink_retry"):
            self.bot.loop.create_task(self.bot._connect_lavalink_retry())  # type: ignore
        await self._respond(interaction, "🔁 Reconnecting to Lavalink… Kami techs on it!", ephemeral=True)

    # ---------- events ----------
    @commands.Cog.listener()
    async def on_wavelink_track_end(self, event):
        """Auto-play next item when a track ends."""
        try:
            player: wavelink.Player = event.player  # type: ignore
        except Exception:
            player = getattr(event, "player", None)
        if not player:
            return
        q = self._q(player.guild.id)
        if q:
            next_track = None
            # Protect queue pops under a lock
            async with self._lock(player.guild.id):
                if q:
                    next_track = q.pop(0)
            if next_track is None:
                return
            try:
                await player.play(next_track)
            except Exception:
                # If a queued track fails, try the next one silently
                while True:
                    async with self._lock(player.guild.id):
                        if not q:
                            break
                        nt = q.pop(0)
                    try:
                        await player.play(nt)
                        break
                    except Exception:
                        continue


async def setup(bot: commands.Bot):
    await bot.add_cog(Music(bot))
