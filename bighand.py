import truststore

truststore.inject_into_ssl()

import asyncio
import mimetypes
import re
import uuid

import aiohttp
import fluxer
import os

import json
import sqlite3
import time
import random
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR))).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)

TOKEN = os.environ["FLUXER_BOT_TOKEN"].strip()
GUILD_ID = os.environ["GUILD_ID"].strip()
OWNER_ID = os.environ["OWNER_ID"].strip()
RESULTS_CHANNEL_ID = os.environ["RESULTS_CHANNEL_ID"].strip()
_missing = [
    name for name, value in (
        ("FLUXER_BOT_TOKEN", TOKEN),
        ("GUILD_ID", GUILD_ID),
        ("OWNER_ID", OWNER_ID),
        ("RESULTS_CHANNEL_ID", RESULTS_CHANNEL_ID),
    )
    if not value
]
if _missing:
    raise SystemExit("Missing required environment variable(s): " + ", ".join(_missing))
# Shared public testing channel; optional until created/configured.
TAKE_TEST_CHANNEL_ID = os.getenv("TAKE_TEST_CHANNEL_ID", "").strip()
if TAKE_TEST_CHANNEL_ID and not TAKE_TEST_CHANNEL_ID.isdigit():
    raise ValueError("TAKE_TEST_CHANNEL_ID must be a numeric channel ID")
if TAKE_TEST_CHANNEL_ID and TAKE_TEST_CHANNEL_ID == RESULTS_CHANNEL_ID:
    raise ValueError("The shared test channel must differ from the private results channel")
GAME_CHANNEL_ID = os.getenv("GAME_CHANNEL_ID", "").strip()
if GAME_CHANNEL_ID and not GAME_CHANNEL_ID.isdigit():
    raise ValueError("GAME_CHANNEL_ID must be a numeric channel ID")
if GAME_CHANNEL_ID and GAME_CHANNEL_ID in (RESULTS_CHANNEL_ID, TAKE_TEST_CHANNEL_ID):
    raise ValueError("The game channel must differ from the results and test channels")
# Optional mirror of results into another community the bot is invited to.
CROSSPOST_RESULTS_CHANNEL_ID = os.getenv("CROSSPOST_RESULTS_CHANNEL_ID", "").strip()
if CROSSPOST_RESULTS_CHANNEL_ID and not CROSSPOST_RESULTS_CHANNEL_ID.isdigit():
    raise ValueError("CROSSPOST_RESULTS_CHANNEL_ID must be a numeric channel ID")
if CROSSPOST_RESULTS_CHANNEL_ID and CROSSPOST_RESULTS_CHANNEL_ID in (
    RESULTS_CHANNEL_ID, TAKE_TEST_CHANNEL_ID, GAME_CHANNEL_ID,
):
    raise ValueError(
        "CROSSPOST_RESULTS_CHANNEL_ID must differ from the primary results, "
        "shared test, and game channels"
    )
CROSSPOST_MODERATOR_ROLE_IDS = {
    role.strip() for role in os.getenv("CROSSPOST_MODERATOR_ROLE_IDS", "").split(",")
    if role.strip()
}
if any(not role.isdigit() for role in CROSSPOST_MODERATOR_ROLE_IDS):
    raise ValueError(
        "CROSSPOST_MODERATOR_ROLE_IDS must contain comma-separated numeric role IDs"
    )
WORD_FILE = BASE_DIR / "csw24.txt"
# Optional: create Pending in Fluxer and add its ID to the service environment.
PENDING_ROLE_ID = os.getenv("PENDING_ROLE_ID", "").strip()
VERIFIED_ROLE_ID = os.getenv("VERIFIED_ROLE_ID", "").strip()
MODERATOR_ROLE_IDS = {
    role.strip() for role in os.getenv("MODERATOR_ROLE_IDS", "").split(",")
    if role.strip()
}

if any(not role.isdigit() for role in MODERATOR_ROLE_IDS):
    raise ValueError("MODERATOR_ROLE_IDS must contain comma-separated numeric role IDs")
if PENDING_ROLE_ID:
    if not PENDING_ROLE_ID.isdigit() or not VERIFIED_ROLE_ID.isdigit():
        raise ValueError("PENDING_ROLE_ID and VERIFIED_ROLE_ID must be numeric role IDs")
    if PENDING_ROLE_ID == VERIFIED_ROLE_ID or PENDING_ROLE_ID == GUILD_ID:
        raise ValueError("Pending must be a separate role, not Verified or @everyone")

RESULTS_CHANNEL_IDS = {RESULTS_CHANNEL_ID}
if CROSSPOST_RESULTS_CHANNEL_ID:
    RESULTS_CHANNEL_IDS.add(CROSSPOST_RESULTS_CHANNEL_ID)

API_URL = os.getenv("FLUXER_API_URL", 'https://ratdrome.com/api/v1').rstrip("/")


bot = fluxer.Bot(
    command_prefix="!",
    intents=fluxer.Intents.all(),
    api_url=API_URL,
)

creation_lock = asyncio.Lock()
purge_pending = {}

# Permission bits: view channel, send messages, read history.
VIEW = 1 << 10
SEND = 1 << 11
HISTORY = 1 << 16
TEST_ACCESS = VIEW | SEND | HISTORY


def normalize_image_ref(ref):
    """Return (relative_path, upload_filename) for an image path or (path, name) pair."""
    if isinstance(ref, (tuple, list)) and len(ref) == 2:
        path, filename = ref
        return str(path), str(filename)
    path = str(ref)
    return path, Path(path).name


async def api(method, path, payload=None, image=None, images=None,
              attachments_in_message=False):
    headers = {"Authorization": f"Bot {TOKEN}"}
    # Each entry is (disk path under BASE_DIR, multipart upload filename).
    image_files = []
    seen_paths = set()
    refs = []
    if image:
        refs.append(image)
    refs.extend(images or ())
    for ref in refs:
        rel_path, upload_name = normalize_image_ref(ref)
        if rel_path in seen_paths:
            continue
        seen_paths.add(rel_path)
        image_files.append((BASE_DIR / rel_path, upload_name))
    image_bytes = [image_path.read_bytes() for image_path, _ in image_files]

    async with aiohttp.ClientSession(headers=headers) as session:
        for _ in range(5):
            # Rebuild multipart data on every retry; consumed forms cannot be reused.
            if image_files:
                body = dict(payload or {})
                attachments = [
                    {"id": index, "filename": upload_name}
                    for index, (_, upload_name) in enumerate(image_files)
                ]
                # Forum/media thread creation nests attachments under message.
                if attachments_in_message:
                    message = dict(body.get("message") or {})
                    message["attachments"] = attachments
                    body["message"] = message
                else:
                    body["attachments"] = attachments
                form = aiohttp.FormData()
                form.add_field("payload_json", json.dumps(body))
                for index, ((image_path, upload_name), content) in enumerate(
                    zip(image_files, image_bytes)
                ):
                    form.add_field(
                        f"files[{index}]", content, filename=upload_name,
                        content_type=mimetypes.guess_type(upload_name)[0]
                        or "application/octet-stream",
                    )
                request_body = {"data": form}
            else:
                request_body = {"json": payload}
            async with session.request(
                method, API_URL + path, **request_body,
            ) as response:
                if response.status == 429:
                    data = await response.json()
                    await asyncio.sleep(float(data.get("retry_after", 2)))
                    continue

                if response.status >= 400:
                    # Do not print request headers or the bot token.
                    raise RuntimeError(
                        f"Fluxer API returned HTTP {response.status} "
                        f"for {method} {path}"
                    )

                if response.status == 204:
                    return None

                return await response.json()

    raise RuntimeError("Rate limit persisted; try again shortly.")

EMBED_COLOR = 0x9a602d

PROFILE_BIO = "Private entry exams and The Game. Try `!formhelp`"

HELP = """**Fluxer Form Bot**
Private entry forms/exams, moderator review, and optional The Game word channel.

**Candidates** (your private `test-USER_ID` channel, or the shared take-test channel if configured)
• `!start` / `!retake` — begin (`questions.json` / `config.json` reload each start; timer only if configured)
• `!question` — show the current question again
• Multiple choice: reply with one letter (A, B, …). Choices without a set answer go to moderator review.
• Open-ended: one plain-text reply (not starting with `!`).
• Finishing does **not** auto-grant Verified; a moderator approves you separately.

**Operators**
• `!formhelp` — this list
• `!ping` — health check (results channel)
• `!setup_test` — owner-only: create your private test channel (from the primary results channel or a thread under a results forum)
• `!approve USER_ID` — grant Verified in the exam community, delete the private test channel, and post the approval in the attempt's result thread (from the primary or crosspost results channel, or a result thread under a results forum; owner or that destination's moderator roles)
• `!purge` then reply `y` — wipe messages in the current test/retake channel (owner; not results)
• Timer: set `test_duration_minutes` in `config.json` to a positive integer, or `null` for no deadline
• Results destination may be a text channel or a forum/media channel (one new post per attempt)
• Crosspost: set `CROSSPOST_RESULTS_CHANNEL_ID` to mirror results into another community; `CROSSPOST_MODERATOR_ROLE_IDS` for mods there

**The Game** (when `GAME_CHANNEL_ID` is set)
Post one lowercase dictionary word per message. Rules: alternate players, chain the last letter, no repeats. Prefix commands like `!formhelp` are ignored here."""


def make_embed(description, title=None, image=None, attachment_name=None):
    embed = {"description": description, "color": EMBED_COLOR}
    if title:
        embed["title"] = title
    if image:
        filename = attachment_name or Path(image).name
        embed["image"] = {"url": "attachment://" + filename}
    return embed


async def send(channel_id, text, image=None, images=None, mention_user=None,
               embed=None, embeds=None):
    payload = {
        "content": text,
        "allowed_mentions": {"parse": [], "users": [str(mention_user)] if mention_user else []},
        "nonce": uuid.uuid4().hex,
    }
    all_embeds = []
    if embed:
        all_embeds.append(embed)
    if embeds:
        all_embeds.extend(embeds)
    if all_embeds:
        payload["embeds"] = all_embeds
    return await api(
        "POST", f"/channels/{channel_id}/messages", payload,
        image=image, images=images,
    )


def current_duration_text():
    try:
        minutes = load_config()["test_duration_minutes"]
    except (OSError, ValueError):
        return "timed"
    if minutes is None:
        return "untimed"
    return f"{minutes}-minute"


def welcome_intro_text():
    try:
        minutes = load_config()["test_duration_minutes"]
    except (OSError, ValueError):
        return (
            "Welcome! This is an isolated test chamber.\n"
            "Ask a moderator if the form timing looks wrong.\n\n"
            "**Type !start when ready.**"
        )
    if minutes is None:
        return (
            "Welcome! This is an isolated test chamber.\n"
            "This form has no time limit.\n\n"
            "**Type !start when ready.**"
        )
    return (
        "Welcome! This is an isolated test chamber.\n"
        f"You must suffer a {minutes}-minute test to enter the laboratory.\n\n"
        "**Type !start when ready.**"
    )


async def create_test_channel(user_id):
    user_id = str(user_id)
    name = f"test-{user_id}"

    async with creation_lock:
        # Reuse an existing channel, including after a bot restart.
        channels = await api("GET", f"/guilds/{GUILD_ID}/channels")
        existing = next(
            (channel for channel in channels if channel["name"] == name),
            None,
        )

        if existing:
            return existing["id"]

        # The guild ID is also the @everyone role ID.
        overwrites = [
            {
                "id": GUILD_ID,
                "type": 0,
                "allow": "0",
                "deny": str(VIEW),
            }
        ]

        # Member-specific access for the candidate, owner, and bot.
        member_ids = {user_id, OWNER_ID, str(bot.user.id)}

        for member_id in member_ids:
            overwrites.append(
                {
                    "id": member_id,
                    "type": 1,
                    "allow": str(TEST_ACCESS),
                    "deny": "0",
                }
            )

        channel = await api(
            "POST",
            f"/guilds/{GUILD_ID}/channels",
            {
                "name": name,
                "type": 0,
                "permission_overwrites": overwrites,
            },
        )

        await send(channel["id"], welcome_intro_text())

        return channel["id"]


async def member_display_name(user_id):
    """Return the member's display name, falling back to their user ID."""
    try:
        member = await api("GET", f"/guilds/{GUILD_ID}/members/{user_id}")
    except Exception as error:
        print(f"Could not fetch display name for member {user_id}: {error}")
        return str(user_id)
    user = member.get("user") or {}
    name = member.get("nick") or user.get("global_name") or user.get("username")
    return str(name).strip() if name else str(user_id)


async def delete_test_channel(user_id):
    """Delete the candidate's private test-USER_ID channel, if it exists."""
    channel_name = f"test-{user_id}"
    try:
        channels = await api("GET", f"/guilds/{GUILD_ID}/channels")
    except Exception as error:
        print(f"Could not list channels to delete {channel_name}: {error}")
        return False

    deleted = True
    for channel in channels:
        if channel.get("name") != channel_name:
            continue
        channel_id = str(channel.get("id"))
        if channel_id == TAKE_TEST_CHANNEL_ID:
            continue
        try:
            await api("DELETE", f"/channels/{channel_id}")
            print(f"Deleted test channel {channel_name} ({channel_id})")
        except Exception as error:
            deleted = False
            print(f"Could not delete test channel {channel_name}: {error}")
    return deleted


async def publish_profile_bio():
    bio = PROFILE_BIO
    bot_id = str(bot.user.id)
    try:
        member = await api("GET", f"/guilds/{GUILD_ID}/members/{bot_id}")
        if member.get("bio") == bio:
            return
        await api("PATCH", f"/guilds/{GUILD_ID}/members/{bot_id}", {"bio": bio})
        print(f"Set member bio in guild {GUILD_ID}")
    except Exception as error:
        print(f"Member bio failed for guild {GUILD_ID}: {error}")


@bot.event
async def on_ready():
    global timer_task

    print(f"Connected as {bot.user.username}")
    print("Pending auto-role: enabled" if PENDING_ROLE_ID else
          "Pending auto-role: disabled (set PENDING_ROLE_ID in .env to enable)")

    if bot._gateway:
        try:
            await bot._gateway.update_presence(
                status="online", activity_name="!formhelp", activity_type=0,
            )
        except Exception as error:
            print(f"Presence update failed: {error}")

    asyncio.create_task(publish_profile_bio())

    if timer_task is None or timer_task.done():
        timer_task = asyncio.create_task(watch_deadlines())


@bot.command()
async def formhelp(ctx):
    await ctx.reply(HELP)


@bot.command()
async def ping(ctx):
    await ctx.reply("Pong! What.")


@bot.command()
async def setup_test(ctx):
    # Only you can run this setup command, from the primary results channel
    # (or a thread under a primary results forum).
    if str(ctx.author.id) != OWNER_ID:
        return

    if await results_root_for_channel(ctx.channel) != RESULTS_CHANNEL_ID:
        return

    try:
        channel_id = await create_test_channel(OWNER_ID)
        await ctx.reply(f"Test channel ready: <#{channel_id}>")
    except Exception as error:
        print(f"Channel setup failed: {error}")
        await ctx.reply(
            "Channel creation failed. Check the VS Code terminal."
        )

async def run_purge(channel_id):
    deleted = 0
    try:
        while True:
            batch = await api("GET", f"/channels/{channel_id}/messages?limit=100")
            if not batch:
                break
            ids = [message["id"] for message in batch]
            try:
                await api("POST", f"/channels/{channel_id}/messages/bulk-delete",
                          {"message_ids": ids})
            except Exception as error:
                print(f"Bulk delete failed, using single deletes: {error}")
                for message_id in ids:
                    await api("DELETE", f"/channels/{channel_id}/messages/{message_id}")
            deleted += len(ids)

    except Exception as error:
        print(f"Purge failed after {deleted} messages: {error}")
        await send(channel_id, f"Purge stopped after {deleted} messages. Check the log.")
        return
    print(f"Purged {deleted} messages from channel {channel_id}")


@bot.command()
async def purge(ctx, *, argument: str = ""):
    # Owner only, in the guild, never in the results channel.
    if str(ctx.author.id) != OWNER_ID or not ctx.channel:
        return
    if str(ctx.channel.guild_id) != GUILD_ID:
        return
    channel_id = str(ctx.channel_id)
    allowed = {RESULTS_CHANNEL_ID}
    if TAKE_TEST_CHANNEL_ID:
        allowed.add(TAKE_TEST_CHANNEL_ID)
    if channel_id not in allowed:
        return
    purge_pending[channel_id] = time.time() + 30
    await send(channel_id, "This deletes every message in this channel. Reply y or n within 30 seconds.")
    return


async def send_to_thread(thread_id, text):
    """Send to a result thread, reopening it first if it was archived."""
    try:
        await send(thread_id, text)
        return
    except Exception as error:
        print(f"Send to result thread {thread_id} failed: {error}")
    await api("PATCH", f"/channels/{thread_id}", {"archived": False})
    await send(thread_id, text)


async def find_result_thread(dest, attempt_id, display_name, user_id=None):
    """Find an existing result thread by its title, including archived posts."""
    titles = []
    for name in (display_name, user_id):
        if not name:
            continue
        titles.append(
            str(f"Attempt #{attempt_id} — {name}")
            .replace("\n", " ").strip()[:100]
        )
    titles = list(dict.fromkeys(titles))
    try:
        channel = await api("GET", f"/channels/{dest}")
        guild_id = str(channel.get("guild_id") or "")
        if guild_id:
            try:
                active = await api("GET", f"/guilds/{guild_id}/threads/active")
                for thread in active.get("threads", []):
                    if (
                        str(thread.get("parent_id") or "") == str(dest)
                        and thread.get("name") in titles
                    ):
                        return str(thread.get("id"))
            except Exception as error:
                print(f"Could not search active result threads in {dest}: {error}")
        try:
            archived = await api(
                "GET", f"/channels/{dest}/threads/archived/public?limit=100",
            )
            for thread in archived.get("threads", []):
                if thread.get("name") in titles:
                    return str(thread.get("id"))
        except Exception as error:
            print(f"Could not search archived result threads in {dest}: {error}")
    except Exception as error:
        print(f"Could not locate result thread in {dest}: {error}")
    return None


async def announce_approval(text, *, origin_channel_id=None, member_name=None,
                            attempt_id=None, user_id=None):
    """Post an approval outcome to every configured results destination.

    Text channels always get a normal message in the channel itself. Forum/media
    channels post into the attempt's existing result thread when known; otherwise
    they reuse an origin thread under that forum or open a new post.
    """
    for dest in (RESULTS_CHANNEL_ID, CROSSPOST_RESULTS_CHANNEL_ID):
        if not dest:
            continue
        try:
            channel = await api("GET", f"/channels/{dest}")
            if is_forum_channel_type(channel.get("type")):
                thread_id = result_thread_for(attempt_id, dest)
                if not thread_id and attempt_id is not None:
                    thread_id = await find_result_thread(
                        dest, attempt_id, member_name, user_id,
                    )
                    if thread_id:
                        remember_result_thread(attempt_id, dest, thread_id)
                if thread_id:
                    try:
                        await send_to_thread(thread_id, text)
                        continue
                    except Exception as error:
                        print(
                            f"Approval post in result thread {thread_id} failed: {error}"
                        )
                if origin_channel_id:
                    try:
                        origin = await api("GET", f"/channels/{origin_channel_id}")
                    except Exception:
                        origin = None
                    if (
                        origin
                        and is_thread_channel_type(origin.get("type"))
                        and str(origin.get("parent_id") or "") == dest
                    ):
                        await send(origin_channel_id, text)
                        continue
                name = f"Approved — {member_name}" if member_name else "Approved"
                await create_forum_post(dest, name, text, channel=channel)
            else:
                await send(dest, text)
        except Exception as error:
            print(f"Approval announce failed for channel {dest}: {error}")


@bot.command()
async def approve(ctx, *, target: str = ""):
    # Primary/crosspost results channel, or a thread under a results forum.
    if not ctx.channel or ctx.author.bot:
        return
    reply_channel = str(ctx.channel_id)
    results_root = await results_root_for_channel(ctx.channel)
    if not results_root:
        return
    approve_guild_id = str(ctx.channel.guild_id)
    try:
        authorized = str(ctx.author.id) == OWNER_ID
        if not authorized:
            if results_root == RESULTS_CHANNEL_ID and MODERATOR_ROLE_IDS:
                moderator = await api(
                    "GET", f"/guilds/{GUILD_ID}/members/{ctx.author.id}",
                )
                authorized = bool(
                    MODERATOR_ROLE_IDS.intersection(
                        str(role) for role in moderator.get("roles", [])
                    )
                )
            elif (
                results_root == CROSSPOST_RESULTS_CHANNEL_ID
                and CROSSPOST_MODERATOR_ROLE_IDS
            ):
                moderator = await api(
                    "GET", f"/guilds/{approve_guild_id}/members/{ctx.author.id}",
                )
                authorized = bool(
                    CROSSPOST_MODERATOR_ROLE_IDS.intersection(
                        str(role) for role in moderator.get("roles", [])
                    )
                )
        if not authorized:
            await send(reply_channel, "You are not authorized to approve candidates.")
            return
        match = re.fullmatch(r"(?:<@!?)?([0-9]+)>?", target.strip())
        if not match:
            await send(reply_channel, "Usage: !approve USER_ID (or !approve @member)")
            return
        user_id = match.group(1)
        if not VERIFIED_ROLE_ID.isdigit():
            await send(reply_channel, "Set VERIFIED_ROLE_ID in .env before approving.")
            return
        # Require a submitted/expired test before allowing an approval command.
        attempt = db.execute(
            "SELECT attempt_id, status FROM exam_attempts "
            "WHERE user_id = ? ORDER BY attempt_id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        if not attempt or attempt["status"] not in ("completed", "expired"):
            await send(
                reply_channel,
                "This member's latest attempt is not completed or expired. Wait for it to finish.",
            )
            return
        attempt_id = attempt["attempt_id"]
        # Roles are always applied in the exam community.
        member = await api("GET", f"/guilds/{GUILD_ID}/members/{user_id}")
        if member.get("user", {}).get("bot"):
            await send(reply_channel, "Bot accounts cannot be approved as candidates.")
            return
        await api("PUT", f"/guilds/{GUILD_ID}/members/{user_id}/roles/{VERIFIED_ROLE_ID}")
    except Exception as error:
        print(f"Approval failed: {error}")
        await send(
            reply_channel,
            "Approval failed. Check the member ID, bot permissions, and role order.",
        )
        return

    # Verified was granted successfully even if cleanup fails afterwards.
    cleanup_failed = False
    if PENDING_ROLE_ID:
        try:
            await api("DELETE", f"/guilds/{GUILD_ID}/members/{user_id}/roles/{PENDING_ROLE_ID}")
        except Exception as error:
            cleanup_failed = True
            print(f"Verified granted but Pending cleanup failed: {error}")
    display_name = (
        member.get("nick")
        or member.get("user", {}).get("global_name")
        or member.get("user", {}).get("username")
        or user_id
    )
    channel_deleted = await delete_test_channel(user_id)
    await announce_approval(
        f"Approved member {display_name}: Verified assigned by moderator {ctx.author.id}."
        + (" Pending could not be removed; remove it manually." if cleanup_failed else "")
        + ("" if channel_deleted else " Test channel could not be deleted; remove it manually."),
        origin_channel_id=reply_channel,
        member_name=display_name,
        attempt_id=attempt_id,
        user_id=user_id,
    )


async def report_role_error(action, user_id, error):
    print(f"{action} for member {user_id} failed: {error}")
    try:
        await post_results_notice(
            RESULTS_CHANNEL_ID,
            f"Role setup needs attention for member {user_id}: {action} failed. "
            "Check role IDs, Manage Roles, and the bot's role position.",
            thread_name=f"Role error — {user_id}",
        )
    except Exception:
        pass


@bot.event
async def on_member_join(member):
    if str(member.get("guild_id")) != GUILD_ID:
        return
    user = member.get("user", {})
    if user.get("bot") or not user.get("id"):
        return
    user_id = str(user["id"])
    # Fetch current roles rather than relying on a possibly stale join event.
    if PENDING_ROLE_ID:
        try:
            current = await api("GET", f"/guilds/{GUILD_ID}/members/{user_id}")
            roles = {str(role) for role in current.get("roles", [])}
            if VERIFIED_ROLE_ID in roles:
                if PENDING_ROLE_ID in roles:
                    await api("DELETE", f"/guilds/{GUILD_ID}/members/{user_id}/roles/{PENDING_ROLE_ID}")
                return
            await api("PUT", f"/guilds/{GUILD_ID}/members/{user_id}/roles/{PENDING_ROLE_ID}")
        except Exception as error:
            await report_role_error("Assign Pending", user_id, error)
            # Still create their private channel so a role error doesn't block setup.
    try:
        await create_test_channel(user_id)
    except Exception as error:
        print(f"New-member channel creation failed: {error}")


@bot.event
async def on_guild_member_update(member):
    # fluxer.py dispatches GUILD_MEMBER_UPDATE under this generic event name.
    if not PENDING_ROLE_ID or str(member.get("guild_id")) != GUILD_ID:
        return
    user_id = member.get("user", {}).get("id")
    roles = {str(role) for role in member.get("roles", [])}
    if not user_id or VERIFIED_ROLE_ID not in roles or PENDING_ROLE_ID not in roles:
        return
    try:
        # Recheck current state so an older update cannot undo a newer decision.
        current = await api("GET", f"/guilds/{GUILD_ID}/members/{user_id}")
        current_roles = {str(role) for role in current.get("roles", [])}
        if VERIFIED_ROLE_ID in current_roles and PENDING_ROLE_ID in current_roles:
            await api("DELETE", f"/guilds/{GUILD_ID}/members/{user_id}/roles/{PENDING_ROLE_ID}")
    except Exception as error:
        await report_role_error("Remove Pending after approval", user_id, error)


# Loaded fresh for every new attempt; existing attempts use their database snapshot.
QUESTIONS_FILE = BASE_DIR / "questions.json"

CONFIG_FILE = BASE_DIR / "config.json"

def initialize_database(path):
    """Create attempt history and import the legacy one-row-per-channel table once."""
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        legacy = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exams'"
        ).fetchone()
        migrated_table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exam_migrations'"
        ).fetchone()
        migrated = migrated_table and connection.execute(
            "SELECT 1 FROM exam_migrations WHERE name='legacy_exams_v1'"
        ).fetchone()
        if legacy and not migrated:
            # A real SQLite backup captures a consistent pre-migration copy.
            backup_path = Path(str(path) + ".before-retakes.bak")
            if backup_path.exists():
                raise RuntimeError(
                    f"Migration backup already exists: {backup_path.name}. "
                    "Preserve it and choose a different filename before retrying migration."
                )
            with sqlite3.connect(backup_path) as backup:
                connection.backup(backup)
        with connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS exam_attempts (
                    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    deadline REAL NOT NULL,
                    questions TEXT NOT NULL,
                    answers TEXT NOT NULL,
                    status TEXT NOT NULL
                )
                
            """)
            columns = [row["name"] for row in connection.execute("PRAGMA table_info(exam_attempts)")]
            if "last_question_ids" not in columns:
                connection.execute("ALTER TABLE exam_attempts ADD COLUMN last_question_ids TEXT NOT NULL DEFAULT '[]'")

            connection.execute("CREATE TABLE IF NOT EXISTS exam_migrations (name TEXT PRIMARY KEY)")
            connection.execute("CREATE TABLE IF NOT EXISTS exam_start_commands (message_id TEXT PRIMARY KEY)")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS exam_result_threads (
                    attempt_id INTEGER NOT NULL,
                    destination_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (attempt_id, destination_id)
                )
            """)
            if not migrated:
                if legacy:
                    connection.execute("""
                        INSERT INTO exam_attempts
                        (channel_id,user_id,created_at,deadline,questions,answers,status)
                        SELECT channel_id,user_id,0,deadline,questions,answers,status FROM exams
                    """)
                connection.execute("INSERT INTO exam_migrations VALUES ('legacy_exams_v1')")
            connection.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_exam_per_user
                ON exam_attempts(user_id) WHERE status='active'
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS exam_user_history
                ON exam_attempts(user_id,attempt_id)
            """)
        return connection
    except Exception:
        connection.close()
        raise


db = initialize_database(DATA_DIR / "exam.db")
with db:
    db.execute("""
        CREATE TABLE IF NOT EXISTS game_words (
            entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
            word TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            message_id TEXT NOT NULL UNIQUE,
            played_at REAL NOT NULL
        )
    """)


def remember_result_thread(attempt_id, destination_id, thread_id):
    """Remember the forum post/thread used for an attempt's results."""
    with db:
        db.execute(
            """
            INSERT INTO exam_result_threads
                (attempt_id, destination_id, thread_id, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(attempt_id, destination_id)
            DO UPDATE SET
                thread_id = excluded.thread_id,
                created_at = excluded.created_at
            """,
            (attempt_id, str(destination_id), str(thread_id), time.time()),
        )


def result_thread_for(attempt_id, destination_id):
    if attempt_id is None:
        return None
    row = db.execute(
        "SELECT thread_id FROM exam_result_threads "
        "WHERE attempt_id = ? AND destination_id = ?",
        (attempt_id, str(destination_id)),
    ).fetchone()
    return str(row["thread_id"]) if row else None


EXTRA_FILE = BASE_DIR / "extra_words.txt"
WORDS = frozenset(
    WORD_FILE.read_text(encoding="utf-8").split()
    + (EXTRA_FILE.read_text(encoding="utf-8").lower().split() if EXTRA_FILE.exists() else [])
)

print(f"Game dictionary loaded: {len(WORDS)} words")

exam_lock = asyncio.Lock()
timer_task = None


def question_text(question):
    return question["text"] if isinstance(question, dict) else question


def question_choices(question):
    if not isinstance(question, dict):
        return {}
    if question.get("type") == "open_ended":
        return {}
    if question.get("options"):
        return question["options"]
    # Older saved attempts contain options inside the question text.
    return dict(re.findall(r"(?m)^([A-Z])\)\s*(.*)$", question["text"]))


def is_graded(question):
    return (
        isinstance(question, dict)
        and question.get("type") != "open_ended"
        and question.get("correct") is not None
    )


def load_config():
    """Load settings for a new attempt; saved deadlines remain unchanged."""
    try:
        config = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as error:
        raise ValueError(
            f"config.json: invalid JSON at line {error.lineno}, "
            f"column {error.colno}: {error.msg}"
        ) from error
    if not isinstance(config, dict):
        raise ValueError("config.json must contain a JSON object")
    minutes = config.get("test_duration_minutes")
    # null / omitted = no timer; a positive int enables a deadline.
    if minutes is None:
        config = {**config, "test_duration_minutes": None}
    elif type(minutes) is not int or minutes < 1:
        raise ValueError(
            "test_duration_minutes must be null (no timer) or a positive whole number"
        )
    unknown = set(config) - {"test_duration_minutes"}
    if unknown:
        raise ValueError("Unknown config.json setting: " + ", ".join(sorted(unknown)))
    return config


def load_questions():
    """Read and validate the editable test file without changing active attempts."""
    try:
        questions = json.loads(QUESTIONS_FILE.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as error:
        raise ValueError(
            f"questions.json: invalid JSON at line {error.lineno}, "
            f"column {error.colno}: {error.msg}"
        ) from error
    if not isinstance(questions, list) or not questions:
        raise ValueError("questions.json must contain a non-empty list of questions")
    for index, question in enumerate(questions, 1):
        label = f"Question {index}"
        if not isinstance(question, dict):
            raise ValueError(f"{label}: must be a JSON object")
        if not isinstance(question.get("text"), str) or not question["text"].strip():
            raise ValueError(f"{label}: text must be a non-empty string")
                
        question_type = question.get("type")
        if question_type not in ("multiple_choice", "random_choice", "open_ended"):
            raise ValueError(
                f"{label}: type must be multiple_choice, random_choice, or open_ended"
            )

        if question_type in ("multiple_choice", "random_choice"):
            options = question.get("options")
            if not isinstance(options, dict) or not options:
                raise ValueError(f"{label}: provide at least one option")
            if any(
                not isinstance(key, str)
                or not re.fullmatch(r"[A-Z]", key)
                or not isinstance(value, str)
                or not value.strip()
                for key, value in options.items()
            ):
                raise ValueError(
                    f"{label}: options need uppercase letters and non-empty text"
                )

            if question_type == "multiple_choice":
                # Omit correct for ungraded choices (Yes/No, affirmations) → mod review.
                if "correct" in question:
                    correct = question.get("correct")
                    if not isinstance(correct, str) or correct not in options:
                        raise ValueError(
                            f"{label}: correct must match one of the option letters"
                        )
            elif "correct" in question:
                raise ValueError(
                    f"{label}: random_choice questions must omit correct")

        elif "correct" in question or "options" in question:
            raise ValueError(
                f"{label}: open-ended questions must omit correct and options"
            )
        if "image" in question:
            image = question["image"]
            if not isinstance(image, str) or not image.strip():
                raise ValueError(f"{label}: image must be a relative filename")
            image_path = (BASE_DIR / image).resolve()
            if not image_path.is_relative_to(BASE_DIR) or not image_path.is_file():
                raise ValueError(f"{label}: image must exist inside the bot folder: {image}")
        rendered = question["text"] + "".join(
            f"\n{key}) {value}" for key, value in question.get("options", {}).items()
        )
        if len(rendered) > 1500:
            raise ValueError(f"{label}: shorten the question/options to 1500 characters")
    return questions


async def present_question(channel_id, questions, index, user_id, attempt_id):
    question = questions[index]
    body = "\n".join(
        f"## {line}" if line.strip() else ""
        for line in question_text(question).splitlines()
    )
    text = f"Question {index + 1}/{len(questions)}:\n{body}"
    choices = question_choices(question)
    if isinstance(question, dict) and question.get("options"):
        text += "\n" + "\n".join(f"## {letter}) {label}" for letter, label in choices.items())
    if not choices:
        text += "\n\nResponse must be a single message."

    image = question.get("image") if isinstance(question, dict) else None
    message = await send(
        channel_id, f"<@{user_id}>",
        image=image, mention_user=user_id,
        embed=make_embed(text, image=image),
    )
    return [message["id"]]


async def delete_messages(channel_id, message_ids):
    for message_id in message_ids:
        try:
            await api("DELETE", f"/channels/{channel_id}/messages/{message_id}")
        except Exception as error:
            print(f"Could not delete message {message_id}: {error}")

async def sweep_channel(channel_id, keep_id):
    """Delete every message in the channel except the one with keep_id."""
    try:
        before = None
        while True:
            path = f"/channels/{channel_id}/messages?limit=100"
            if before:
                path += f"&before={before}"
            batch = await api("GET", path)
            if not batch:
                break
            before = min(int(m["id"]) for m in batch)
            ids = [m["id"] for m in batch if str(m["id"]) != keep_id]
            if ids:
                await delete_messages(channel_id, ids)
    except Exception as error:
        print(f"Channel sweep failed: {error}")

async def finish_exam(attempt_id, status):
    row = db.execute(
        "SELECT * FROM exam_attempts WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()

    if not row or row["status"] != "active":
        return

    db.execute(
        "UPDATE exam_attempts SET status = ? WHERE attempt_id = ?",
        (status, attempt_id),
    )
    db.commit()

    channel_id = row["channel_id"]
    user_id = row["user_id"]
    display_name = await member_display_name(user_id)
    questions = json.loads(row["questions"])
    answers = json.loads(row["answers"])

    score = 0
    graded_count = 0
    reports = []
    manual_submitted = 0
    manual_total = 0

    for index, question in enumerate(questions):
        answer = (
            answers[index]["text"]
            if index < len(answers)
            else None
        )

        if isinstance(question, dict):
            question_text = question["text"]
            correct = question.get("correct") if is_graded(question) else None
        else:
            # Preserve compatibility with existing older tests.
            question_text = question
            correct = None

        if correct is not None:
            graded_count += 1
            is_correct = (
                answer is not None
                and answer.strip().upper() == correct.upper()
            )
            score += int(is_correct)

            verdict = (
                "Correct"
                if is_correct
                else "Unanswered" if answer is None else "Incorrect"
            )
            grading = (
                f"\nResult: {verdict}"
                f"\nCorrect answer: {correct}"
            )
        else:
            manual_total += 1
            manual_submitted += int(answer is not None)
            grading = "\nResult: Awaiting moderator review" if answer is not None else "\nResult: Unanswered (manual-review question)"

        choices = question_choices(question)
        if isinstance(question, dict) and question.get("options"):
            question_text += "\n" + "\n".join(f"{key}) {value}" for key, value in choices.items())
        reports.append((
            f"Question {index + 1}: {question_text}\n\n"
            f"Answer: {answer if answer is not None else '(No answer)'}"
            f"{grading}",
            question.get("image") if isinstance(question, dict) else None,
            correct is None,
        ))


    score_text = (
        f"You answered {score} out of {graded_count} "
        "graded questions correctly."
        if graded_count
        else "No automatically graded questions."
    )
    score_text += (
        f"\nResponses awaiting moderator review: "
        f"{manual_submitted}/{manual_total}."
    )

    notice = (
        "Test completed."
        if status == "completed"
        else "**Time is up.**"
    )

    summary_id = None
    try:
        sent = await send(
            channel_id,
            f"<@{user_id}> — Attempt #{attempt_id}: {notice}\n{score_text}\n"
            "A moderator can review your answers. Type !retake for a fresh attempt.",
            mention_user=user_id,
        )
        summary_id = str(sent["id"])
    except Exception as error:
        print(f"Could not send completion notice: {error}")

    if summary_id:
        await sweep_channel(channel_id, summary_id)

    # Member ID is first and labeled so a numeric nick cannot be mistaken for it.
    if graded_count:
        summary_text = (
            f"**Entry test #{attempt_id}: {status}**\n"
            f"**Member ID:** `{user_id}`\n"
            f"**Member:** {display_name}\n"
            f"**Channel:** <#{channel_id}>\n"
            f"**Answered:** {len(answers)}/{len(questions)}\n"
            f"**Score:** {score}/{graded_count}\n"
            f"**Responses for review:** {manual_submitted}/{manual_total}"
        )
    else:
        summary_text = (
            f"**Entry test #{attempt_id}: {status}**\n"
            f"**Member ID:** `{user_id}`\n"
            f"**Member:** {display_name}\n"
            f"**Channel:** <#{channel_id}>\n"
            f"**Answered:** {len(answers)}/{len(questions)}\n"
            "**Grading:** Manual review"
        )

    destinations = [RESULTS_CHANNEL_ID]
    if CROSSPOST_RESULTS_CHANNEL_ID:
        destinations.append(CROSSPOST_RESULTS_CHANNEL_ID)

    for dest in destinations:
        try:
            await deliver_results_to_channel(
                dest, attempt_id, display_name, user_id, summary_text, reports,
            )
        except Exception as error:
            label = "Crosspost" if dest == CROSSPOST_RESULTS_CHANNEL_ID else "Results"
            print(
                f"{label} delivery failed for channel {dest}; "
                f"answers remain in exam.db. Details: {error}"
            )


# Discord/Fluxer channel types used for results destinations.
FORUM_CHANNEL_TYPES = {15, 16}  # guild forum, guild media
THREAD_CHANNEL_TYPES = {10, 11, 12}  # announcement / public / private threads
FORUM_REQUIRE_TAG = 1 << 4


def is_forum_channel_type(channel_type):
    try:
        return int(channel_type) in FORUM_CHANNEL_TYPES
    except (TypeError, ValueError):
        return False


def is_thread_channel_type(channel_type):
    try:
        return int(channel_type) in THREAD_CHANNEL_TYPES
    except (TypeError, ValueError):
        return False


def forum_tags_for_new_post(channel):
    """Return applied_tags when the forum requires a tag; otherwise None."""
    if not channel:
        return None
    try:
        flags = int(channel.get("flags") or 0)
    except (TypeError, ValueError):
        flags = 0
    if not (flags & FORUM_REQUIRE_TAG):
        return None
    for tag in channel.get("available_tags") or []:
        if not isinstance(tag, dict):
            continue
        tag_id = tag.get("id")
        if tag_id is not None:
            return [str(tag_id)]
    return None


async def create_forum_post(forum_id, name, content, embed=None, embeds=None,
                            images=None, channel=None):
    """Create a forum/media post; returns the new thread channel id."""
    if channel is None:
        channel = await api("GET", f"/channels/{forum_id}")
    message = {
        "content": content,
        "allowed_mentions": {"parse": []},
        "nonce": uuid.uuid4().hex,
    }
    all_embeds = []
    if embed:
        all_embeds.append(embed)
    if embeds:
        all_embeds.extend(embeds)
    if all_embeds:
        message["embeds"] = all_embeds
    body = {
        "name": str(name).replace("\n", " ").strip()[:100] or "Form result",
        "message": message,
    }
    tags = forum_tags_for_new_post(channel)
    if tags:
        body["applied_tags"] = tags
    thread = await api(
        "POST",
        f"/channels/{forum_id}/threads",
        body,
        images=images,
        attachments_in_message=True,
    )
    thread_id = str(thread.get("id") or "")
    if not thread_id:
        raise RuntimeError(f"Forum post in {forum_id} returned no thread id")
    return thread_id


async def post_results_notice(dest, text, *, thread_name="Form Bot notice"):
    """Post a short notice to a text results channel or as a forum/media post."""
    channel = await api("GET", f"/channels/{dest}")
    if is_forum_channel_type(channel.get("type")):
        await create_forum_post(dest, thread_name, text, channel=channel)
    else:
        await send(dest, text)


# Fluxer limits for one message: 4000 content characters for bots and 6000
# characters across all embeds (4096 per embed description). At most 10 embeds.
MESSAGE_CONTENT_LIMIT = 4000
EMBED_TOTAL_LIMIT = 6000
EMBED_DESCRIPTION_LIMIT = 4096
MAX_EMBEDS = 10


def split_text(text, limit):
    """Split text into a head that fits limit and a remaining tail."""
    if limit <= 0 or not text:
        return "", text
    if len(text) <= limit:
        return text, ""
    cut = text.rfind("\n\n", 0, limit)
    if cut < limit // 2:
        cut = text.rfind("\n", 0, limit)
    if cut < limit // 2:
        cut = limit
    return text[:cut].rstrip(), text[cut:].lstrip()


def build_result_message(summary_text, reports):
    """Pack the summary and every answer into one message where possible.

    Reports stay in graded-then-manual order. Each report gets its own embed so
    question images stay linked via attachment:// on that embed. Upload names are
    prefixed with an index so two different files that share a basename do not
    collide. Overflow that cannot fit the embed budget is returned as
    (text, image_ref) follow-ups.
    """
    ordered_reports = [report for report in reports if not report[2]]
    ordered_reports += [report for report in reports if report[2]]

    content = summary_text
    embeds = []
    images = []  # (relative_path, unique_upload_name)
    leftover = []  # list of (text, image_ref_or_None)
    embed_chars = 0
    pending = list(ordered_reports)
    attachment_index = 0

    def image_ref(path):
        nonlocal attachment_index
        upload_name = f"{attachment_index}-{Path(path).name}"
        attachment_index += 1
        return (path, upload_name)

    while pending:
        report, image, _ = pending.pop(0)
        remaining = report
        chunks = []
        while remaining:
            if len(remaining) <= EMBED_DESCRIPTION_LIMIT:
                chunk, remaining = remaining, ""
            else:
                chunk, remaining = split_text(remaining, EMBED_DESCRIPTION_LIMIT)
                if not chunk:
                    chunk, remaining = (
                        remaining[:EMBED_DESCRIPTION_LIMIT],
                        remaining[EMBED_DESCRIPTION_LIMIT:],
                    )
            chunks.append(chunk)

        for index, chunk in enumerate(chunks):
            use_image = image_ref(image) if index == 0 and image else None
            if (
                len(embeds) >= MAX_EMBEDS
                or embed_chars + len(chunk) > EMBED_TOTAL_LIMIT
            ):
                leftover.append((chunk, use_image))
                for later in chunks[index + 1:]:
                    leftover.append((later, None))
                for later_report, later_image, _ in pending:
                    leftover.append((
                        later_report,
                        image_ref(later_image) if later_image else None,
                    ))
                pending.clear()
                break
            if use_image:
                _, upload_name = use_image
                embeds.append(
                    make_embed(chunk, image=use_image[0], attachment_name=upload_name)
                )
                images.append(use_image)
            else:
                embeds.append(make_embed(chunk))
            embed_chars += len(chunk)

    return content, embeds, leftover, images


async def deliver_results_to_channel(dest, attempt_id, display_name, user_id,
                                     summary_text, reports):
    """Post the summary and all answers in a single message.

    Forum/media destinations get one new post/thread; text destinations get one
    message. The durable member ID is used for the post title so !approve stays
    unambiguous; display_name remains in the summary body.
    """
    content, embeds, leftover, images = build_result_message(
        summary_text, reports,
    )
    channel = await api("GET", f"/channels/{dest}")
    # Prefer the snowflake in the title (fits the 100-char limit; !approve uses it).
    thread_name = f"Attempt #{attempt_id} — {user_id}"

    if is_forum_channel_type(channel.get("type")):
        target = await create_forum_post(
            dest, thread_name, content, embeds=embeds, images=images,
            channel=channel,
        )
        remember_result_thread(attempt_id, dest, target)
    else:
        await send(dest, content, embeds=embeds, images=images)
        target = dest

    # Only extremely long forms should need this fallback; each leftover piece
    # keeps its own image so pictured questions stay linked.
    for text, image in leftover:
        for offset in range(0, len(text), MESSAGE_CONTENT_LIMIT):
            chunk = text[offset:offset + MESSAGE_CONTENT_LIMIT]
            await send(
                target,
                chunk,
                image=image if offset == 0 else None,
            )


async def results_root_for_channel(channel):
    """
    Return RESULTS_CHANNEL_ID / CROSSPOST_RESULTS_CHANNEL_ID if this channel is
    that destination or a thread under a forum/media results destination.
    """
    if not channel:
        return None
    channel_id = str(getattr(channel, "id", None) or getattr(channel, "channel_id", "") or "")
    if channel_id in RESULTS_CHANNEL_IDS:
        return channel_id
    parent_id = getattr(channel, "parent_id", None)
    if parent_id is None and hasattr(channel, "get"):
        parent_id = channel.get("parent_id")
    if parent_id is not None and str(parent_id) in RESULTS_CHANNEL_IDS:
        return str(parent_id)
    # Thread objects sometimes omit parent_id until fetched.
    channel_type = getattr(channel, "type", None)
    if channel_type is None and hasattr(channel, "get"):
        channel_type = channel.get("type")
    if channel_id and is_thread_channel_type(channel_type):
        try:
            data = await api("GET", f"/channels/{channel_id}")
        except Exception:
            return None
        parent = data.get("parent_id")
        if parent is not None and str(parent) in RESULTS_CHANNEL_IDS:
            return str(parent)
    return None


async def watch_deadlines():
    while True:
        try:
            async with exam_lock:
                # deadline <= 0 means untimed (no expiry).
                expired = db.execute(
                    """
                    SELECT attempt_id FROM exam_attempts
                    WHERE status = 'active' AND deadline > 0 AND deadline <= ?
                    """,
                    (time.time(),),
                ).fetchall()

                for row in expired:
                    await finish_exam(row["attempt_id"], "expired")

        except Exception as error:
            print(f"Deadline check failed: {error}")

        await asyncio.sleep(2)


async def candidate_notice(channel_id, user_id, text):
    await send(channel_id, f"<@{user_id}> {text}", mention_user=user_id)


async def start_attempt(channel_id, user_id):
    """Called under exam_lock. Configuration is snapshotted for this attempt."""
    try:
        config = load_config()
        questions = load_questions()
        for question in questions:
            if question["type"] == "random_choice":
                question["correct"] = random.choice(list(question["options"]))
        duration_minutes = config["test_duration_minutes"]
    except (OSError, ValueError) as error:
        print(f"Cannot start test: {error}")
        await candidate_notice(channel_id, user_id,
            "The test configuration needs attention. Contact a moderator. Your attempt has not started.")
        return
    now = time.time()
    # -1 = no timer; positive unix time = expire at that deadline.
    deadline = -1.0 if duration_minutes is None else now + duration_minutes * 60
    with db:
        cursor = db.execute(
            """INSERT INTO exam_attempts
            (channel_id,user_id,created_at,deadline,questions,answers,status)
            VALUES (?,?,?,?,?,?,?)""",
            (channel_id,user_id,now,deadline,
             json.dumps(questions),"[]","active"),
        )
    attempt_id = cursor.lastrowid
    if duration_minutes is None:
        title = f"Attempt #{attempt_id}: your form has started (no time limit)."
    else:
        title = f"Attempt #{attempt_id}: your {duration_minutes}-minute test has started."
    await send(
        channel_id, f"<@{user_id}>", mention_user=user_id,
        embed=make_embed(
            "Multiple Choice: reply with a single letter - written responses are NOT recorded.\n"
            "Open Ended: reply with a single text response.\n"
            "All answers are final - no edits.",
            title=title,
        ),
    )
    ids = await present_question(channel_id, questions, 0, user_id, attempt_id)
    with db:
        db.execute("UPDATE exam_attempts SET last_question_ids=? WHERE attempt_id=?",
                   (json.dumps(ids), attempt_id))

def last_game_entry():
    return db.execute(
        "SELECT word, user_id FROM game_words ORDER BY entry_id DESC LIMIT 1"
    ).fetchone()


def check_game_word(word, user_id):
    """Return a reason string if the entry breaks a rule, otherwise None."""
    if not re.fullmatch(r"[a-z]+", word):
        return "entries must be a single word made of letters only"
    if word not in WORDS:
        return "that word was not found in the dictionary"
    last = last_game_entry()
    if last:
        if last["user_id"] == user_id:
            return "you cannot take two turns in a row"
        if word[0] != last["word"][-1]:
            return f"the word must begin with \"{last['word'][-1]}\""
    if db.execute("SELECT 1 FROM game_words WHERE word = ?", (word,)).fetchone():
        return "that word has already been played"
    return None


async def game_notice(channel_id, user_id, text):
    """Post a mention that deletes itself after about 10 seconds."""
    try:
        notice = await send(channel_id, f"<@{user_id}> {text}", mention_user=user_id)
        await asyncio.sleep(10)
        await delete_messages(channel_id, [notice["id"]])
    except Exception as error:
        print(f"Game notice failed: {error}")


async def handle_game_message(message, user_id, channel_id):
    word = message.content.strip().lower()
    message_id = str(message.id)
    if db.execute("SELECT 1 FROM game_words WHERE message_id = ?", (message_id,)).fetchone():
        return  # gateway replay of an accepted word
    reason = check_game_word(word, user_id)
    if reason:
        await delete_messages(channel_id, [message_id])
        asyncio.create_task(game_notice(
            channel_id, user_id, f"\"{word[:40]}\" was removed: {reason}."))
        return
    try:
        with db:
            db.execute(
                "INSERT INTO game_words (word,user_id,message_id,played_at) VALUES (?,?,?,?)",
                (word, user_id, message_id, time.time()),
            )
    except sqlite3.IntegrityError:
        await delete_messages(channel_id, [message_id])
        asyncio.create_task(game_notice(
            channel_id, user_id, "that word was just played by someone else."))

@bot.command()
async def game_import(ctx):
    # Owner only, in the game channel, and only while the table is empty.
    if str(ctx.author.id) != OWNER_ID or str(ctx.channel_id) != GAME_CHANNEL_ID:
        return
    if last_game_entry():
        await send(GAME_CHANNEL_ID, "Import refused: the game table already has entries.")
        return
    messages = []
    before = None
    while True:
        path = f"/channels/{GAME_CHANNEL_ID}/messages?limit=100"
        if before:
            path += f"&before={before}"
        batch = await api("GET", path)
        if not batch:
            break
        messages.extend(batch)
        before = min(int(m["id"]) for m in batch)
    messages.sort(key=lambda m: int(m["id"]))
    imported = skipped = 0
    for message in messages:
        author = message.get("author", {})
        if author.get("bot") or str(message.get("id")) == str(ctx.id):
            continue
        word = message.get("content", "").strip().lower()
        user_id = str(author.get("id"))
        reason = None
        if not re.fullmatch(r"[a-z]+", word):
            reason = "not a single word of letters"
        elif word not in WORDS:
            reason = "not in the dictionary"
        elif db.execute("SELECT 1 FROM game_words WHERE word = ?", (word,)).fetchone():
            reason = "already played"
        if reason:
            skipped += 1
            print(f"Import skipped {word[:40]!r}: {reason}")
            continue

        with db:
            db.execute(
                "INSERT INTO game_words (word,user_id,message_id,played_at) VALUES (?,?,?,?)",
                (word, user_id, str(message["id"]), time.time()),
            )
        imported += 1
    last = last_game_entry()
    await send(
        GAME_CHANNEL_ID,
        f"Import complete: {imported} words recorded, {skipped} skipped."
        + (f" Next word must begin with \"{last['word'][-1]}\"." if last else ""),
    )


@bot.event
async def on_message(message):
    global timer_task
    if message.author.bot or not message.channel:
        return
    if str(message.channel.guild_id) != GUILD_ID:
        return
    channel_id = str(message.channel_id)
    user_id = str(message.author.id)
    text = message.content.strip()
    if GAME_CHANNEL_ID and channel_id == GAME_CHANNEL_ID:
        if text.startswith("!"):
            return
        await handle_game_message(message, user_id, channel_id)
        return
    pending_expiry = purge_pending.get(channel_id)
    if pending_expiry is not None and user_id == OWNER_ID:
        if text.lower() in ("y", "n"):
            del purge_pending[channel_id]
            if time.time() > pending_expiry:
                await send(channel_id, "Purge confirmation expired. Type !purge again.")
            elif text.lower() == "y":
                await run_purge(channel_id)
            else:
                await send(channel_id, "Purge cancelled.")
            return
    is_shared = bool(TAKE_TEST_CHANNEL_ID and channel_id == TAKE_TEST_CHANNEL_ID)
    if not is_shared and message.channel.name != f"test-{user_id}":
        return
    if timer_task is None or timer_task.done():
        timer_task = asyncio.create_task(watch_deadlines())
    async with exam_lock:
        active = db.execute(
            "SELECT * FROM exam_attempts WHERE user_id = ? AND status='active'",
            (user_id,),
        ).fetchone()
        # Expire only this user's overdue timed attempt before processing a new command.
        if active and active["deadline"] > 0 and time.time() >= active["deadline"]:
            await finish_exam(active["attempt_id"], "expired")
            active = None
        command = text.lower()
        if command in ("!start", "!retake"):
            if active:
                if active["deadline"] > 0:
                    active_hint = (
                        "Finish it or wait for its deadline; the timer cannot be restarted."
                    )
                else:
                    active_hint = (
                        "Finish it first; this attempt has no time limit and cannot be restarted."
                    )
                await candidate_notice(channel_id, user_id,
                    f"Attempt #{active['attempt_id']} is already active in <#{active['channel_id']}>. "
                    + active_hint)
                return
            # Remember start commands across reconnects/restarts to avoid replay-created retakes.
            with db:
                inserted = db.execute(
                    "INSERT OR IGNORE INTO exam_start_commands(message_id) VALUES (?)",
                    (str(message.id),),
                ).rowcount
            if inserted:
                await start_attempt(channel_id, user_id)
            return
        if not active:
            # Do not react to ordinary conversation in the shared channel.
            if command == "!question":
                await candidate_notice(channel_id, user_id, "No active test. Type !start or !retake.")
            elif not is_shared and text and not text.startswith("!"):
                await candidate_notice(channel_id, user_id, "Type !start or !retake when ready.")
            return
        if active["channel_id"] != channel_id:
            if command == "!question":
                await candidate_notice(channel_id, user_id,
                    f"Your active test is in <#{active['channel_id']}>.")
            return
        questions = json.loads(active["questions"])
        answers = json.loads(active["answers"])
        if command == "!question":
            if len(answers) < len(questions):
                await present_question(channel_id, questions, len(answers), user_id, active["attempt_id"])
            return
        if text.startswith("!") or not text:
            return
        # Gateway replay must not turn the same answer into a later answer.
        previous_answers = db.execute(
            "SELECT answers FROM exam_attempts WHERE user_id = ?", (user_id,),
        ).fetchall()
        if any(str(answer.get("message_id")) == str(message.id)
               for old in previous_answers for answer in json.loads(old["answers"])):
            return
        questions_answered = len(answers)
        if questions_answered >= len(questions):
            return
        choices = question_choices(questions[questions_answered])
        if choices:
            choice = text.upper()
            if choice not in choices:
                notice = await send(
                    channel_id,
                    f"<@{user_id}> **Please reply with one letter:** " + ", ".join(choices),
                    mention_user=user_id,
                )
                with db:
                    db.execute(
                        "UPDATE exam_attempts SET last_question_ids=? WHERE attempt_id=?",
                        (json.dumps(json.loads(active["last_question_ids"]) + [notice["id"]]),
                         active["attempt_id"]),
                    )
                return
            text = choice
        answers.append({"text":text,"submitted_at":time.time(),"message_id":str(message.id)})
        with db:
            db.execute("UPDATE exam_attempts SET answers=? WHERE attempt_id=?",
                       (json.dumps(answers),active["attempt_id"]))
        await delete_messages(channel_id, [str(message.id)])

        if len(answers) == len(questions):
            await finish_exam(active["attempt_id"], "completed")
        else:
            await delete_messages(channel_id, json.loads(active["last_question_ids"]))
            ids = await present_question(channel_id, questions, len(answers), user_id, active["attempt_id"])
            with db:
                db.execute("UPDATE exam_attempts SET last_question_ids=? WHERE attempt_id=?",
                           (json.dumps(ids), active["attempt_id"]))

load_config()
load_questions()  # Fail clearly at startup if a configuration file is invalid.

bot.run(TOKEN)
#come be tested and become known - ratdrome.com