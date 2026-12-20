import asyncio
import json
import logging
import os
import random
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import discord
import uvicorn
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

BRAND_TEXT = "Made by @.walnut_"


def brand_text(value: str) -> str:
    text = str(value)
    return text if BRAND_TEXT in text else f"{text}\n\n{BRAND_TEXT}"

# Verification panel and worker ported from Verify-bot (Apache-2.0); see THIRD_PARTY_LICENSES/.
from web.verification import Settings as VerificationSettings, create_app as create_verification_app

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
MOD_ROLE_ID = int(os.getenv("MOD_ROLE_ID", "0"))
TICKET_CATEGORY_ID = int(os.getenv("TICKET_CATEGORY_ID", "0"))
GIVEAWAY_EMOJI = os.getenv("GIVEAWAY_EMOJI", "🎉")
GUILD_ID = int(os.getenv("GUILD_ID", "0"))
DATA_DIR = Path(__file__).parent / "data"
DATA_FILE = DATA_DIR / "giveaways.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("discord-bot")


def load_giveaways() -> dict[str, dict[str, Any]]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with DATA_FILE.open(encoding="utf-8") as file:
            value = json.load(file)
            return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, OSError):
        log.exception("Could not load giveaway data")
        return {}


def save_giveaways(data: dict[str, dict[str, Any]]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp = DATA_FILE.with_suffix(".json.tmp")
    with temp.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
    temp.replace(DATA_FILE)


def giveaway_embed(data: dict[str, Any], ended: bool = False) -> discord.Embed:
    text = (
        f"**賞品:** {data['prize']}\n"
        f"**当選人数:** {data['winner_count']} 人\n"
        f"**参加方法:** このメッセージに {data['emoji']} を付けてください。\n"
        "リアクションを外すと参加を辞退できます。\n\n"
    )
    text += "**ステータス:** 終了" if ended else f"**締切:** <t:{data['ends_at']}:F>（<t:{data['ends_at']}:R>）"
    embed = discord.Embed(
        title="🎉 抽選終了" if ended else "🎉 Giveaway",
        description=text,
        color=discord.Color.dark_grey() if ended else discord.Color.blurple(),
    )
    embed.set_footer(text=f"Giveaway ID: {data.get('message_id', '作成中')} • Made by @.walnut_")
    return embed


class GiveawayGroup(app_commands.Group):
    def __init__(self) -> None:
        super().__init__(
            name="giveaway",
            description="抽選企画を管理します",
            default_permissions=discord.Permissions(manage_guild=True),
        )

    @app_commands.command(name="create", description="抽選企画を作成します")
    @app_commands.guild_only()
    async def create(
        self,
        interaction: discord.Interaction,
        prize: app_commands.Range[str, 1, 100],
        duration: app_commands.Range[int, 1, 43200],
        winners: app_commands.Range[int, 1, 20],
        channel: discord.TextChannel | None = None,
    ) -> None:
        if not interaction.permissions.manage_guild:
            await interaction.response.send_message(brand_text("サーバー管理権限が必要です。"), ephemeral=True)
            return
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message(brand_text("開催先にはテキストチャンネルを指定してください。"), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        now = int(discord.utils.utcnow().timestamp())
        data: dict[str, Any] = {
            "guild_id": interaction.guild_id,
            "channel_id": target.id,
            "prize": prize,
            "winner_count": winners,
            "emoji": GIVEAWAY_EMOJI,
            "created_at": now,
            "ends_at": now + duration * 60,
            "ended": False,
            "winner_ids": [],
        }
        try:
            message = await target.send(embed=giveaway_embed(data))
            data["message_id"] = message.id
            interaction.client.giveaways[str(message.id)] = data
            save_giveaways(interaction.client.giveaways)
            await message.add_reaction(GIVEAWAY_EMOJI)
            interaction.client.schedule_giveaway(str(message.id))
            await interaction.followup.send(
                brand_text(f"抽選を作成しました: {target.mention}\nメッセージID: {message.id}"),
                ephemeral=True,
            )
        except discord.HTTPException:
            log.exception("Giveaway creation failed")
            await interaction.followup.send(brand_text("抽選の作成に失敗しました。Botの権限を確認してください。"), ephemeral=True)

    @app_commands.command(name="reroll", description="終了した抽選を再抽選します（過去の当選者は除外）")
    @app_commands.guild_only()
    async def reroll(self, interaction: discord.Interaction, message_id: str) -> None:
        if not interaction.permissions.manage_guild:
            await interaction.response.send_message(brand_text("サーバー管理権限が必要です。"), ephemeral=True)
            return
        message_id = message_id.strip()
        if not re.fullmatch(r"\d{17,20}", message_id):
            await interaction.response.send_message(brand_text("メッセージIDの形式が正しくありません。"), ephemeral=True)
            return
        data = interaction.client.giveaways.get(message_id)
        if not data or data.get("guild_id") != interaction.guild_id:
            await interaction.response.send_message(brand_text("このサーバーの抽選が見つかりません。"), ephemeral=True)
            return
        if not data.get("ended"):
            await interaction.response.send_message(brand_text("開催中の抽選は再抽選できません。先に終了してください。"), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        result = await interaction.client.reroll_giveaway(message_id)
        if not result:
            await interaction.followup.send(brand_text("抽選メッセージを取得できませんでした。"), ephemeral=True)
        elif "error" in result:
            await interaction.followup.send(brand_text(result["error"]), ephemeral=True)
        else:
            await interaction.followup.send(
                brand_text(f"再抽選が完了しました。再抽選: {result['reroll_count']} 回目 / 当選者: {len(result['winners'])} 人"),
                ephemeral=True,
            )

    @app_commands.command(name="end", description="抽選を終了して当選者を決定します")
    @app_commands.guild_only()
    async def end(self, interaction: discord.Interaction, message_id: str) -> None:
        if not interaction.permissions.manage_guild:
            await interaction.response.send_message(brand_text("サーバー管理権限が必要です。"), ephemeral=True)
            return
        message_id = message_id.strip()
        if not re.fullmatch(r"\d{17,20}", message_id):
            await interaction.response.send_message(brand_text("メッセージIDの形式が正しくありません。"), ephemeral=True)
            return
        data = interaction.client.giveaways.get(message_id)
        if not data or data.get("ended"):
            await interaction.response.send_message(brand_text("開催中の抽選が見つかりません。"), ephemeral=True)
            return
        if data["guild_id"] != interaction.guild_id:
            await interaction.response.send_message(brand_text("このサーバーの抽選ではありません。"), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        result = await interaction.client.finish_giveaway(message_id, "主催者による手動終了")
        if result is None:
            await interaction.followup.send(brand_text("抽選を終了できませんでした。"), ephemeral=True)
        else:
            await interaction.followup.send(
                brand_text(f"抽選を終了しました。参加者: {result['entrants']} 人 / 当選者: {len(result['winners'])} 人"),
                ephemeral=True,
            )


def clean_channel_name(username: str) -> str:
    name = re.sub(r"[^a-z0-9-]", "-", username.lower())
    name = re.sub(r"-+", "-", name).strip("-")
    return (name or "user")[:80]


def get_ticket_creator(channel: discord.abc.GuildChannel) -> int | None:
    match = re.fullmatch(r"creator:(\d+)", getattr(channel, "topic", None) or "")
    return int(match.group(1)) if match else None


def can_close_ticket(member: discord.Member, channel: discord.TextChannel) -> bool:
    has_mod_role = bool(MOD_ROLE_ID) and any(role.id == MOD_ROLE_ID for role in member.roles)
    return member.id == get_ticket_creator(channel) or has_mod_role or member.guild_permissions.manage_channels


async def close_ticket(interaction: discord.Interaction) -> None:
    channel, member = interaction.channel, interaction.user
    if not isinstance(channel, discord.TextChannel) or not isinstance(member, discord.Member):
        await interaction.response.send_message(brand_text("チケットチャンネル内で実行してください。"), ephemeral=True)
        return
    if get_ticket_creator(channel) is None:
        await interaction.response.send_message(brand_text("このチャンネルはチケットとして認識できません。"), ephemeral=True)
        return
    if not can_close_ticket(member, channel):
        await interaction.response.send_message(brand_text("チケットを閉じる権限がありません。"), ephemeral=True)
        return
    await interaction.response.send_message(brand_text("チケットを閉じます。このチャンネルは5秒後に削除されます。"))
    await asyncio.sleep(5)
    try:
        await channel.delete(reason=f"Ticket closed by {member} ({member.id})")
    except discord.HTTPException:
        log.exception("Failed to delete ticket channel")


class CloseView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="チケットを閉じる", style=discord.ButtonStyle.danger, custom_id="ticket:close", emoji="🔒")
    async def close_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await close_ticket(interaction)


class TicketView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="チケットを作成", style=discord.ButtonStyle.primary, custom_id="ticket:create", emoji="🎫")
    async def create_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        guild, member = interaction.guild, interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(brand_text("サーバー内でのみ利用できます。"), ephemeral=True)
            return
        category = guild.get_channel(TICKET_CATEGORY_ID)
        if not isinstance(category, discord.CategoryChannel):
            await interaction.response.send_message(brand_text("チケットカテゴリが見つかりません。設定を確認してください。"), ephemeral=True)
            return
        for existing in category.text_channels:
            if get_ticket_creator(existing) == member.id:
                await interaction.response.send_message(brand_text(f"すでにチケットがあります: {existing.mention}"), ephemeral=True)
                return
        moderator_role = guild.get_role(MOD_ROLE_ID)
        bot_member = guild.me
        if moderator_role is None or bot_member is None:
            await interaction.response.send_message(brand_text("モデレーターロールまたはBotのメンバー情報が見つかりません。"), ephemeral=True)
            return
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True),
            moderator_role: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True),
            bot_member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_channels=True),
        }
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            ticket_channel = await guild.create_text_channel(
                name=f"ticket-{clean_channel_name(member.name)}",
                category=category,
                topic=f"creator:{member.id}",
                overwrites=overwrites,
                reason=f"Ticket opened by {member} ({member.id})",
            )
            embed = discord.Embed(
                title="お問い合わせ",
                description=f"{member.mention} さんのチケットを作成しました。\nこちらにお問い合わせ内容を送信してください。\n対応が終了したら、下のボタンからチケットを閉じられます。",
                color=discord.Color.blurple(),
            )
            embed.set_footer(text=BRAND_TEXT)
            await ticket_channel.send(content=brand_text(member.mention), embed=embed, view=CloseView())
            await interaction.followup.send(brand_text(f"チケットを作成しました: {ticket_channel.mention}"), ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send(brand_text("チャンネルを作成できませんでした。Botのチャンネル管理権限を確認してください。"), ephemeral=True)
        except discord.HTTPException:
            log.exception("Failed to create ticket channel")
            await interaction.followup.send(brand_text("チケットの作成中にエラーが発生しました。"), ephemeral=True)


class CombinedBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.guilds = True
        intents.guild_messages = True
        intents.guild_reactions = True
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)
        self.giveaways: dict[str, dict[str, Any]] = load_giveaways()
        self.giveaway_tasks: dict[str, asyncio.Task[None]] = {}
        self.giveaway_locks: dict[str, asyncio.Lock] = {}
        self.verification_settings = VerificationSettings()
        self.verification_task: asyncio.Task[None] | None = None

    async def setup_hook(self) -> None:
        self.add_view(TicketView())
        self.add_view(CloseView())
        await self.load_extension("cogs.role_reaction")
        self.tree.add_command(GiveawayGroup())
        self.tree.add_command(app_commands.Command(
            name="認証パネル",
            description="このチャンネルにサーバー認証パネルを設置します",
            callback=self.verification_panel,
        ))
        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        for message_id, data in self.giveaways.items():
            if not data.get("ended"):
                self.schedule_giveaway(message_id)
        self.verification_task = asyncio.create_task(self._verification_worker(), name="verification-worker")

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s)", self.user, self.user.id if self.user else "unknown")

    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def verification_panel(self, interaction: discord.Interaction) -> None:
        settings = self.verification_settings
        if not interaction.guild or not interaction.channel:
            await interaction.response.send_message(brand_text("サーバー内で実行してください。"), ephemeral=True)
            return
        configured_guild = int(os.getenv("VERIFY_GUILD_ID", os.getenv("GUILD_ID", "0")))
        if configured_guild and interaction.guild_id != configured_guild:
            await interaction.response.send_message(brand_text("このコマンドは設定されたサーバー内で使用してください。"), ephemeral=True)
            return
        if not interaction.permissions.manage_guild:
            await interaction.response.send_message(brand_text("サーバー管理権限が必要です。"), ephemeral=True)
            return
        if not settings.base_url.startswith("https://"):
            await interaction.response.send_message(brand_text("認証WebサイトのURLが設定されていません。"), ephemeral=True)
            return
        embed = discord.Embed(
            title="サーバー認証",
            description="サーバーに参加した方は、以下のボタンからDiscord認証を行ってください。\n\n認証が完了すると、自動的に認証済みロールが付与されます。",
            color=discord.Color.blurple(),
        )
        embed.set_footer(text=f"Verify System • {BRAND_TEXT}")
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(label="Discordで認証する", style=discord.ButtonStyle.link, url=settings.base_url + "/auth/discord"))
        await interaction.channel.send(embed=embed, view=view)
        await interaction.response.send_message(brand_text("認証パネルを設置しました。"), ephemeral=True)

    async def _process_verification_job(self, job: dict[str, Any], session: aiohttp.ClientSession) -> None:
        job_id = job.get("jobId")
        user_id = job.get("userId")
        access_token = job.get("accessToken")
        if not isinstance(job_id, str) or not isinstance(user_id, str) or not re.fullmatch(r"\d{17,20}", user_id) or not isinstance(access_token, str):
            raise ValueError("invalid_job_payload")
        guild_id = int(os.getenv("VERIFY_GUILD_ID", os.getenv("GUILD_ID", "0")))
        role_id = int(os.getenv("VERIFIED_ROLE_ID", "0"))
        if not guild_id or not role_id:
            raise RuntimeError("verification_guild_or_role_not_configured")
        guild = self.get_guild(guild_id) or await self.fetch_guild(guild_id)
        role = guild.get_role(role_id)
        if role is None:
            role = discord.utils.get(await guild.fetch_roles(), id=role_id)
        if role is None:
            raise RuntimeError("role_not_found")
        bot_member = guild.me
        if bot_member is None:
            bot_member = await guild.fetch_member(self.user.id)
        if not bot_member.guild_permissions.manage_roles:
            raise RuntimeError("bot_missing_manage_roles")
        if role.managed or role.position >= bot_member.top_role.position:
            raise RuntimeError("role_hierarchy_invalid")
        url = f"https://discord.com/api/v10/guilds/{guild_id}/members/{user_id}"
        async with session.put(
            url,
            headers={"Authorization": f"Bot {TOKEN}", "Content-Type": "application/json"},
            json={"access_token": access_token},
            timeout=aiohttp.ClientTimeout(total=12),
        ) as response:
            if response.status not in (200, 201, 204):
                raise RuntimeError(f"discord_guild_join_http_{response.status}")
        member = await guild.fetch_member(int(user_id))
        await member.add_roles(role, reason="OAuth2 verification completed")

    async def _verification_worker(self) -> None:
        await self.wait_until_ready()
        web_port = os.getenv("VERIFY_WEB_PORT") or os.getenv("PORT", "3000")
        default_internal_url = f"http://127.0.0.1:{web_port}"
        base_url = (os.getenv("VERIFY_INTERNAL_API_URL") or default_internal_url).rstrip("/")
        secret = self.verification_settings.bot_api_secret
        parsed_api_url = urlsplit(base_url)
        local_http = parsed_api_url.scheme == "http" and parsed_api_url.hostname in {"127.0.0.1", "localhost", "::1"}
        if not base_url or len(secret) < 32:
            log.error("Verification worker is disabled: VERIFY_BASE_URL or VERIFY_BOT_API_SECRET is missing.")
            return
        if parsed_api_url.scheme != "https" and not local_http:
            log.error("VERIFY_INTERNAL_API_URL must use HTTPS unless it points to localhost.")
            return
        poll_ms = max(2000, min(int(os.getenv("VERIFY_POLL_INTERVAL_MS", "5000")), 60000))
        headers = {"Authorization": f"Bearer {secret}"}
        timeout = aiohttp.ClientTimeout(total=18)
        log.info("Verification job worker started (poll interval: %sms)", poll_ms)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while not self.is_closed():
                job_id = None
                try:
                    async with session.get(base_url + "/internal/jobs/next", headers=headers) as response:
                        if response.status == 204:
                            await asyncio.sleep(poll_ms / 1000)
                            continue
                        if response.status != 200:
                            raise RuntimeError(f"job_poll_http_{response.status}")
                        job = await response.json()
                    job_id = job.get("jobId") if isinstance(job, dict) else None
                    try:
                        await self._process_verification_job(job, session)
                        async with session.post(base_url + f"/internal/jobs/{job_id}/complete", headers=headers) as completed:
                            if completed.status != 200:
                                raise RuntimeError(f"job_complete_http_{completed.status}")
                        log.info("Verification job completed: %s", job_id)
                    except Exception as error:
                        log.warning("Verification job failed (%s): %s", job_id, error)
                        if isinstance(job_id, str):
                            try:
                                async with session.post(
                                    base_url + f"/internal/jobs/{job_id}/fail",
                                    headers={**headers, "Content-Type": "application/json"},
                                    json={"error": str(error)[:120]},
                                ) as failed:
                                    if failed.status != 200:
                                        log.error("Could not report verification failure: HTTP %s", failed.status)
                            except aiohttp.ClientError:
                                log.exception("Could not report verification failure")
                except asyncio.CancelledError:
                    raise
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, RuntimeError):
                    log.exception("Verification polling error")
                await asyncio.sleep(poll_ms / 1000)

    async def close(self) -> None:
        if self.verification_task and not self.verification_task.done():
            self.verification_task.cancel()
            try:
                await self.verification_task
            except asyncio.CancelledError:
                pass
        await super().close()

    async def reroll_giveaway(self, message_id: str) -> dict[str, Any] | None:
        lock = self.giveaway_locks.setdefault(message_id, asyncio.Lock())
        async with lock:
            data = self.giveaways.get(message_id)
            if not data or not data.get("ended"):
                return None

            try:
                channel = self.get_channel(int(data["channel_id"])) or await self.fetch_channel(int(data["channel_id"]))
            except discord.HTTPException:
                return None
            if not isinstance(channel, discord.TextChannel):
                return None

            try:
                message = await channel.fetch_message(int(message_id))
            except discord.HTTPException:
                return None

            reaction = next((r for r in message.reactions if str(r.emoji) == data["emoji"]), None)
            if reaction is None:
                return {"error": "参加リアクションが見つかりません。"}

            entrants: dict[int, discord.User] = {}
            try:
                async for user in reaction.users(limit=None):
                    if not user.bot:
                        entrants[user.id] = user
            except discord.HTTPException:
                log.exception("Could not fetch giveaway participants for reroll")
                return {"error": "参加者を取得できませんでした。Botの権限を確認してください。"}

            history = set(data.get("winner_history", data.get("winner_ids", [])))
            candidates = [user for user in entrants.values() if user.id not in history]
            if not candidates:
                return {"error": "過去の当選者を除外すると、再抽選できる参加者がいません。"}

            random.SystemRandom().shuffle(candidates)
            winners = candidates[:int(data["winner_count"])]
            winner_ids = [user.id for user in winners]
            data["winner_history"] = list(history.union(winner_ids))
            data["winner_ids"] = winner_ids
            data["reroll_count"] = int(data.get("reroll_count", 0)) + 1
            data["last_rerolled_at"] = int(discord.utils.utcnow().timestamp())
            save_giveaways(self.giveaways)

            winner_text = ", ".join(user.mention for user in winners)
            try:
                await channel.send(
                    brand_text(f"🔄 **再抽選結果：{data['prize']}**（再抽選 {data['reroll_count']} 回目）\\n"
                    f"当選者: {winner_text}\\n"
                    f"※過去の当選者は再選出対象から除外しています。"),
                    allowed_mentions=discord.AllowedMentions(users=winners),
                )
            except discord.HTTPException:
                log.exception("Could not send giveaway reroll result")
                return {"error": "当選者は保存されましたが、結果メッセージを送信できませんでした。"}
            return {"winners": winners, "remaining": len(candidates) - len(winners), "reroll_count": data["reroll_count"]}

    def schedule_giveaway(self, message_id: str) -> None:
        old = self.giveaway_tasks.get(message_id)
        if old and not old.done():
            old.cancel()
        self.giveaway_tasks[message_id] = asyncio.create_task(self._wait_and_finish(message_id))

    async def _wait_and_finish(self, message_id: str) -> None:
        data = self.giveaways.get(message_id)
        if not data or data.get("ended"):
            return
        remaining = max(0, int(data["ends_at"]) - int(discord.utils.utcnow().timestamp()))
        await asyncio.sleep(remaining)
        await self.finish_giveaway(message_id, "開催期限")

    async def finish_giveaway(self, message_id: str, reason: str = "期限到来") -> dict[str, Any] | None:
        lock = self.giveaway_locks.setdefault(message_id, asyncio.Lock())
        async with lock:
            data = self.giveaways.get(message_id)
            if not data or data.get("ended"):
                return None
            task = self.giveaway_tasks.get(message_id)
            if task and task is not asyncio.current_task() and not task.done():
                task.cancel()
            self.giveaway_tasks.pop(message_id, None)
            try:
                channel = self.get_channel(int(data["channel_id"])) or await self.fetch_channel(int(data["channel_id"]))
            except discord.HTTPException:
                channel = None
            message = None
            if isinstance(channel, discord.TextChannel):
                try:
                    message = await channel.fetch_message(int(message_id))
                except discord.HTTPException:
                    message = None
            entrants: dict[int, discord.User] = {}
            if message is not None:
                reaction = next((r for r in message.reactions if str(r.emoji) == data["emoji"]), None)
                if reaction is not None:
                    try:
                        async for user in reaction.users(limit=None):
                            if not user.bot:
                                entrants[user.id] = user
                    except discord.HTTPException:
                        log.exception("Could not fetch giveaway participants")
            participants = list(entrants.values())
            random.SystemRandom().shuffle(participants)
            winners = participants[:int(data["winner_count"])]
            data["ended"] = True
            data["ended_at"] = int(discord.utils.utcnow().timestamp())
            data["winner_ids"] = [user.id for user in winners]
            data["winner_history"] = list(set(data.get("winner_history", [])) | set(data["winner_ids"]))
            save_giveaways(self.giveaways)
            if message is not None:
                try:
                    await message.edit(embed=giveaway_embed(data, ended=True))
                except discord.HTTPException:
                    log.exception("Could not edit giveaway message")
            winner_text = ", ".join(user.mention for user in winners) if winners else "当選者なし（参加者がいませんでした）"
            if channel is not None:
                try:
                    await channel.send(
                        brand_text(f"🎊 **抽選結果：{data['prize']}**\n当選者: {winner_text}\n（{reason}）"),
                        allowed_mentions=discord.AllowedMentions(users=winners),
                    )
                except discord.HTTPException:
                    log.exception("Could not send giveaway result")
            return {"entrants": len(participants), "winners": winners}

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if self.user and payload.user_id == self.user.id:
            return
        data = self.giveaways.get(str(payload.message_id))
        if not data or data.get("ended") or str(payload.emoji) != data["emoji"]:
            return
        if int(discord.utils.utcnow().timestamp()) >= int(data["ends_at"]):
            await self.finish_giveaway(str(payload.message_id), "開催期限")


bot = CombinedBot()


@bot.tree.command(name="ticket-panel", description="チケット作成パネルを設置します。")
@app_commands.default_permissions(manage_guild=True)
@app_commands.guild_only()
async def ticket_panel(interaction: discord.Interaction) -> None:
    if not interaction.permissions.manage_guild:
        await interaction.response.send_message(brand_text("サーバー管理権限が必要です。"), ephemeral=True)
        return
    if not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
        await interaction.response.send_message(brand_text("テキストチャンネル内で実行してください。"), ephemeral=True)
        return
    embed = discord.Embed(
        title="お問い合わせ",
        description="お問い合わせがある場合は、下のボタンを押してチケットを作成してください。\n作成したチケットは、本人とサポート担当者だけが閲覧できます。",
        color=discord.Color.blurple(),
    )
    await interaction.channel.send(embed=embed, view=TicketView())
    await interaction.response.send_message(brand_text("チケットパネルを設置しました。"), ephemeral=True)


@bot.tree.command(name="ticket-close", description="現在のチケットを閉じます。")
@app_commands.guild_only()
async def ticket_close(interaction: discord.Interaction) -> None:
    await close_ticket(interaction)


async def run_services() -> None:
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN が設定されていません。.env.example を参考に設定してください。")
    if not MOD_ROLE_ID or not TICKET_CATEGORY_ID:
        raise RuntimeError("MOD_ROLE_ID と TICKET_CATEGORY_ID を設定してください。")
    app = create_verification_app()
    config = uvicorn.Config(
        app,
        host=os.getenv("VERIFY_WEB_HOST", "0.0.0.0"),
        port=int(os.getenv("VERIFY_WEB_PORT") or os.getenv("PORT", "3000")),
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips=os.getenv("VERIFY_TRUSTED_PROXY_IPS", "127.0.0.1"),
    )
    server = uvicorn.Server(config)
    web_task = asyncio.create_task(server.serve(), name="verification-web")
    bot_task = asyncio.create_task(bot.start(TOKEN), name="discord-bot")
    try:
        done, pending = await asyncio.wait({web_task, bot_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            exception = task.exception()
            if exception:
                raise exception
        if bot_task in done:
            server.should_exit = True
        if web_task in done:
            await bot.close()
    finally:
        server.should_exit = True
        if not bot_task.done():
            await bot.close()
        await asyncio.gather(web_task, bot_task, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(run_services())
