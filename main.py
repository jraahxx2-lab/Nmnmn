import os
import json
import random
import asyncio
import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

MUSIC_BOT_NAME_PREFIX = "بوت اغاني"

TOKEN = os.environ["DISCORD_BOT_TOKEN"]
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE_DIR, "data.json")
IMAGES_DIR = os.path.join(BASE_DIR, "images")
os.makedirs(IMAGES_DIR, exist_ok=True)

# In-memory tracking: where each user came from before entering a temp room
# Key: (guild_id, user_id) -> home_channel_id
user_homes = {}
creating_rooms = set()  # Track (guild_id, user_id) currently creating a room to prevent duplicates


def load_data():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"guilds": {}, "temp_rooms": {}}


def save_data():
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


intents = discord.Intents.default()
intents.members = True
intents.voice_states = True
intents.guilds = True
intents.messages = True

bot = commands.Bot(command_prefix="!", intents=intents)
data = load_data()


def get_guild_config(guild_id):
    return data["guilds"].get(str(guild_id))


def set_guild_config(guild_id, cfg):
    data["guilds"][str(guild_id)] = cfg
    save_data()


def find_user_room(guild_id, user_id, guild=None):
    """Find the user's temp room. If guild is provided, prune stale entries (channels
    that no longer exist) and return only a real, currently-existing room."""
    found = None
    stale = []
    for room_id, info in list(data["temp_rooms"].items()):
        if info["guild_id"] == str(guild_id) and info["owner_id"] == str(user_id):
            if guild is not None and guild.get_channel(int(room_id)) is None:
                stale.append(room_id)
                continue
            found = (room_id, info)
            break
    # Drop stale rooms
    if stale:
        for rid in stale:
            data["temp_rooms"].pop(rid, None)
        save_data()
    return found if found else (None, None)


def cleanup_stale_rooms():
    """Remove any temp_rooms entries whose channel no longer exists."""
    removed = 0
    for room_id, info in list(data["temp_rooms"].items()):
        guild = bot.get_guild(int(info["guild_id"]))
        if not guild:
            continue
        if guild.get_channel(int(room_id)) is None:
            data["temp_rooms"].pop(room_id, None)
            removed += 1
    if removed:
        save_data()
        print(f"🧹 Cleaned {removed} stale temp room(s) from data.json")


async def cleanup_empty_rooms():
    """Delete any tracked temp voice channels that have no human members.
    Also scans the temp category for orphan empty channels not tracked in data.
    Skips rooms created within the last 60 seconds to avoid race conditions
    with newly-created rooms where the user hasn't fully connected yet."""
    import time
    now = time.time()
    removed = 0

    # 1) Clean tracked temp rooms
    for room_id, info in list(data["temp_rooms"].items()):
        guild = bot.get_guild(int(info["guild_id"]))
        if not guild:
            continue
        ch = guild.get_channel(int(room_id))
        if ch is None:
            data["temp_rooms"].pop(room_id, None)
            removed += 1
            continue
        # Grace period: skip rooms created less than 60 seconds ago
        created_at = info.get("created_at", 0)
        if created_at and (now - created_at) < 60:
            continue
        non_bot_members = [m for m in ch.members if not m.bot]
        if not non_bot_members:
            try:
                await return_music_bot_home(guild, info)
            except Exception:
                pass
            try:
                await ch.delete(reason="Cleanup: empty temp room")
            except Exception:
                pass
            data["temp_rooms"].pop(room_id, None)
            removed += 1

    # 2) Scan each guild's temp category for orphan empty voice channels
    for guild_id_str, cfg in list(data.get("guilds", {}).items()):
        category_id = cfg.get("category_id")
        lobby_id = cfg.get("lobby_id")
        if not category_id:
            continue
        guild = bot.get_guild(int(guild_id_str))
        if not guild:
            continue
        category = guild.get_channel(int(category_id))
        if not category or not isinstance(category, discord.CategoryChannel):
            continue
        for vc in category.voice_channels:
            # Don't touch the lobby
            if lobby_id and str(vc.id) == str(lobby_id):
                continue
            # Skip if it's a tracked room within grace period
            tracked = data["temp_rooms"].get(str(vc.id))
            if tracked:
                created_at = tracked.get("created_at", 0)
                if created_at and (now - created_at) < 60:
                    continue
            # Delete if empty of humans
            non_bot_members = [m for m in vc.members if not m.bot]
            if not non_bot_members:
                try:
                    await vc.delete(reason="Cleanup: orphan empty voice channel in temp category")
                    removed += 1
                except Exception:
                    pass
                data["temp_rooms"].pop(str(vc.id), None)

    if removed:
        save_data()
        print(f"🧹 Cleaned {removed} empty temp room(s)")


def pop_home(guild, user_id):
    """Pop the user's home voice channel and return it (or None)."""
    home_id = user_homes.pop((guild.id, user_id), None)
    if not home_id:
        return None
    return guild.get_channel(home_id)


def find_panel_image(guild_id):
    """Find a stored panel image for this guild."""
    for ext in ("png", "jpg", "jpeg", "gif", "webp"):
        p = os.path.join(IMAGES_DIR, f"{guild_id}.{ext}")
        if os.path.exists(p):
            return p
    return None


def clear_panel_images(guild_id):
    for ext in ("png", "jpg", "jpeg", "gif", "webp"):
        p = os.path.join(IMAGES_DIR, f"{guild_id}.{ext}")
        if os.path.exists(p):
            try:
                os.remove(p)
            except Exception:
                pass


# ----------------------------
# Modals
# ----------------------------

class RenameModal(ui.Modal, title="تغيير اسم الروم"):
    name = ui.TextInput(label="الاسم الجديد", max_length=100, required=True)

    def __init__(self, channel):
        super().__init__()
        self.channel = channel

    async def on_submit(self, interaction: discord.Interaction):
        try:
            await self.channel.edit(name=str(self.name))
            await interaction.response.send_message(
                f"تم تغيير الاسم إلى: **{self.name}**", ephemeral=True
            )
        except discord.HTTPException as e:
            await interaction.response.send_message(
                f"ما قدرت أغيّر الاسم: {e}", ephemeral=True
            )


class LimitModal(ui.Modal, title="تغيير حد الأعضاء"):
    limit = ui.TextInput(
        label="العدد (0-99)، اكتب 0 لإلغاء الحد",
        max_length=2,
        required=True,
    )

    def __init__(self, channel):
        super().__init__()
        self.channel = channel

    async def on_submit(self, interaction: discord.Interaction):
        try:
            n = int(str(self.limit))
            if n < 0 or n > 99:
                raise ValueError()
        except ValueError:
            await interaction.response.send_message(
                "اكتب رقم بين 0 و 99.", ephemeral=True
            )
            return
        await self.channel.edit(user_limit=n)
        if n == 0:
            await interaction.response.send_message("تم إلغاء الحد.", ephemeral=True)
        else:
            await interaction.response.send_message(
                f"تم تعيين الحد إلى {n}.", ephemeral=True
            )


# ----------------------------
# Selects
# ----------------------------

class UserActionView(ui.View):
    def __init__(self, channel, action):
        super().__init__(timeout=60)
        self.channel = channel
        self.action = action

    @ui.select(cls=ui.UserSelect, placeholder="اختر العضو")
    async def select_user(self, interaction: discord.Interaction, select: ui.UserSelect):
        user = select.values[0]
        member = interaction.guild.get_member(user.id)
        if not member:
            await interaction.response.send_message("ما لقيت العضو.", ephemeral=True)
            return
        if member.id == interaction.user.id:
            await interaction.response.send_message(
                "ما تقدر تطبّق الأمر على نفسك.", ephemeral=True
            )
            return

        ch = self.channel
        action = self.action
        try:
            if action == "kick":
                if member.voice and member.voice.channel == ch:
                    home_ch = pop_home(interaction.guild, member.id)
                    await member.move_to(home_ch)
                    if home_ch:
                        await interaction.response.send_message(
                            f"تم طرد {member.mention} ورجّعته إلى {home_ch.mention}.",
                            ephemeral=True,
                        )
                    else:
                        await interaction.response.send_message(
                            f"تم طرد {member.mention}.", ephemeral=True
                        )
                else:
                    await interaction.response.send_message(
                        "العضو مو موجود في الروم.", ephemeral=True
                    )
            elif action == "ban":
                await ch.set_permissions(member, connect=False, view_channel=True)
                if member.voice and member.voice.channel == ch:
                    home_ch = pop_home(interaction.guild, member.id)
                    await member.move_to(home_ch)
                await interaction.response.send_message(
                    f"تم حظر {member.mention} من الروم.", ephemeral=True
                )
            elif action == "unban":
                await ch.set_permissions(member, overwrite=None)
                await interaction.response.send_message(
                    f"تم إلغاء حظر {member.mention}.", ephemeral=True
                )
            elif action == "allow":
                await ch.set_permissions(
                    member, connect=True, view_channel=True
                )
                await interaction.response.send_message(
                    f"تم السماح لـ {member.mention}.", ephemeral=True
                )
            elif action == "unallow":
                await ch.set_permissions(member, overwrite=None)
                await interaction.response.send_message(
                    f"تم إلغاء السماح لـ {member.mention}.", ephemeral=True
                )
        except discord.Forbidden:
            await interaction.response.send_message(
                "ما عندي صلاحيات كافية. تأكد من إعطاء البوت صلاحية إدارة القنوات وتحريك الأعضاء.",
                ephemeral=True,
            )


def get_banned_members(channel: discord.VoiceChannel):
    """Return all members explicitly denied connect on the channel."""
    result = []
    for target, ow in channel.overwrites.items():
        if isinstance(target, discord.Member) and ow.connect is False:
            result.append(target)
    return result


def get_allowed_members(channel: discord.VoiceChannel, owner_id=None):
    """Return all members explicitly allowed connect, excluding the room owner."""
    result = []
    owner_int = int(owner_id) if owner_id else None
    for target, ow in channel.overwrites.items():
        if isinstance(target, discord.Member) and ow.connect is True:
            if owner_int and target.id == owner_int:
                continue
            result.append(target)
    return result


class TransferOwnerView(ui.View):
    def __init__(self, channel):
        super().__init__(timeout=60)
        self.channel = channel

    @ui.select(cls=ui.UserSelect, placeholder="اختر المالك الجديد")
    async def select_user(self, interaction: discord.Interaction, select: ui.UserSelect):
        user = select.values[0]
        member = interaction.guild.get_member(user.id)
        if not member:
            await interaction.response.send_message("ما لقيت العضو.", ephemeral=True)
            return
        if member.bot:
            await interaction.response.send_message(
                "ما تقدر تنقل الملكية لبوت.", ephemeral=True
            )
            return
        if member.id == interaction.user.id:
            await interaction.response.send_message(
                "أنت أصلاً المالك.", ephemeral=True
            )
            return

        ch = self.channel
        room_info = data["temp_rooms"].get(str(ch.id))
        if not room_info:
            await interaction.response.send_message(
                "ما لقيت بيانات الروم.", ephemeral=True
            )
            return

        if str(room_info.get("owner_id")) != str(interaction.user.id):
            await interaction.response.send_message(
                "أنت مو مالك هذا الروم.", ephemeral=True
            )
            return

        try:
            # Give the new owner full control permissions
            await ch.set_permissions(
                member,
                connect=True,
                view_channel=True,
                manage_channels=True,
                move_members=True,
                speak=True,
            )
            # Strip the old owner's elevated permissions back to default
            await ch.set_permissions(interaction.user, overwrite=None)
        except discord.Forbidden:
            await interaction.response.send_message(
                "ما عندي صلاحية لتعديل الصلاحيات.", ephemeral=True
            )
            return

        # Rename the room to the new owner's name
        try:
            await ch.edit(name=f"{member.display_name} channel")
        except (discord.Forbidden, discord.HTTPException):
            pass

        room_info["owner_id"] = str(member.id)
        save_data()

        # Clean up any other room the new owner already owned, so they don't
        # end up owning two rooms (the transferred one + their original)
        deleted_extra = False
        for other_room_id, other_info in list(data["temp_rooms"].items()):
            if other_room_id == str(ch.id):
                continue
            if (
                other_info.get("guild_id") == str(interaction.guild.id)
                and other_info.get("owner_id") == str(member.id)
            ):
                other_ch = interaction.guild.get_channel(int(other_room_id))
                if other_ch is None:
                    data["temp_rooms"].pop(other_room_id, None)
                    save_data()
                    continue
                non_bot = [m for m in other_ch.members if not m.bot]
                if not non_bot:
                    try:
                        await return_music_bot_home(interaction.guild, other_info)
                    except Exception:
                        pass
                    try:
                        await other_ch.delete(reason="Transfer: new owner already owned an empty room")
                        deleted_extra = True
                    except Exception:
                        pass
                    data["temp_rooms"].pop(other_room_id, None)
                    save_data()

        msg = f"تم نقل ملكية الروم إلى {member.mention} وتغيير اسم الروم."
        if deleted_extra:
            msg += "\nتم حذف روم المالك الجديد القديم لأنه كان فاضي."
        await interaction.response.send_message(msg, ephemeral=True)


class BannedListSelect(ui.Select):
    def __init__(self, channel, members):
        self.channel = channel
        options = [
            discord.SelectOption(
                label=(m.display_name or m.name)[:100], value=str(m.id)
            )
            for m in members[:25]
        ]
        super().__init__(
            placeholder="اختر العضو لإلغاء حظره", options=options, min_values=1, max_values=1
        )

    async def callback(self, interaction: discord.Interaction):
        member = interaction.guild.get_member(int(self.values[0]))
        if not member:
            await interaction.response.send_message("ما لقيت العضو.", ephemeral=True)
            return
        try:
            await self.channel.set_permissions(member, overwrite=None)
            await interaction.response.send_message(
                f"تم إلغاء حظر {member.mention}.", ephemeral=True
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "ما عندي صلاحية.", ephemeral=True
            )


class BannedListView(ui.View):
    def __init__(self, channel, members):
        super().__init__(timeout=60)
        self.add_item(BannedListSelect(channel, members))


class AllowedListSelect(ui.Select):
    def __init__(self, channel, members):
        self.channel = channel
        options = [
            discord.SelectOption(
                label=(m.display_name or m.name)[:100], value=str(m.id)
            )
            for m in members[:25]
        ]
        super().__init__(
            placeholder="اختر العضو لإلغاء السماح", options=options, min_values=1, max_values=1
        )

    async def callback(self, interaction: discord.Interaction):
        member = interaction.guild.get_member(int(self.values[0]))
        if not member:
            await interaction.response.send_message("ما لقيت العضو.", ephemeral=True)
            return
        try:
            await self.channel.set_permissions(member, overwrite=None)
            await interaction.response.send_message(
                f"تم إلغاء السماح لـ {member.mention}.", ephemeral=True
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "ما عندي صلاحية.", ephemeral=True
            )


class AllowedListView(ui.View):
    def __init__(self, channel, members):
        super().__init__(timeout=60)
        self.add_item(AllowedListSelect(channel, members))


class InviteUserView(ui.View):
    def __init__(self, channel):
        super().__init__(timeout=60)
        self.channel = channel

    @ui.select(cls=ui.UserSelect, placeholder="اختر العضو لاستدعائه")
    async def select_user(self, interaction: discord.Interaction, select: ui.UserSelect):
        user = select.values[0]
        if user.bot:
            await interaction.response.send_message(
                "ما تقدر تستدعي بوت.", ephemeral=True
            )
            return
        try:
            invite = await self.channel.create_invite(
                max_age=600, max_uses=1, reason="استدعاء عضو"
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "ما عندي صلاحية إنشاء دعوة.", ephemeral=True
            )
            return

        msg = (
            f"{interaction.user.mention} يستدعيك لرومه «{self.channel.name}»\n"
            f"{invite.url}"
        )
        try:
            dm = await user.create_dm()
            await dm.send(msg)
            await interaction.response.send_message(
                f"تم إرسال دعوة لـ {user.mention} في الخاص.", ephemeral=True
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                f"ما قدرت أرسل لـ {user.mention} (الخاص مغلق).\nالرابط: {invite.url}",
                ephemeral=True,
            )


def find_music_bots(guild: discord.Guild):
    """Return all bot members whose display name starts with the music bot prefix."""
    bots = []
    for m in guild.members:
        if not m.bot:
            continue
        name = (m.nick or m.display_name or m.name or "").strip()
        if name.startswith(MUSIC_BOT_NAME_PREFIX):
            bots.append(m)
    return bots


def busy_music_bot_ids():
    """Return set of music bot IDs currently assigned to other temp rooms."""
    return {
        info.get("music_bot_id")
        for info in data["temp_rooms"].values()
        if info.get("music_bot_id")
    }


async def send_old_bot_home(guild: discord.Guild, channel: discord.VoiceChannel, room_info: dict):
    """Move the room's currently-assigned music bot back to its home channel."""
    old_id = room_info.get("music_bot_id")
    if not old_id:
        return
    old_member = guild.get_member(int(old_id))
    if not old_member:
        return
    home_id = room_info.get("music_bot_home_id")
    home_ch = guild.get_channel(int(home_id)) if home_id else None
    try:
        await channel.set_permissions(old_member, overwrite=None)
    except Exception:
        pass
    if (
        old_member.voice
        and old_member.voice.channel
        and old_member.voice.channel.id == channel.id
    ):
        try:
            if home_ch:
                await old_member.move_to(home_ch)
            else:
                await old_member.move_to(None)
        except Exception:
            pass


async def assign_random_music_bot(interaction: discord.Interaction, channel: discord.VoiceChannel):
    """Pick a random music bot and pull it. If a previous one is here, send it home first."""
    room_info = data["temp_rooms"].get(str(channel.id))
    if not room_info:
        await interaction.followup.send("ما لقيت بيانات الروم.", ephemeral=True)
        return

    cfg = get_guild_config(interaction.guild.id) or {}
    source_id = cfg.get("music_source_id")
    source_ch = (
        interaction.guild.get_channel(int(source_id)) if source_id else None
    )

    # Build the candidate pool:
    #   1) Bots currently sitting inside the configured source channel, OR
    #   2) Fallback: bots whose display name starts with the music bot prefix.
    if source_ch and isinstance(source_ch, (discord.VoiceChannel, discord.StageChannel)):
        candidates = [m for m in source_ch.members if m.bot]
    else:
        candidates = find_music_bots(interaction.guild)

    if not candidates:
        if source_ch:
            await interaction.followup.send(
                f"ما فيه بوتات داخل {source_ch.mention}.", ephemeral=True
            )
        else:
            await interaction.followup.send(
                f"ما فيه بوتات أغاني. سوّ `/music-source` أو خلي أسماء البوتات تبدأ بـ «{MUSIC_BOT_NAME_PREFIX}».",
                ephemeral=True,
            )
        return

    old_id = room_info.get("music_bot_id")

    # Filter out the current bot so we always swap to a different one
    pool = [b for b in candidates if str(b.id) != old_id]
    if not pool:
        await interaction.followup.send(
            "ما فيه بوت أغاني ثاني متاح غير اللي عندك.", ephemeral=True
        )
        return

    # Skip bots that are already busy in OTHER temp rooms
    busy = busy_music_bot_ids() - ({old_id} if old_id else set())
    free = [b for b in pool if str(b.id) not in busy]
    if not free:
        await interaction.followup.send(
            "كل بوتات الأغاني مشغولة في رومات ثانية حالياً.", ephemeral=True
        )
        return

    bot_member = random.choice(free)

    # Send the previous bot back to its home channel before assigning the new one
    if old_id and int(old_id) != bot_member.id:
        await send_old_bot_home(interaction.guild, channel, room_info)

    # Save new assignment + remember its home (current voice channel, or the source channel)
    room_info["music_bot_id"] = str(bot_member.id)
    if bot_member.voice and bot_member.voice.channel:
        room_info["music_bot_home_id"] = str(bot_member.voice.channel.id)
    elif source_ch:
        room_info["music_bot_home_id"] = str(source_ch.id)
    else:
        room_info["music_bot_home_id"] = None
    save_data()

    try:
        await channel.set_permissions(
            bot_member, connect=True, view_channel=True, speak=True
        )
    except Exception:
        pass

    if bot_member.voice and bot_member.voice.channel:
        try:
            await bot_member.move_to(channel)
            await interaction.followup.send(
                f"تم سحب {bot_member.mention} للروم.", ephemeral=True
            )
            return
        except discord.Forbidden:
            await interaction.followup.send(
                "ما عندي صلاحية تحريك البوت.", ephemeral=True
            )
            return

    await interaction.followup.send(
        f"تم اعتماد {bot_member.mention} كبوت أغاني للروم.\n"
        f"البوت مو موصل حالياً، شغّل أمر التشغيل تبعه (مثل /play) من داخل الروم وراح يدخل مباشرة.",
        ephemeral=True,
    )


# ----------------------------
# Persistent Control Panel
# ----------------------------

class ControlPanel(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def get_user_room(self, interaction: discord.Interaction):
        guild = interaction.guild
        user = interaction.user
        cfg = get_guild_config(guild.id)
        category_id = cfg.get("category_id") if cfg else None
        lobby_id = cfg.get("lobby_id") if cfg else None

        # 1) Prefer the voice channel the user is currently in (if it's a temp room)
        voice_state = getattr(user, "voice", None)
        if voice_state and voice_state.channel:
            vc = voice_state.channel
            is_temp = False
            # Tracked as temp room?
            if str(vc.id) in data["temp_rooms"]:
                is_temp = True
            # In the temp category and not the lobby?
            elif (
                category_id
                and vc.category
                and str(vc.category.id) == str(category_id)
                and (not lobby_id or str(vc.id) != str(lobby_id))
            ):
                is_temp = True
            if is_temp:
                # Auto-recover missing tracking data
                if str(vc.id) not in data["temp_rooms"]:
                    import time
                    data["temp_rooms"][str(vc.id)] = {
                        "guild_id": str(guild.id),
                        "owner_id": str(user.id),
                        "music_bot_id": None,
                        "created_at": time.time(),
                    }
                    save_data()
                return vc

        # 2) Fallback: user owns a room per data
        room_id, info = find_user_room(guild.id, user.id, guild=guild)
        if room_id:
            ch = guild.get_channel(int(room_id))
            if ch:
                return ch

        await interaction.response.send_message(
            "ما عندك روم مؤقت. ادخل لوبي الإنشاء أول.", ephemeral=True
        )
        return None

    @ui.button(label="قفل", style=discord.ButtonStyle.secondary, custom_id="tc:lock", row=0)
    async def lock(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await ch.set_permissions(interaction.guild.default_role, connect=False)
        await interaction.response.send_message("تم قفل الروم.", ephemeral=True)

    @ui.button(label="افتح", style=discord.ButtonStyle.secondary, custom_id="tc:unlock", row=0)
    async def unlock(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        ow = ch.overwrites_for(interaction.guild.default_role)
        ow.connect = None
        await ch.set_permissions(interaction.guild.default_role, overwrite=ow)
        await interaction.response.send_message("تم فتح الروم.", ephemeral=True)

    @ui.button(label="اظهار", style=discord.ButtonStyle.secondary, custom_id="tc:show", row=0)
    async def show(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        ow = ch.overwrites_for(interaction.guild.default_role)
        ow.view_channel = None
        await ch.set_permissions(interaction.guild.default_role, overwrite=ow)
        await interaction.response.send_message("تم إظهار الروم.", ephemeral=True)

    @ui.button(label="اخفاء", style=discord.ButtonStyle.secondary, custom_id="tc:hide", row=0)
    async def hide(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await ch.set_permissions(interaction.guild.default_role, view_channel=False)
        await interaction.response.send_message("تم إخفاء الروم.", ephemeral=True)

    @ui.button(label="طرد", style=discord.ButtonStyle.secondary, custom_id="tc:kick", row=1)
    async def kick(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await interaction.response.send_message(
            "اختر العضو اللي تبي تطرده:",
            view=UserActionView(ch, "kick"),
            ephemeral=True,
        )

    @ui.button(label="حظر", style=discord.ButtonStyle.secondary, custom_id="tc:ban", row=1)
    async def ban(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await interaction.response.send_message(
            "اختر العضو اللي تبي تحظره:",
            view=UserActionView(ch, "ban"),
            ephemeral=True,
        )

    @ui.button(label="إلغاء الحظر", style=discord.ButtonStyle.secondary, custom_id="tc:unban", row=1)
    async def unban(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await interaction.response.send_message(
            "اختر العضو اللي تبي تلغي حظره:",
            view=UserActionView(ch, "unban"),
            ephemeral=True,
        )

    @ui.button(label="الاسم", style=discord.ButtonStyle.secondary, custom_id="tc:rename", row=1)
    async def rename(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await interaction.response.send_modal(RenameModal(ch))

    @ui.button(label="الحد", style=discord.ButtonStyle.secondary, custom_id="tc:limit", row=2)
    async def limit_btn(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await interaction.response.send_modal(LimitModal(ch))

    @ui.button(label="بوت اغاني", style=discord.ButtonStyle.secondary, custom_id="tc:music", row=2)
    async def music(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await interaction.response.defer(ephemeral=True)
        await assign_random_music_bot(interaction, ch)

    @ui.button(label="استدعاء", style=discord.ButtonStyle.secondary, custom_id="tc:invite", row=2)
    async def invite(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await interaction.response.send_message(
            "اختر العضو اللي تبي تستدعيه (راح يوصله الرابط في الخاص):",
            view=InviteUserView(ch),
            ephemeral=True,
        )

    @ui.button(label="تأمين الروم", style=discord.ButtonStyle.secondary, custom_id="tc:secure", row=2)
    async def secure(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        try:
            await ch.set_permissions(
                interaction.guild.default_role, connect=False, view_channel=False
            )
            await ch.edit(user_limit=1)
            await interaction.response.send_message(
                "تم تأمين الروم: مقفل + مخفي + الحد ١.\n"
                "استخدم أزرار «افتح» و«اظهار» و«الحد» لإلغاء التأمين.",
                ephemeral=True,
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "ما عندي صلاحية كاملة لتأمين الروم.", ephemeral=True
            )

    @ui.button(label="قائمة المحظورين", style=discord.ButtonStyle.secondary, custom_id="tc:banned_list", row=3)
    async def banned_list(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        members = get_banned_members(ch)
        if not members:
            await interaction.response.send_message(
                "ما فيه أحد محظور في الروم.", ephemeral=True
            )
            return
        names = "\n".join(f"- {m.mention}" for m in members)
        await interaction.response.send_message(
            f"**المحظورون ({len(members)}):**\n{names}",
            view=BannedListView(ch, members),
            ephemeral=True,
        )

    @ui.button(label="قائمة المسموحين", style=discord.ButtonStyle.secondary, custom_id="tc:allowed_list", row=3)
    async def allowed_list(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        room_info = data["temp_rooms"].get(str(ch.id), {})
        members = get_allowed_members(ch, owner_id=room_info.get("owner_id"))
        if not members:
            await interaction.response.send_message(
                "ما فيه أحد عنده سماح خاص في الروم.", ephemeral=True
            )
            return
        names = "\n".join(f"- {m.mention}" for m in members)
        await interaction.response.send_message(
            f"**المسموح لهم ({len(members)}):**\n{names}",
            view=AllowedListView(ch, members),
            ephemeral=True,
        )

    @ui.button(label="نقل الملكية", style=discord.ButtonStyle.secondary, custom_id="tc:transfer", row=3)
    async def transfer(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await interaction.response.send_message(
            "اختر العضو اللي تبي تنقل له ملكية الروم:",
            view=TransferOwnerView(ch),
            ephemeral=True,
        )

    @ui.button(label="إخلاء الروم", style=discord.ButtonStyle.secondary, custom_id="tc:purge", row=3)
    async def purge(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await interaction.response.defer(ephemeral=True)
        room_info = data["temp_rooms"].get(str(ch.id), {})
        owner_id = int(room_info.get("owner_id", 0))
        music_bot_id = room_info.get("music_bot_id")
        music_bot_int = int(music_bot_id) if music_bot_id else None

        kicked = 0
        failed = 0
        for member in list(ch.members):
            if member.id == owner_id:
                continue
            if music_bot_int and member.id == music_bot_int:
                continue
            try:
                home_ch = pop_home(interaction.guild, member.id) if not member.bot else None
                await member.move_to(home_ch)
                kicked += 1
            except Exception:
                failed += 1

        msg = f"تم إخلاء الروم. عدد المطرودين: **{kicked}**."
        if failed:
            msg += f"\nفشل طرد: {failed}."
        await interaction.followup.send(msg, ephemeral=True)

    @ui.button(label="سماح", style=discord.ButtonStyle.success, custom_id="tc:allow", row=4)
    async def allow(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await interaction.response.send_message(
            "اختر العضو اللي تبي تسمح له:",
            view=UserActionView(ch, "allow"),
            ephemeral=True,
        )

    @ui.button(label="إلغاء السماح", style=discord.ButtonStyle.danger, custom_id="tc:unallow", row=4)
    async def unallow(self, interaction: discord.Interaction, button: ui.Button):
        ch = await self.get_user_room(interaction)
        if not ch:
            return
        await interaction.response.send_message(
            "اختر العضو اللي تبي تلغي السماح له:",
            view=UserActionView(ch, "unallow"),
            ephemeral=True,
        )


# ----------------------------
# Slash Command: /setup
# ----------------------------

@bot.tree.command(name="setup", description="إعداد بوت الرومات المؤقتة")
@app_commands.describe(
    lobby="القناة الصوتية اللي يدخلها العضو لإنشاء روم مؤقت",
    category="التصنيف اللي راح تنشأ فيه الرومات",
    control_channel="قناة الكنترول — اللوحة راح تنحط فيها كمان",
    image="صورة التعليمات (اختيارية، تنحط مع الأزرار بدون Embed)",
)
@app_commands.default_permissions(administrator=True)
async def setup_cmd(
    interaction: discord.Interaction,
    lobby: discord.VoiceChannel,
    category: discord.CategoryChannel,
    control_channel: discord.TextChannel = None,
    image: discord.Attachment = None,
):
    await interaction.response.defer(ephemeral=True)

    if image:
        if not image.content_type or not image.content_type.startswith("image/"):
            await interaction.followup.send(
                "الملف لازم يكون صورة.", ephemeral=True
            )
            return

    cfg = {
        "lobby_id": str(lobby.id),
        "category_id": str(category.id),
    }
    if control_channel:
        cfg["control_channel_id"] = str(control_channel.id)

    if image:
        clear_panel_images(interaction.guild.id)
        ext = "png"
        if image.filename and "." in image.filename:
            ext = image.filename.rsplit(".", 1)[-1].lower()
            if ext not in ("png", "jpg", "jpeg", "gif", "webp"):
                ext = "png"
        img_path = os.path.join(IMAGES_DIR, f"{interaction.guild.id}.{ext}")
        try:
            await image.save(img_path)
        except Exception as e:
            await interaction.followup.send(
                f"ما قدرت أحفظ الصورة: {e}", ephemeral=True
            )
            return

    set_guild_config(interaction.guild.id, cfg)

    # Post static panel in the control channel (if provided)
    control_status = ""
    if control_channel:
        try:
            img_path = find_panel_image(interaction.guild.id)
            if img_path:
                msg = await control_channel.send(
                    file=discord.File(img_path),
                    view=ControlPanel(),
                )
            else:
                msg = await control_channel.send(
                    content="**لوحة التحكم بالرومات المؤقتة**",
                    view=ControlPanel(),
                )
            cfg["control_panel_msg_id"] = str(msg.id)
            set_guild_config(interaction.guild.id, cfg)
            control_status = f"\nقناة الكنترول: {control_channel.mention}"
        except discord.Forbidden:
            control_status = (
                f"\nما عندي صلاحية إرسال رسائل في {control_channel.mention}."
            )

    img_path = find_panel_image(interaction.guild.id)
    await interaction.followup.send(
        f"تم الإعداد بنجاح.\n"
        f"لوبي الإنشاء: {lobby.mention}\n"
        f"التصنيف: **{category.name}**\n"
        f"اللوحة راح تنحط في شات كل روم تلقائياً"
        f"{control_status}\n"
        f"{'صورة التعليمات: محفوظة' if img_path else ''}",
        ephemeral=True,
    )


@bot.tree.command(
    name="music-source",
    description="حدّد القناة الصوتية اللي فيها بوتات الأغاني (تنسحب منها عشوائي)",
)
@app_commands.describe(
    channel_id="ايدي الروم الصوتي اللي يحتوي بوتات الأغاني (مثلاً: 1234567890)"
)
@app_commands.default_permissions(administrator=True)
async def music_source_cmd(interaction: discord.Interaction, channel_id: str):
    await interaction.response.defer(ephemeral=True)
    cid = channel_id.strip()
    if not cid.isdigit():
        await interaction.followup.send(
            "ايدي غير صحيح. لازم يكون أرقام فقط.", ephemeral=True
        )
        return
    ch = interaction.guild.get_channel(int(cid))
    if not ch or not isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
        await interaction.followup.send(
            "ما لقيت قناة صوتية بهذا الايدي في السيرفر.", ephemeral=True
        )
        return

    cfg = get_guild_config(interaction.guild.id) or {}
    cfg["music_source_id"] = str(ch.id)
    set_guild_config(interaction.guild.id, cfg)

    bot_count = len([m for m in ch.members if m.bot])
    await interaction.followup.send(
        f"تم حفظ {ch.mention} كمصدر بوتات الأغاني.\n"
        f"عدد البوتات داخل القناة الحين: **{bot_count}**\n"
        f"كل ما تضغط زر «بوت اغاني» راح يسحب لك واحد عشوائي منهم.",
        ephemeral=True,
    )


@bot.tree.command(
    name="reload-panel",
    description="إعادة إرسال لوحة التحكم في قناة الكنترول (للمشرفين)",
)
@app_commands.default_permissions(administrator=True)
async def reload_panel_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    cfg = get_guild_config(interaction.guild.id)
    if not cfg:
        await interaction.followup.send(
            "لازم تسوي `/setup` أول.", ephemeral=True
        )
        return

    control_channel_id = cfg.get("control_channel_id")
    if control_channel_id:
        target = interaction.guild.get_channel(int(control_channel_id))
        if not target:
            await interaction.followup.send(
                "ما لقيت قناة الكنترول، سوّ `/setup` من جديد.", ephemeral=True
            )
            return
    else:
        target = interaction.channel

    # Delete the previous panel message if it exists
    old_msg_id = cfg.get("control_panel_msg_id")
    if old_msg_id:
        try:
            old_msg = await target.fetch_message(int(old_msg_id))
            await old_msg.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    try:
        img_path = find_panel_image(interaction.guild.id)
        if img_path:
            new_msg = await target.send(file=discord.File(img_path), view=ControlPanel())
        else:
            new_msg = await target.send(
                content="**لوحة التحكم بالرومات المؤقتة**", view=ControlPanel()
            )
        cfg["control_panel_msg_id"] = str(new_msg.id)
        set_guild_config(interaction.guild.id, cfg)
    except discord.Forbidden:
        await interaction.followup.send(
            f"ما عندي صلاحية إرسال رسائل في {target.mention}.", ephemeral=True
        )
        return

    await interaction.followup.send(
        f"تم تحديث اللوحة في {target.mention}.", ephemeral=True
    )


# ----------------------------
# Voice State Handler
# ----------------------------

async def return_music_bot_home(guild: discord.Guild, room_info: dict):
    """Move the room's music bot back to its original (home) voice channel."""
    bot_id = room_info.get("music_bot_id")
    home_id = room_info.get("music_bot_home_id")
    if not bot_id:
        return
    bot_member = guild.get_member(int(bot_id))
    if not bot_member or not bot_member.voice or not bot_member.voice.channel:
        return
    target = guild.get_channel(int(home_id)) if home_id else None
    try:
        if target:
            await bot_member.move_to(target)
        else:
            await bot_member.move_to(None)
    except Exception as e:
        print(f"Error returning music bot home: {e}")


@bot.event
async def on_message(message: discord.Message):
    # Ignore DMs
    if not message.guild:
        return
    # Don't delete bot's own messages (the panel itself)
    if bot.user and message.author.id == bot.user.id:
        return
    cfg = get_guild_config(message.guild.id)
    if not cfg:
        return
    control_channel_id = cfg.get("control_channel_id")
    if control_channel_id and str(message.channel.id) == str(control_channel_id):
        try:
            await message.delete()
            print(f"🗑️ Deleted message from {message.author} in control channel")
        except discord.Forbidden:
            print(f"⚠️ Missing permission to delete in #{message.channel.name} (need Manage Messages)")
        except (discord.NotFound, discord.HTTPException) as e:
            print(f"⚠️ Failed to delete message: {e}")


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
):
    cfg = get_guild_config(member.guild.id)
    lobby_id = cfg.get("lobby_id") if cfg else None

    # Bot joined a temp room - check approved music bot
    if member.bot and after.channel and after.channel != before.channel:
        room_info = data["temp_rooms"].get(str(after.channel.id))
        if room_info and member.id != bot.user.id:
            approved = room_info.get("music_bot_id")
            if not approved or str(member.id) != approved:
                try:
                    await member.move_to(None)
                except Exception:
                    pass
                return

    # Track "home" for non-bot users
    if not member.bot and after.channel and after.channel != before.channel:
        # User joined the lobby -> capture their previous channel as home
        if lobby_id and str(after.channel.id) == lobby_id:
            if before.channel and before.channel.id != after.channel.id:
                user_homes[(member.guild.id, member.id)] = before.channel.id
        # User joined a temp room from somewhere else (not from lobby)
        elif str(after.channel.id) in data["temp_rooms"]:
            if before.channel and before.channel.id != after.channel.id:
                if not lobby_id or str(before.channel.id) != lobby_id:
                    if (member.guild.id, member.id) not in user_homes:
                        user_homes[(member.guild.id, member.id)] = before.channel.id

    # User joined lobby -> create temp room (one room per user max)
    if (
        cfg
        and after.channel
        and str(after.channel.id) == lobby_id
        and not member.bot
    ):
        # Prevent duplicate room creation if multiple voice events fire concurrently
        creation_key = (member.guild.id, member.id)
        if creation_key in creating_rooms:
            return
        creating_rooms.add(creation_key)
        try:
            # Enforce 1 room per user: if they already own a room, move them to it instead
            existing_room_id, _ = find_user_room(
                member.guild.id, member.id, guild=member.guild
            )
            if existing_room_id:
                existing_ch = member.guild.get_channel(int(existing_room_id))
                if existing_ch:
                    try:
                        await member.move_to(existing_ch)
                    except Exception as e:
                        print(f"Error moving user to existing room: {e}")
                    return

            category = member.guild.get_channel(int(cfg["category_id"]))
            if category:
                try:
                    overwrites = {
                        member: discord.PermissionOverwrite(
                            connect=True,
                            view_channel=True,
                            manage_channels=True,
                            move_members=True,
                            speak=True,
                        ),
                        member.guild.me: discord.PermissionOverwrite(
                            connect=True,
                            view_channel=True,
                            manage_channels=True,
                            move_members=True,
                            send_messages=True,
                            attach_files=True,
                            read_message_history=True,
                        ),
                    }
                    new_ch = await member.guild.create_voice_channel(
                        name=f"{member.display_name} channel",
                        category=category,
                        overwrites=overwrites,
                    )
                    import time
                    data["temp_rooms"][str(new_ch.id)] = {
                        "guild_id": str(member.guild.id),
                        "owner_id": str(member.id),
                        "music_bot_id": None,
                        "created_at": time.time(),
                    }
                    save_data()
                    await member.move_to(new_ch)

                    # Post the control panel in the temp room's chat
                    try:
                        img_path = find_panel_image(member.guild.id)
                        if img_path:
                            await new_ch.send(
                                file=discord.File(img_path),
                                view=ControlPanel(),
                            )
                        else:
                            await new_ch.send(
                                content=f"**لوحة التحكم — {member.mention}**",
                                view=ControlPanel(),
                            )
                    except Exception as e:
                        print(f"Error posting panel in temp room: {e}")
                except Exception as e:
                    print(f"Error creating temp room: {e}")
        finally:
            creating_rooms.discard(creation_key)

    # User left a temp room
    if (
        before.channel
        and before.channel != after.channel
        and str(before.channel.id) in data["temp_rooms"]
    ):
        room_info = data["temp_rooms"].get(str(before.channel.id), {})

        # Delete the room if no humans remain
        non_bot_members = [m for m in before.channel.members if not m.bot]
        if not non_bot_members:
            # Send any remaining music bot back home before deleting
            await return_music_bot_home(member.guild, room_info)
            try:
                await before.channel.delete(reason="Temp room empty")
            except Exception:
                pass
            data["temp_rooms"].pop(str(before.channel.id), None)
            save_data()
            # Clean home tracking for everyone whose home was tied to this room
            for key in list(user_homes.keys()):
                if key[0] == member.guild.id and key[1] == member.id:
                    user_homes.pop(key, None)


# ----------------------------
# Bot Lifecycle
# ----------------------------

async def post_panel(channel: discord.abc.Messageable, owner_mention: str = ""):
    """Send the panel (with image if available) to the channel."""
    guild_id = channel.guild.id if hasattr(channel, "guild") and channel.guild else None
    img_path = find_panel_image(guild_id) if guild_id else None
    if img_path:
        await channel.send(file=discord.File(img_path), view=ControlPanel())
    else:
        content = f"**لوحة التحكم — {owner_mention}**" if owner_mention else "**لوحة التحكم**"
        await channel.send(content=content, view=ControlPanel())


@tasks.loop(minutes=10)
async def refresh_control_panels():
    """Every 10 minutes, delete the previous control panel message and re-post it."""
    for guild_id, cfg in list(data["guilds"].items()):
        control_channel_id = cfg.get("control_channel_id")
        if not control_channel_id:
            continue
        try:
            guild = bot.get_guild(int(guild_id))
            if not guild:
                continue
            channel = guild.get_channel(int(control_channel_id))
            if not channel:
                continue

            # Delete the previously stored panel message (if tracked)
            old_msg_id = cfg.get("control_panel_msg_id")
            if old_msg_id:
                try:
                    old_msg = await channel.fetch_message(int(old_msg_id))
                    await old_msg.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

            # Also delete any other recent bot messages in the channel
            # (catches old panels from before message tracking was added)
            try:
                async for msg in channel.history(limit=50):
                    if msg.author.id == bot.user.id:
                        try:
                            await msg.delete()
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                            pass
            except Exception:
                pass

            # Send a fresh panel
            try:
                img_path = find_panel_image(int(guild_id))
                if img_path:
                    new_msg = await channel.send(
                        file=discord.File(img_path), view=ControlPanel()
                    )
                else:
                    new_msg = await channel.send(
                        content="**لوحة التحكم بالرومات المؤقتة**",
                        view=ControlPanel(),
                    )
                cfg["control_panel_msg_id"] = str(new_msg.id)
                save_data()
            except discord.Forbidden:
                pass
        except Exception as e:
            print(f"Error refreshing control panel for guild {guild_id}: {e}")


@refresh_control_panels.before_loop
async def before_control_refresh():
    await bot.wait_until_ready()


@tasks.loop(minutes=5)
async def refresh_temp_room_panels():
    """Every 5 minutes, purge each temp room's chat and re-post the panel."""
    for room_id, info in list(data["temp_rooms"].items()):
        try:
            guild = bot.get_guild(int(info["guild_id"]))
            if not guild:
                continue
            ch = guild.get_channel(int(room_id))
            if not ch:
                continue
            try:
                await ch.purge(limit=None, bulk=True)
            except discord.HTTPException:
                # Fallback: delete one-by-one for messages older than 14 days
                try:
                    async for msg in ch.history(limit=200):
                        try:
                            await msg.delete()
                        except Exception:
                            pass
                except Exception:
                    pass
            owner = guild.get_member(int(info["owner_id"]))
            owner_mention = owner.mention if owner else ""
            await post_panel(ch, owner_mention)
        except Exception as e:
            print(f"Error refreshing panel for room {room_id}: {e}")


@refresh_temp_room_panels.before_loop
async def before_refresh():
    await bot.wait_until_ready()


@tasks.loop(minutes=1)
async def cleanup_rooms_task():
    """Every minute, delete any empty/orphan temp rooms."""
    try:
        await cleanup_empty_rooms()
    except Exception as e:
        print(f"Error in cleanup_rooms_task: {e}")


@cleanup_rooms_task.before_loop
async def before_cleanup():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    bot.add_view(ControlPanel())
    # Sync per-guild so new commands appear instantly (global sync can take up to 1 hour)
    total = 0
    for guild in bot.guilds:
        try:
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
            total += len(synced)
            print(f"✅ Synced {len(synced)} commands to guild {guild.name} ({guild.id})")
        except Exception as e:
            print(f"Failed to sync to {guild.name}: {e}")
    try:
        await bot.tree.sync()
    except Exception:
        pass
    print(f"✅ Total commands synced across {len(bot.guilds)} guild(s): {total}")
    cleanup_stale_rooms()
    await cleanup_empty_rooms()
    if not refresh_temp_room_panels.is_running():
        refresh_temp_room_panels.start()
    if not refresh_control_panels.is_running():
        refresh_control_panels.start()
    if not cleanup_rooms_task.is_running():
        cleanup_rooms_task.start()
    print(f"✅ Logged in as {bot.user} (ID: {bot.user.id})")


if __name__ == "__main__":
    bot.run(TOKEN)
