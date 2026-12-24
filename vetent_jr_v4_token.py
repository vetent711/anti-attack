import os
import re
import time
import asyncio
import logging
import sqlite3
from collections import defaultdict, deque
from threading import Thread

import discord
from discord.ext import commands
from flask import Flask

# ============================================================
# VETENT JR V4.0 - AUTONOMOUS MULTI-SERVER SECURITY BOT
# discord.py 2.x
# ============================================================

# ---------- CONFIG ----------
# Token sẽ được tự động lấy từ Environment Variables (DISCORD_TOKEN) trên Render.com
TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DATABASE_PATH", "vetent_jr.sqlite3")

# Put trusted bot-maintainer Discord IDs here, separated by commas.
# Do NOT put ordinary moderators here.
GLOBAL_WHITELIST_IDS = {
    int(x.strip())
    for x in os.getenv("GLOBAL_WHITELIST_IDS", "").split(",")
    if x.strip().isdigit()
}

# Anti-spam V3: configurable similarity threshold (50%-100%).
# 0.50 is deliberately paired with a 3-message repetition requirement to reduce false positives.
SPAM_MSG_LIMIT = int(os.getenv("SPAM_MSG_LIMIT", "5"))
SPAM_TIME_WINDOW = float(os.getenv("SPAM_TIME_WINDOW", "4"))
SPAM_SIMILARITY_THRESHOLD = min(1.0, max(0.50, float(os.getenv("SPAM_SIMILARITY_THRESHOLD", "0.50"))))
SIMILAR_SPAM_COUNT = int(os.getenv("SIMILAR_SPAM_COUNT", "3"))
SIMILAR_SPAM_WINDOW = float(os.getenv("SIMILAR_SPAM_WINDOW", "8"))
PURGE_LIMIT_PER_CHANNEL = int(os.getenv("PURGE_LIMIT_PER_CHANNEL", "500"))

# Anti-raid: 5 joins in 10 seconds activates lockdown only.
# New joiners are NOT banned, kicked, or quarantined because of raid mode.
RAID_JOIN_LIMIT = 5
RAID_TIME_WINDOW = 10.0

# Audit log retry: Discord audit logs can arrive slightly late.
AUDIT_RETRIES = 6
AUDIT_RETRY_DELAY = 0.8

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("VETENT-JR")

# ---------- OPTIONAL KEEP-ALIVE WEB SERVER ----------
app = Flask(__name__)

@app.route("/")
def home():
    return "VETENT JR V4.0 - Autonomous Security is running."

def run_web():
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")))

def keep_alive():
    Thread(target=run_web, daemon=True).start()

# ---------- DATABASE ----------
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("""
CREATE TABLE IF NOT EXISTS blacklist (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, user_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS lockdown_backup (
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    send_messages INTEGER,
    PRIMARY KEY (guild_id, channel_id)
)
""")
# Add the thread permission column when upgrading an older V2 database.
columns = {
    row[1] for row in db.execute("PRAGMA table_info(lockdown_backup)").fetchall()
}
if "send_messages_in_threads" not in columns:
    db.execute(
        "ALTER TABLE lockdown_backup ADD COLUMN send_messages_in_threads INTEGER"
    )
db.commit()

def add_blacklist(guild_id: int, user_id: int, reason: str):
    db.execute(
        "INSERT OR REPLACE INTO blacklist VALUES (?, ?, ?, ?)",
        (guild_id, user_id, reason, time.time())
    )
    db.commit()

def remove_blacklist(guild_id: int, user_id: int):
    db.execute(
        "DELETE FROM blacklist WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id)
    )
    db.commit()

def is_blacklisted(guild_id: int, user_id: int) -> bool:
    row = db.execute(
        "SELECT 1 FROM blacklist WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id)
    ).fetchone()
    return row is not None

def get_blacklist(guild_id: int):
    return db.execute(
        "SELECT user_id, reason, created_at FROM blacklist WHERE guild_id = ?",
        (guild_id,)
    ).fetchall()

# ---------- DISCORD BOT ----------
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
intents.moderation = True
intents.invites = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

# In-memory short-window trackers. Persistent punishments are in SQLite.
message_tracker = defaultdict(deque)
bot_message_tracker = defaultdict(deque)
join_tracker = defaultdict(deque)
action_locks = set()
defend_active = set()
raid_active = set()
slash_commands_synced = False

def calculate_similarity(a: str, b: str) -> float:
    from difflib import SequenceMatcher
    a, b = a.strip().lower(), b.strip().lower()
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()

def is_protected_identity(guild: discord.Guild, user_id: int) -> bool:
    # Discord does not allow a bot to ban the server owner.
    return user_id == guild.owner_id or user_id in GLOBAL_WHITELIST_IDS


def bot_has_assigned_role(member: discord.Member) -> bool:
    """Protect bot accounts with any role other than @everyone."""
    return member.bot and len(member.roles) > 1


async def is_protected_bot_target(guild: discord.Guild, user: discord.abc.User) -> bool:
    # Fail safe if a bot's roles cannot be verified.
    if not getattr(user, "bot", False):
        return False
    member = guild.get_member(user.id)
    if member is None:
        try:
            member = await guild.fetch_member(user.id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return True
    return bot_has_assigned_role(member)

def has_required_management_role(member: discord.Member, action: str) -> bool:
    """
    Check actual role permissions, not role names.
    Channel deletion requires Manage Channels.
    Role deletion requires Manage Roles.
    Administrator role also qualifies.
    """
    for role in member.roles:
        perms = role.permissions
        if perms.administrator:
            return True
        if action == "channel_delete" and perms.manage_channels:
            return True
        if action == "role_delete" and perms.manage_roles:
            return True
    return False

async def notify_owner(guild: discord.Guild, user: discord.abc.User, reason: str):
    try:
        owner = guild.owner or await bot.fetch_user(guild.owner_id)
        if owner:
            embed = discord.Embed(
                title="VETENT JR V4.0 | SECURITY BAN",
                description=(
                    f"**Đối tượng:** {user} (`{user.id}`)\n"
                    f"**Hình phạt:** BAN VĨNH VIỄN + BLACKLIST\n"
                    f"**Lý do:** {reason}\n"
                    f"**Server:** {guild.name}\n"
                    f"**Thời gian:** <t:{int(time.time())}:F>"
                ),
                color=discord.Color.red()
            )
            await owner.send(embed=embed)
    except Exception:
        log.exception("Could not notify server owner in guild %s", guild.id)

async def permanent_ban(
    guild: discord.Guild,
    user: discord.abc.User,
    reason: str,
    spam_content: str = None,
    spam_message_refs: list = None
):
    if user is None or bot.user is None:
        return
    if user.id == bot.user.id or is_protected_identity(guild, user.id):
        log.warning("Protected identity was not banned: %s (%s)", user, user.id)
        return

    if await is_protected_bot_target(guild, user):
        log.info("Protected bot (assigned role or unknown role status): %s (%s)", user, user.id)
        return

    lock_key = (guild.id, user.id)
    if lock_key in action_locks:
        return
    action_locks.add(lock_key)

    try:
        # Save first, so a restart or API failure does not erase the punishment.
        add_blacklist(guild.id, user.id, reason)

        try:
            await guild.ban(
                user,
                reason=f"[VETENT JR V4.0 - PERMANENT] {reason}",
                delete_message_seconds=0
            )
            log.warning(
                "[%s] PERMANENT BAN: %s (%s) | %s",
                guild.name, user, user.id, reason
            )
        except discord.NotFound:
            # The user may already have left; blacklist still prevents re-entry.
            log.info("User %s not found in guild %s; blacklist retained", user.id, guild.id)
        except discord.Forbidden:
            log.error(
                "Missing Ban Members permission or bot role is too low in %s",
                guild.name
            )
            return
        except discord.HTTPException:
            log.exception("Discord API ban failed in guild %s", guild.id)
            return

        if spam_message_refs:
            asyncio.create_task(purge_exact_messages(guild, spam_message_refs))
        if spam_content:
            # Also sweep recent history for the same offender's near-duplicate spam.
            asyncio.create_task(
                purge_matching_spam_messages(guild, user.id, spam_content)
            )
        await notify_owner(guild, user, reason)
    finally:
        action_locks.discard(lock_key)

async def purge_exact_messages(guild: discord.Guild, message_refs: list):
    """Delete only the exact messages recorded in the offender's spam burst."""
    deleted = 0
    failed = 0

    for channel_id, message_id in message_refs:
        channel = guild.get_channel(channel_id) or guild.get_thread(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                continue
        try:
            message = await channel.fetch_message(message_id)
            await message.delete()
            deleted += 1
        except discord.NotFound:
            continue
        except discord.Forbidden:
            failed += 1
            log.warning("Cannot delete spam message %s in channel %s", message_id, channel_id)
        except discord.HTTPException:
            failed += 1
            log.exception("Failed deleting spam message %s", message_id)

    log.info("Spam cleanup in %s: deleted=%d failed=%d", guild.name, deleted, failed)


async def purge_matching_spam_messages(
    guild: discord.Guild,
    offender_id: int,
    target_content: str
):
    """
    Delete recent messages authored ONLY by the identified offender whose
    normalized text similarity to the spam sample meets the configured threshold.
    Never delete another member's message just because it looks similar.
    """
    if not target_content or len(target_content.strip()) < 3:
        return

    channels = list(guild.text_channels)
    channels.extend(
        thread for thread in guild.threads
        if thread not in channels
    )

    deleted_total = 0
    failed_total = 0

    for channel in channels:
        try:
            def is_offender_spam(message: discord.Message):
                if message.author.id != offender_id:
                    return False
                candidate = message.content or ""
                if not candidate.strip():
                    return False
                return calculate_similarity(candidate, target_content) >= SPAM_SIMILARITY_THRESHOLD

            deleted = await channel.purge(
                limit=PURGE_LIMIT_PER_CHANNEL,
                check=is_offender_spam,
                bulk=True
            )
            deleted_total += len(deleted)
            await asyncio.sleep(0.25)
        except discord.Forbidden:
            failed_total += 1
            log.warning("Cannot purge messages in channel %s", channel.id)
        except discord.HTTPException:
            failed_total += 1
            log.exception("Similarity purge failed in channel %s", channel.id)

    log.warning(
        "V4 similarity cleanup guild=%s offender=%s threshold=%.0f%% deleted=%d failed_channels=%d",
        guild.id, offender_id, SPAM_SIMILARITY_THRESHOLD * 100,
        deleted_total, failed_total
    )

# ---------- SERVER DEFEND / LOCKDOWN ----------
async def activate_defend(guild: discord.Guild, reason: str = "Manual /deffend"):
    """
    Deny @everyone permission to send messages and post in threads.
    Existing per-channel values are backed up once and restored only by /undeffend.
    """
    changed = 0
    failed = 0
    defend_active.add(guild.id)

    # Include ordinary text, announcement, and forum channels.
    channels = []
    for channel in guild.channels:
        if isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
            channels.append(channel)

    for channel in channels:
        try:
            overwrite = channel.overwrites_for(guild.default_role)

            # Preserve the original values only on the first lockdown.
            existing = db.execute(
                "SELECT 1 FROM lockdown_backup WHERE guild_id = ? AND channel_id = ?",
                (guild.id, channel.id)
            ).fetchone()

            if existing is None:
                old_send = overwrite.send_messages
                old_threads = overwrite.send_messages_in_threads
                db.execute(
                    """INSERT INTO lockdown_backup
                       (guild_id, channel_id, send_messages, send_messages_in_threads)
                       VALUES (?, ?, ?, ?)""",
                    (
                        guild.id,
                        channel.id,
                        None if old_send is None else int(old_send),
                        None if old_threads is None else int(old_threads)
                    )
                )

            overwrite.send_messages = False
            overwrite.send_messages_in_threads = False

            await channel.set_permissions(
                guild.default_role,
                overwrite=overwrite,
                reason=f"VETENT JR DEFEND: {reason}"
            )
            changed += 1
        except discord.Forbidden:
            failed += 1
            log.warning("Missing permission to defend-lock channel %s", channel.id)
        except discord.HTTPException:
            failed += 1
            log.exception("Defend lockdown failed for channel %s", channel.id)

    db.commit()
    log.warning(
        "DEFEND LOCKDOWN in %s: %d locked, %d failed. Reason: %s",
        guild.name, changed, failed, reason
    )
    return changed, failed


# ---------- BLACKLIST ENFORCEMENT ----------
@bot.event
async def on_member_join(member: discord.Member):
    guild = member.guild

    # Bots with assigned roles are explicitly protected, even if previously blacklisted.
    if bot_has_assigned_role(member):
        log.info("Role-bearing bot joined; automatic ban skipped: %s", member.id)
        return

    # Re-enforce persistent blacklist for other accounts.
    if is_blacklisted(guild.id, member.id):
        try:
            await member.ban(
                reason="[VETENT JR V4.0] Blacklisted user attempted to rejoin",
                delete_message_seconds=0
            )
            log.warning("Re-banned blacklisted user %s in %s", member.id, guild.id)
        except discord.Forbidden:
            log.error("Cannot re-ban blacklisted user in guild %s", guild.id)
        except discord.HTTPException:
            log.exception("Re-ban failed")
        return

    # Detect a join burst. Detection never locks channels automatically.
    # Server-wide lockdown is exclusively controlled by /deffend.
    now = time.time()
    arrivals = join_tracker[guild.id]
    arrivals.append((now, member.id))
    while arrivals and now - arrivals[0][0] > RAID_TIME_WINDOW:
        arrivals.popleft()

    raid_triggered_now = (
        len(arrivals) >= RAID_JOIN_LIMIT and guild.id not in raid_active
    )

    if raid_triggered_now:
        raid_active.add(guild.id)
        raid_key = (guild.id, "raid_detection")
        if raid_key not in action_locks:
            action_locks.add(raid_key)
            try:
                # Ban only role-less bots in the detected join burst.
                for _, joined_user_id in list(arrivals):
                    joined_member = guild.get_member(joined_user_id)
                    if (
                        joined_member is not None
                        and joined_member.bot
                        and not bot_has_assigned_role(joined_member)
                    ):
                        await permanent_ban(
                            guild,
                            joined_member,
                            "ANTI-BOT-RAID: role-less bot joined during detected raid"
                        )

                try:
                    owner = guild.owner or await bot.fetch_user(guild.owner_id)
                    if owner:
                        await owner.send(
                            f"🛡️ **VETENT JR V4.0:** Phát hiện dấu hiệu RAID tại **{guild.name}**. "
                            "Bot không tự khóa kênh. Quản trị viên có thể dùng `/deffend` "
                            "nếu muốn khóa toàn bộ kênh chat. Người thật không bị ban/kick "
                            "chỉ vì tham gia trong raid; bot có role được bảo vệ."
                        )
                except discord.HTTPException:
                    log.exception("Could not notify owner about raid detection")
            finally:
                action_locks.discard(raid_key)

    # While raid detection is active, ban only newly joined bots with no assigned role.
    if (
        member.bot
        and guild.id in raid_active
        and not bot_has_assigned_role(member)
        and not is_blacklisted(guild.id, member.id)
    ):
        await permanent_ban(
            guild,
            member,
            "ANTI-BOT-RAID: role-less bot joined during active raid detection"
        )
        return

@bot.event
async def on_member_unban(guild: discord.Guild, user: discord.User):
    # If someone removes a ban, restore it unless the server owner explicitly
    # removes the ID from the bot's blacklist using !unblacklist.
    if not is_blacklisted(guild.id, user.id):
        return

    await asyncio.sleep(1.0)
    try:
        await guild.ban(
            user,
            reason="[VETENT JR V4.0] Automatic re-ban: persistent blacklist",
            delete_message_seconds=0
        )
        log.warning("Automatically re-banned %s in %s", user.id, guild.id)
    except discord.Forbidden:
        log.error("Cannot auto-reban %s in %s", user.id, guild.id)
    except discord.HTTPException:
        log.exception("Auto-reban failed")

# ---------- ANTI-NUKE: ONE UNAUTHORIZED DELETE = PERMANENT BAN ----------
async def get_matching_audit_actor(
    guild: discord.Guild,
    action: discord.AuditLogAction,
    target_id: int
):
    for attempt in range(AUDIT_RETRIES):
        try:
            async for entry in guild.audit_logs(limit=8, action=action):
                target = entry.target
                actor = entry.user
                if (
                    target is not None
                    and actor is not None
                    and getattr(target, "id", None) == target_id
                    and (discord.utils.utcnow() - entry.created_at).total_seconds() < 20
                ):
                    return actor
        except discord.Forbidden:
            log.error("Missing View Audit Log permission in %s", guild.name)
            return None
        except discord.HTTPException:
            log.exception("Audit log query failed")
        await asyncio.sleep(AUDIT_RETRY_DELAY)
    return None

async def inspect_destructive_action(
    guild: discord.Guild,
    action: discord.AuditLogAction,
    target_id: int,
    action_name: str,
    permission_key: str
):
    actor = await get_matching_audit_actor(guild, action, target_id)
    if actor is None:
        log.error(
            "Could not identify actor for %s in %s; no automatic ban issued",
            action_name, guild.name
        )
        return

    if actor.id == bot.user.id or is_protected_identity(guild, actor.id):
        return

    try:
        member = guild.get_member(actor.id) or await guild.fetch_member(actor.id)
    except discord.NotFound:
        # Actor left before inspection. Ban by User object and persist blacklist.
        await permanent_ban(
            guild, actor,
            f"Phá hoại trái phép: {action_name} (người thực hiện đã rời server)"
        )
        return
    except discord.HTTPException:
        log.exception("Could not fetch audit actor %s", actor.id)
        return

    if not has_required_management_role(member, permission_key):
        await permanent_ban(
            guild,
            actor,
            f"ANTI-NUKE V3: {action_name} trái phép (chỉ 1 lần)"
        )
    else:
        log.info(
            "Authorized management action: %s by %s in %s",
            action_name, actor, guild.name
        )

@bot.event
async def on_guild_channel_delete(channel: discord.abc.GuildChannel):
    await inspect_destructive_action(
        channel.guild,
        discord.AuditLogAction.channel_delete,
        channel.id,
        "XÓA KÊNH",
        "channel_delete"
    )

@bot.event
async def on_guild_role_delete(role: discord.Role):
    await inspect_destructive_action(
        role.guild,
        discord.AuditLogAction.role_delete,
        role.id,
        "XÓA ROLE",
        "role_delete"
    )

# ---------- V4 AUTONOMOUS ANTI-SPAM / ANTI-BOT-SPAM ----------
@bot.event
async def on_message(message: discord.Message):
    if message.guild is None or message.author.id == getattr(bot.user, "id", None):
        return

    guild = message.guild
    author = message.author
    content = (message.content or "").strip()

    # Do not moderate the server owner or explicitly trusted bot maintainers.
    if is_protected_identity(guild, author.id):
        if not author.bot:
            await bot.process_commands(message)
        return

    # Do not treat ordinary Discord invite links as spam.
    # Mass mentions are removed, but do not trigger a ban.
    is_mass_mention = message.mention_everyone or len(message.mentions) >= 5
    if is_mass_mention:
        try:
            await message.delete()
        except discord.Forbidden:
            log.warning("Cannot delete mass-mention message %s", message.id)
        except discord.HTTPException:
            log.exception("Could not delete mass-mention message %s", message.id)
        return

    # Dangerous payloads: remove the message and ban the sender, including bot accounts.
    is_lag_text = bool(re.search(r"╳⃟{3,}", content)) or len(content) > 1200
    if is_lag_text:
        try:
            await message.delete()
        except (discord.Forbidden, discord.HTTPException):
            pass
        await permanent_ban(
            guild, author,
            "Gửi ký tự gây lag / tin nhắn quá dài",
            spam_content=content
        )
        return

    # Separate human and bot counters. Bots are no longer ignored:
    # a bot that floods messages is banned and its similar spam is purged.
    tracker = bot_message_tracker if author.bot else message_tracker
    key = (guild.id, author.id)
    history = tracker[key]
    now = time.time()

    history.append((now, content, message.id, message.channel.id))
    while history and now - history[0][0] > max(SPAM_TIME_WINDOW, SIMILAR_SPAM_WINDOW):
        history.popleft()

    recent = [
        item for item in history
        if now - item[0] <= SIMILAR_SPAM_WINDOW and item[1]
    ]

    # Similarity is measured against each recent message from this same account.
    # Three similar messages are required even at the 50% sensitivity setting.
    similar_refs = []
    similar_samples = []
    for item in recent:
        if any(
            calculate_similarity(item[1], sample) >= SPAM_SIMILARITY_THRESHOLD
            for sample in similar_samples
        ):
            similar_refs.append((item[3], item[2]))
        else:
            similar_samples.append(item[1])

    # Count messages that match at least one representative sample.
    if similar_samples:
        largest_cluster = []
        for sample in similar_samples:
            cluster = [
                item for item in recent
                if calculate_similarity(item[1], sample) >= SPAM_SIMILARITY_THRESHOLD
            ]
            if len(cluster) > len(largest_cluster):
                largest_cluster = cluster
    else:
        largest_cluster = []

    rapid = [
        item for item in history
        if now - item[0] <= SPAM_TIME_WINDOW
    ]

    similarity_trigger = len(largest_cluster) >= SIMILAR_SPAM_COUNT
    flood_trigger = len(rapid) >= SPAM_MSG_LIMIT

    if similarity_trigger or flood_trigger:
        refs = list(dict.fromkeys(
            (item[3], item[2]) for item in (
                largest_cluster if similarity_trigger else rapid
            )
        ))
        sample = max(
            (item[1] for item in (largest_cluster if similarity_trigger else rapid)),
            key=len,
            default=content
        )
        history.clear()

        reason = (
            f"ANTI-BOT-SPAM: {len(largest_cluster)} tin nhắn tương tự "
            f"(ngưỡng {SPAM_SIMILARITY_THRESHOLD:.0%})"
            if author.bot and similarity_trigger else
            f"ANTI-SPAM: {len(largest_cluster)} tin nhắn tương tự "
            f"(ngưỡng {SPAM_SIMILARITY_THRESHOLD:.0%})"
            if similarity_trigger else
            f"FLOOD: {len(rapid)} tin nhắn trong {SPAM_TIME_WINDOW:g} giây"
        )

        await permanent_ban(
            guild,
            author,
            reason,
            spam_content=sample,
            spam_message_refs=refs
        )
        return

    # Only human users can invoke prefix commands.
    if not author.bot:
        await bot.process_commands(message)

# ---------- ANTI-INVITE FLOOD (PRESERVED FROM V1) ----------
invite_tracker = defaultdict(deque)

@bot.event
async def on_invite_create(invite: discord.Invite):
    guild = invite.guild
    if guild is None or invite.inviter is None:
        return
    actor = invite.inviter
    if is_protected_identity(guild, actor.id):
        return

    now = time.time()
    key = (guild.id, actor.id)
    history = invite_tracker[key]
    history.append(now)
    while history and now - history[0] > 10.0:
        history.popleft()

    if len(history) >= 3:
        history.clear()
        log.warning(
            "Invite creation burst observed (no ban): guild=%s actor=%s",
            guild.id, actor.id
        )

# ---------- MANUAL LOCKDOWN: SLASH COMMANDS ONLY ----------
# ---------- SLASH COMMAND: /deffend ----------
@bot.tree.command(
    name="deffend",
    description="Khóa các phòng chat để bảo vệ server khi bị RAID."
)
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(administrator=True)
async def deffend(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message(
            "Lệnh này chỉ dùng được trong server.",
            ephemeral=True
        )
        return

    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "Bạn cần quyền Administrator để dùng lệnh này.",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    changed, failed = await activate_defend(
        interaction.guild,
        reason=f"/deffend by {interaction.user}"
    )
    await interaction.followup.send(
        f"🛡️ **DEFEND đã kích hoạt.** Đã khóa {changed} phòng chat; "
        f"{failed} phòng gặp lỗi quyền. Người dùng thường không thể gửi tin "
        "hoặc tạo bài trong thread. Dùng `/undeffend` để khôi phục quyền cũ.",
        ephemeral=True
    )


# ---------- RESTORE FUNCTION FOR /undeffend ----------
async def restore_defend(guild: discord.Guild, reason: str = "Manual /undeffend"):
    """Restore only the @everyone message permissions changed by VETENT JR."""
    rows = db.execute(
        """SELECT channel_id, send_messages, send_messages_in_threads
           FROM lockdown_backup WHERE guild_id = ?""",
        (guild.id,)
    ).fetchall()

    restored = 0
    failed = 0
    restored_channel_ids = []

    for channel_id, old_send, old_threads in rows:
        channel = guild.get_channel(channel_id)
        if channel is None:
            # Keep a backup for channels that may temporarily be unavailable.
            continue

        try:
            overwrite = channel.overwrites_for(guild.default_role)
            overwrite.send_messages = None if old_send is None else bool(old_send)
            overwrite.send_messages_in_threads = (
                None if old_threads is None else bool(old_threads)
            )
            await channel.set_permissions(
                guild.default_role,
                overwrite=overwrite,
                reason=f"VETENT JR UNDEFEND: {reason}"
            )
            restored += 1
            restored_channel_ids.append(channel_id)
        except discord.Forbidden:
            failed += 1
            log.warning("Missing permission to restore channel %s", channel_id)
        except discord.HTTPException:
            failed += 1
            log.exception("Undeffend restore failed for channel %s", channel_id)

    for channel_id in restored_channel_ids:
        db.execute(
            "DELETE FROM lockdown_backup WHERE guild_id = ? AND channel_id = ?",
            (guild.id, channel_id)
        )
    db.commit()

    remaining = db.execute(
        "SELECT 1 FROM lockdown_backup WHERE guild_id = ? LIMIT 1",
        (guild.id,)
    ).fetchone()

    if remaining is None:
        defend_active.discard(guild.id)
        raid_active.discard(guild.id)

    return restored, failed


@bot.tree.command(
    name="undeffend",
    description="Khôi phục quyền chat đã lưu trước khi dùng /deffend."
)
@discord.app_commands.guild_only()
@discord.app_commands.default_permissions(administrator=True)
async def undeffend(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message(
            "Lệnh này chỉ dùng được trong server.",
            ephemeral=True
        )
        return

    if (
        not isinstance(interaction.user, discord.Member)
        or not interaction.user.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "Bạn cần quyền Administrator để dùng lệnh này.",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    restored, failed = await restore_defend(
        interaction.guild,
        reason=f"/undeffend by {interaction.user}"
    )
    await interaction.followup.send(
        f"🔓 **UNDEFEND đã thực hiện.** Đã khôi phục {restored} phòng; "
        f"{failed} phòng chưa khôi phục được. "
        "Các quyền trước khi /deffend được phục hồi từ bản sao lưu.",
        ephemeral=True
    )


# ---------- ADMIN COMMANDS ----------
@bot.command()
@commands.guild_only()
async def help(ctx: commands.Context):
    embed = discord.Embed(
        title="🛡️ VETENT JR V4.0 - AUTONOMOUS SECURITY",
        description="Autonomous Anti-Nuke | Similarity Anti-Spam 50%-100% | Anti-Bot Spam/Raid | Persistent Blacklist",
        color=discord.Color.blue()
    )
    embed.add_field(name="/deffend", value="Khóa phòng chat để phòng chống RAID (Admin)", inline=False)
    embed.add_field(name="/undeffend", value="Khôi phục quyền chat đã lưu trước /deffend (Admin)", inline=False)
    embed.add_field(name="!unblacklist <ID>", value="Gỡ blacklist và ban (Chủ server)", inline=False)
    embed.add_field(name="!blacklist", value="Xem số ID đang bị blacklist", inline=False)
    await ctx.send(embed=embed)

@bot.command()
@commands.guild_only()
async def blacklist(ctx: commands.Context):
    if ctx.author.id != ctx.guild.owner_id:
        return
    rows = get_blacklist(ctx.guild.id)
    await ctx.send(f"📛 Server đang có **{len(rows)}** ID trong blacklist.")

@bot.command()
@commands.guild_only()
async def unblacklist(ctx: commands.Context, user_id: int):
    if ctx.author.id != ctx.guild.owner_id:
        await ctx.reply("Chỉ chủ server mới được gỡ blacklist.")
        return

    remove_blacklist(ctx.guild.id, user_id)
    try:
        user = await bot.fetch_user(user_id)
        await ctx.guild.unban(user, reason="Server owner removed persistent blacklist")
        await ctx.send(f"✅ Đã gỡ ban và xóa `{user_id}` khỏi blacklist.")
    except discord.NotFound:
        await ctx.send(f"✅ Đã xóa `{user_id}` khỏi blacklist (không có ban hiện tại).")
    except discord.Forbidden:
        await ctx.send("❌ Bot không có quyền gỡ ban.")
    except discord.HTTPException:
        log.exception("Unblacklist command failed")
        await ctx.send("❌ Discord API gặp lỗi khi gỡ ban.")

@bot.event
async def on_command_error(ctx: commands.Context, error: Exception):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("❌ Bạn không có quyền sử dụng lệnh này.")
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("❌ Thiếu tham số. Kiểm tra `!help`.")
    elif isinstance(error, commands.CommandNotFound):
        return
    else:
        log.exception("Command error", exc_info=error)
        await ctx.send("❌ Đã xảy ra lỗi khi thực hiện lệnh.")

# ---------- STARTUP ----------
@bot.event
async def on_ready():
    global slash_commands_synced
    if not slash_commands_synced:
        try:
            synced = await bot.tree.sync()
            slash_commands_synced = True
            log.info("Synced %d slash commands", len(synced))
        except discord.HTTPException:
            log.exception("Slash command sync failed")

    log.info("VETENT JR V4.0 online as %s (%s)", bot.user, bot.user.id)
    log.info("Connected to %d servers", len(bot.guilds))
    await bot.change_presence(
        activity=discord.Game(name="VETENT JR V4.0 | Autonomous Security")
    )

    # Restore Discord's current ban list into SQLite so existing bans persist.
    for guild in bot.guilds:
        try:
            async for entry in guild.bans(limit=None):
                # Do not overwrite a known reason; add a baseline reason otherwise.
                if not is_blacklisted(guild.id, entry.user.id):
                    add_blacklist(
                        guild.id,
                        entry.user.id,
                        "Existing server ban imported at startup"
                    )
        except discord.Forbidden:
            log.error("Missing Ban Members permission in %s", guild.name)
        except discord.HTTPException:
            log.exception("Could not import bans for %s", guild.name)

    log.info("Startup security sync complete.")

if __name__ == "__main__":
    if not TOKEN or not TOKEN.strip():
        raise RuntimeError("Thiếu biến môi trường DISCORD_TOKEN. Hãy thêm DISCORD_TOKEN vào Render Environment Variables.")
    keep_alive()
    bot.run(TOKEN)
