"""
ServerForge — Discord Bot + Flask API
======================================
Hosted on Railway. Dashboard is a static HTML file on GitHub Pages.

Environment variables (set in Railway dashboard):
    DISCORD_BOT_TOKEN   — your bot token (required)
    DASHBOARD_SECRET    — a secret string the dashboard sends with every request
    PORT                — set automatically by Railway (do not override)
"""

import os
import asyncio
import threading
import logging
import requests as req

from flask import Flask, request, jsonify
from flask_cors import CORS
import discord
from discord.ext import commands

# ── CONFIG ────────────────────────────────────────────────────────
BOT_TOKEN        = os.environ["DISCORD_BOT_TOKEN"]           # Railway env var — crashes loudly if missing
DASHBOARD_SECRET = os.getenv("DASHBOARD_SECRET", "")         # Optional auth
PORT             = int(os.getenv("PORT", 5000))               # Railway sets this automatically

# ── LOGGING ───────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("serverforge")

# ── BOT ───────────────────────────────────────────────────────────
intents         = discord.Intents.default()
intents.guilds  = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)
_bot_loop: asyncio.AbstractEventLoop | None = None


@bot.event
async def on_ready():
    global _bot_loop
    _bot_loop = asyncio.get_running_loop()
    log.info("Bot ready: %s  (id=%s)", bot.user, bot.user.id)
    log.info("Guilds: %d", len(bot.guilds))


# ── DISCORD HELPERS ───────────────────────────────────────────────

BOT_CLIENT_IDS = {
    "carl-bot":    "235148962103951360",
    "mee6":        "159985870458322944",
    "dyno":        "155149108183695360",
    "statbot":     "491769129318088714",
    "hydra":       "775102338798084096",
    "ticket-tool": "557628352828014614",
}


async def _setup_server(guild_id: int, template: dict, invite_target_id: str | None) -> dict:
    guild = bot.get_guild(guild_id)
    if not guild:
        try:
            guild = await bot.fetch_guild(guild_id)
        except discord.NotFound:
            return {"success": False, "error": "Server not found. Make sure the bot is in it."}
        except discord.Forbidden:
            return {"success": False, "error": "Bot doesn't have permission to access that server."}

    name       = template.get("name", guild.name)
    categories = template.get("categories", [])
    roles_data = template.get("roles", [])
    bots       = template.get("bots", [])

    try:
        await guild.edit(name=name)
        log.info("Renamed guild to: %s", name)
    except discord.Forbidden:
        return {"success": False, "error": "Bot needs Administrator permission in that server."}

    for ch in list(guild.channels):
        try:
            await ch.delete(reason="ServerForge template setup")
        except Exception:
            pass
        await asyncio.sleep(0.2)

    for role in list(guild.roles):
        if role.is_default() or role.managed:
            continue
        try:
            await role.delete(reason="ServerForge template setup")
        except Exception:
            pass
        await asyncio.sleep(0.2)

    for role_data in reversed(roles_data):
        rname   = role_data.get("name", "Role")
        hex_col = role_data.get("color", "#5865f2").lstrip("#")
        color   = discord.Color(int(hex_col, 16))
        perms   = discord.Permissions.all() if rname.lower() == "admin" else discord.Permissions.none()
        await guild.create_role(name=rname, color=color, permissions=perms, reason="ServerForge template setup")
        log.info("  role: %s", rname)
        await asyncio.sleep(0.3)

    for cat in categories:
        category_obj = await guild.create_category(name=cat.get("name", "GENERAL"))
        log.info("  category: %s", cat.get("name"))
        await asyncio.sleep(0.3)
        for ch in cat.get("channels", []):
            ch_name = ch.get("name", "channel")
            if ch.get("type") == "voice":
                await guild.create_voice_channel(name=ch_name, category=category_obj)
            else:
                await guild.create_text_channel(name=ch_name, category=category_obj)
            log.info("    channel: %s (%s)", ch_name, ch.get("type", "text"))
            await asyncio.sleep(0.25)

    invite_link   = None
    text_channels = [c for c in guild.channels if isinstance(c, discord.TextChannel)]
    if text_channels:
        inv         = await text_channels[0].create_invite(max_age=0, max_uses=0, unique=True)
        invite_link = inv.url
        log.info("  invite: %s", invite_link)

    if invite_target_id and invite_link:
        try:
            user = await bot.fetch_user(int(invite_target_id))
            await user.send(
                f"🎉 **Your new Discord server is ready!**\n\n"
                f"**Server:** {name}\n"
                f"**Invite:** {invite_link}\n\n"
                f"Once you've joined, ownership can be transferred to you via the ServerForge dashboard."
            )
            log.info("  DM'd invite to %s", invite_target_id)
        except Exception as exc:
            log.warning("  Could not DM %s: %s", invite_target_id, exc)

    bot_invites = []
    for bid in bots:
        cid = BOT_CLIENT_IDS.get(bid)
        if cid:
            bot_invites.append({
                "name": bid,
                "url":  f"https://discord.com/api/oauth2/authorize?client_id={cid}&guild_id={guild.id}&scope=bot&permissions=8",
            })

    return {
        "success":    True,
        "serverId":   str(guild.id),
        "serverName": name,
        "inviteLink": invite_link,
        "botInvites": bot_invites,
    }


async def _transfer_ownership(server_id: int, target_user_id: int) -> dict:
    guild = bot.get_guild(server_id)
    if not guild:
        return {"success": False, "error": "Server not found (bot may not be in it)"}

    member = guild.get_member(target_user_id)
    if not member:
        try:
            member = await guild.fetch_member(target_user_id)
        except discord.NotFound:
            return {"success": False, "error": "That user is not in the server yet — they need to join first."}

    await guild.edit(owner=member)
    log.info("Transferred ownership of %s to %s", guild.name, member)
    try:
        await member.send(f"👑 **You are now the owner of '{guild.name}'!** Ownership was transferred via ServerForge.")
    except Exception:
        pass
    return {"success": True}


# ── FLASK API ─────────────────────────────────────────────────────
flask_app = Flask(__name__)
CORS(flask_app)   # Allow requests from GitHub Pages (any origin)


def _check_secret():
    """If DASHBOARD_SECRET is set, require it as a header or JSON field."""
    if not DASHBOARD_SECRET:
        return True
    secret = (
        request.headers.get("X-Dashboard-Secret")
        or (request.get_json(silent=True) or {}).get("secret", "")
    )
    return secret == DASHBOARD_SECRET


def _run_coro(coro):
    if _bot_loop is None:
        return {"success": False, "error": "Bot is not ready yet — try again in a moment"}
    future = asyncio.run_coroutine_threadsafe(coro, _bot_loop)
    return future.result(timeout=120)


@flask_app.route("/api/status", methods=["GET"])
def api_status():
    ready  = bot.is_ready()
    guilds = [{"id": str(g.id), "name": g.name} for g in bot.guilds] if ready else []
    return jsonify({
        "success":  True,
        "ready":    ready,
        "botName":  str(bot.user) if ready else None,
        "clientId": str(bot.user.id) if ready else None,
        "guilds":   guilds,
    })


@flask_app.route("/api/setup-server", methods=["POST"])
def api_setup_server():
    if not _check_secret():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    data          = request.get_json(silent=True) or {}
    guild_id      = data.get("guildId")
    template      = data.get("template")
    invite_target = data.get("inviteTarget") or None
    if not guild_id or not template:
        return jsonify({"success": False, "error": "guildId and template are required"}), 400
    try:
        result = _run_coro(_setup_server(int(guild_id), template, invite_target))
    except Exception as exc:
        log.exception("setup-server failed")
        result = {"success": False, "error": str(exc)}
    return jsonify(result)


@flask_app.route("/api/transfer-ownership", methods=["POST"])
def api_transfer():
    if not _check_secret():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    data           = request.get_json(silent=True) or {}
    server_id      = data.get("serverId")
    target_user_id = data.get("targetUserId")
    if not server_id or not target_user_id:
        return jsonify({"success": False, "error": "serverId and targetUserId are required"}), 400
    try:
        result = _run_coro(_transfer_ownership(int(server_id), int(target_user_id)))
    except Exception as exc:
        log.exception("transfer-ownership failed")
        result = {"success": False, "error": str(exc)}
    return jsonify(result)


@flask_app.route("/api/fetch-template", methods=["GET"])
def api_fetch_template():
    code = request.args.get("code", "").strip()
    if not code:
        return jsonify({"success": False, "error": "No template code provided"}), 400
    try:
        r = req.get(
            f"https://discord.com/api/v10/guilds/templates/{code}",
            headers={"User-Agent": "ServerForge/1.0"},
            timeout=10,
        )
        if r.status_code == 404:
            return jsonify({"success": False, "error": "Template not found — check the URL and make sure it is public"})
        if r.status_code != 200:
            return jsonify({"success": False, "error": f"Discord API returned {r.status_code}"}), 500

        data = r.json()
        sd   = data.get("serialized_source_guild", {})

        cat_map = {}
        for ch in sd.get("channels", []):
            if ch.get("type") == 4:
                cat_map[ch["id"]] = {"name": ch["name"].upper(), "channels": []}

        no_cat = {"name": "GENERAL", "channels": []}
        for ch in sd.get("channels", []):
            if ch.get("type") == 4:
                continue
            entry  = {"name": ch["name"], "type": "voice" if ch.get("type") == 2 else "text"}
            parent = ch.get("parent_id")
            if parent and parent in cat_map:
                cat_map[parent]["channels"].append(entry)
            else:
                no_cat["channels"].append(entry)

        categories = list(cat_map.values())
        if no_cat["channels"]:
            categories.insert(0, no_cat)

        roles = []
        for role in sd.get("roles", []):
            if role.get("id") == 0:
                continue
            roles.append({"name": role["name"], "color": f"#{role.get('color', 5592405):06x}"})

        return jsonify({"success": True, "template": {
            "name":        data.get("name") or sd.get("name", "Imported Server"),
            "icon":        "🖥️",
            "description": data.get("description") or sd.get("description") or "",
            "categories":  categories,
            "roles":       roles,
        }})
    except Exception as exc:
        log.exception("fetch-template failed")
        return jsonify({"success": False, "error": str(exc)}), 500


# ── ENTRY POINT ───────────────────────────────────────────────────
# Railway runs:  gunicorn bot:flask_app
# The bot thread is started via the module-level code below so it
# launches whether Railway uses gunicorn or  python bot.py

def _start_bot():
    log.info("Starting Discord bot …")
    bot.run(BOT_TOKEN)

# Start the bot in a background thread when the module is imported
# (works for both  python bot.py  and  gunicorn bot:flask_app)
_bot_thread = threading.Thread(target=_start_bot, daemon=True)
_bot_thread.start()

if __name__ == "__main__":
    # Local fallback — Railway uses gunicorn instead
    flask_app.run(host="0.0.0.0", port=PORT, debug=False)