"""
ServerForge — Discord Bot + Flask API
======================================
All data (users, templates, servers, custom bots) stored in data.json
on Railway's filesystem — shared across all dashboard users.

Environment variables (set in Railway):
    DISCORD_BOT_TOKEN   — required
    DASHBOARD_SECRET    — optional extra auth header check
    PORT                — set automatically by Railway
"""

import os, json, asyncio, threading, logging, secrets, hashlib, time
from pathlib import Path

import requests as req
from flask import Flask, request, jsonify
from flask_cors import CORS
import discord
from discord.ext import commands

# ── CONFIG ────────────────────────────────────────────────────────
BOT_TOKEN        = os.environ["DISCORD_BOT_TOKEN"]
DASHBOARD_SECRET = os.getenv("DASHBOARD_SECRET", "")
PORT             = int(os.getenv("PORT", 5000))
DATA_FILE        = Path(os.getenv("DATA_FILE", "data.json"))

# ── LOGGING ───────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("serverforge")

# ── DATA STORE ───────────────────────────────────────────────────
# Everything lives in data.json so it persists on Railway's disk
# and is shared across all users hitting the same deployment.

_data_lock = threading.Lock()

DEFAULT_DATA = {
    "users": [
        {
            "username": "admin",
            "passwordHash": hashlib.sha256("admin".encode()).hexdigest(),
            "role": "admin"
        }
    ],
    "templates": [
        {
            "id": "t1", "name": "Gaming Community", "icon": "🎮",
            "description": "A full gaming community setup",
            "categories": [
                {"name": "INFORMATION", "channels": [{"name": "rules", "type": "text"}, {"name": "announcements", "type": "text"}]},
                {"name": "GENERAL",     "channels": [{"name": "general", "type": "text"}, {"name": "memes", "type": "text"}]},
                {"name": "VOICE",       "channels": [{"name": "General VC", "type": "voice"}, {"name": "Gaming VC", "type": "voice"}]},
            ],
            "roles": [{"name": "Admin", "color": "#ed4245"}, {"name": "Member", "color": "#5865f2"}],
            "bots": []
        }
    ],
    "servers":    [],
    "customBots": [],
    "tokens":     {}   # token -> {username, role, expires}
}


def load_data() -> dict:
    with _data_lock:
        if not DATA_FILE.exists():
            save_data_unlocked(DEFAULT_DATA)
            return json.loads(json.dumps(DEFAULT_DATA))
        try:
            return json.loads(DATA_FILE.read_text())
        except Exception:
            return json.loads(json.dumps(DEFAULT_DATA))


def save_data_unlocked(data: dict):
    DATA_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def save_data(data: dict):
    with _data_lock:
        save_data_unlocked(data)


# ── AUTH HELPERS ─────────────────────────────────────────────────

def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode()).hexdigest()


def create_token(username: str, role: str) -> str:
    token = secrets.token_hex(32)
    data  = load_data()
    # Purge expired tokens
    now = time.time()
    data["tokens"] = {t: v for t, v in data.get("tokens", {}).items() if v["expires"] > now}
    data["tokens"][token] = {
        "username": username,
        "role":     role,
        "expires":  now + 60 * 60 * 24 * 7   # 7 days
    }
    save_data(data)
    return token


def validate_token(token: str) -> dict | None:
    """Returns {username, role} or None."""
    if not token:
        return None
    data = load_data()
    entry = data.get("tokens", {}).get(token)
    if not entry:
        return None
    if entry["expires"] < time.time():
        return None
    return {"username": entry["username"], "role": entry["role"]}


def get_request_user() -> dict | None:
    """Extract and validate Bearer token from current request."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return validate_token(auth[7:])
    return None


def require_auth(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_request_user()
        if not user:
            return jsonify({"success": False, "error": "Unauthorized — please log in"}), 401
        request.sf_user = user
        return f(*args, **kwargs)
    return decorated


def require_admin(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_request_user()
        if not user:
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        if user["role"] != "admin":
            return jsonify({"success": False, "error": "Admin access required"}), 403
        request.sf_user = user
        return f(*args, **kwargs)
    return decorated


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


BOT_CLIENT_IDS = {
    "carl-bot": "235148962103951360", "mee6": "159985870458322944",
    "dyno": "155149108183695360",     "statbot": "491769129318088714",
    "hydra": "775102338798084096",    "ticket-tool": "557628352828014614",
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

    name = template.get("name", guild.name)
    try:
        await guild.edit(name=name)
    except discord.Forbidden:
        return {"success": False, "error": "Bot needs Administrator permission in that server."}

    for ch in list(guild.channels):
        try: await ch.delete(reason="ServerForge setup")
        except Exception: pass
        await asyncio.sleep(0.2)

    for role in list(guild.roles):
        if role.is_default() or role.managed: continue
        try: await role.delete(reason="ServerForge setup")
        except Exception: pass
        await asyncio.sleep(0.2)

    for role_data in reversed(template.get("roles", [])):
        hex_col = role_data.get("color", "#5865f2").lstrip("#")
        perms   = discord.Permissions.all() if role_data.get("name","").lower() == "admin" else discord.Permissions.none()
        await guild.create_role(name=role_data["name"], color=discord.Color(int(hex_col,16)), permissions=perms)
        await asyncio.sleep(0.3)

    for cat in template.get("categories", []):
        cat_obj = await guild.create_category(name=cat.get("name","GENERAL"))
        await asyncio.sleep(0.3)
        for ch in cat.get("channels", []):
            if ch.get("type") == "voice":
                await guild.create_voice_channel(name=ch["name"], category=cat_obj)
            else:
                await guild.create_text_channel(name=ch["name"], category=cat_obj)
            await asyncio.sleep(0.25)

    invite_link   = None
    text_channels = [c for c in guild.channels if isinstance(c, discord.TextChannel)]
    if text_channels:
        inv         = await text_channels[0].create_invite(max_age=0, max_uses=0, unique=True)
        invite_link = inv.url

    if invite_target_id and invite_link:
        try:
            user = await bot.fetch_user(int(invite_target_id))
            await user.send(f"🎉 **Your server '{name}' is ready!**\n\n**Invite:** {invite_link}")
        except Exception as e:
            log.warning("Could not DM %s: %s", invite_target_id, e)

    bot_invites = []
    for bid in template.get("bots", []):
        cid = BOT_CLIENT_IDS.get(bid)
        if cid:
            bot_invites.append({"name": bid, "url": f"https://discord.com/api/oauth2/authorize?client_id={cid}&guild_id={guild.id}&scope=bot&permissions=8"})

    return {"success": True, "serverId": str(guild.id), "serverName": name, "inviteLink": invite_link, "botInvites": bot_invites}


async def _transfer_ownership(server_id: int, target_user_id: int) -> dict:
    guild = bot.get_guild(server_id)
    if not guild:
        return {"success": False, "error": "Server not found"}
    member = guild.get_member(target_user_id)
    if not member:
        try: member = await guild.fetch_member(target_user_id)
        except discord.NotFound:
            return {"success": False, "error": "That user is not in the server yet"}
    await guild.edit(owner=member)
    try: await member.send(f"👑 You are now the owner of '{guild.name}' via ServerForge.")
    except Exception: pass
    return {"success": True}


def _run_coro(coro):
    if _bot_loop is None:
        return {"success": False, "error": "Bot not ready yet"}
    return asyncio.run_coroutine_threadsafe(coro, _bot_loop).result(timeout=120)


# ── FLASK ─────────────────────────────────────────────────────────
flask_app = Flask(__name__)
CORS(flask_app, resources={r"/api/*": {"origins": "*"}})


# ── AUTH ROUTES ───────────────────────────────────────────────────

@flask_app.route("/api/auth/login", methods=["POST"])
def api_login():
    body     = request.get_json(silent=True) or {}
    username = body.get("username", "").strip()
    password = body.get("password", "")
    if not username or not password:
        return jsonify({"success": False, "error": "Username and password required"}), 400
    data = load_data()
    user = next((u for u in data["users"] if u["username"] == username), None)
    if not user or user["passwordHash"] != hash_password(password):
        return jsonify({"success": False, "error": "Incorrect username or password"}), 401
    token = create_token(username, user["role"])
    return jsonify({"success": True, "token": token, "username": username, "role": user["role"]})


@flask_app.route("/api/auth/logout", methods=["POST"])
def api_logout():
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:]
        data  = load_data()
        data["tokens"].pop(token, None)
        save_data(data)
    return jsonify({"success": True})


# ── STATUS ────────────────────────────────────────────────────────

@flask_app.route("/api/status", methods=["GET"])
def api_status():
    ready  = bot.is_ready()
    guilds = [{"id": str(g.id), "name": g.name} for g in bot.guilds] if ready else []
    return jsonify({"success": True, "ready": ready, "botName": str(bot.user) if ready else None,
                    "clientId": str(bot.user.id) if ready else None, "guilds": guilds})


# ── USERS ────────────────────────────────────────────────────────

@flask_app.route("/api/users", methods=["GET"])
@require_admin
def api_list_users():
    data  = load_data()
    users = [{"username": u["username"], "role": u["role"]} for u in data["users"]]
    return jsonify({"success": True, "users": users})


@flask_app.route("/api/users", methods=["POST"])
@require_admin
def api_create_user():
    body     = request.get_json(silent=True) or {}
    username = body.get("username", "").strip()
    password = body.get("password", "")
    role     = body.get("role", "viewer")
    if not username or not password:
        return jsonify({"success": False, "error": "Username and password required"}), 400
    if role not in ("admin", "viewer"):
        return jsonify({"success": False, "error": "Role must be admin or viewer"}), 400
    data = load_data()
    if any(u["username"] == username for u in data["users"]):
        return jsonify({"success": False, "error": "Username already exists"}), 409
    data["users"].append({"username": username, "passwordHash": hash_password(password), "role": role})
    save_data(data)
    return jsonify({"success": True})


@flask_app.route("/api/users/<username>", methods=["DELETE"])
@require_admin
def api_delete_user(username):
    if username == request.sf_user["username"]:
        return jsonify({"success": False, "error": "Cannot delete your own account"}), 400
    data = load_data()
    before = len(data["users"])
    data["users"] = [u for u in data["users"] if u["username"] != username]
    if len(data["users"]) == before:
        return jsonify({"success": False, "error": "User not found"}), 404
    # Invalidate their tokens
    data["tokens"] = {t: v for t, v in data.get("tokens", {}).items() if v["username"] != username}
    save_data(data)
    return jsonify({"success": True})


@flask_app.route("/api/users/change-password", methods=["POST"])
@require_auth
def api_change_password():
    body     = request.get_json(silent=True) or {}
    new_pw   = body.get("newPassword", "")
    if not new_pw:
        return jsonify({"success": False, "error": "New password required"}), 400
    data     = load_data()
    username = request.sf_user["username"]
    user     = next((u for u in data["users"] if u["username"] == username), None)
    if not user:
        return jsonify({"success": False, "error": "User not found"}), 404
    user["passwordHash"] = hash_password(new_pw)
    save_data(data)
    return jsonify({"success": True})


# ── TEMPLATES ────────────────────────────────────────────────────

@flask_app.route("/api/templates", methods=["GET"])
@require_auth
def api_get_templates():
    return jsonify({"success": True, "templates": load_data()["templates"]})


@flask_app.route("/api/templates", methods=["POST"])
@require_auth
def api_save_template():
    tmpl = request.get_json(silent=True) or {}
    if not tmpl.get("id") or not tmpl.get("name"):
        return jsonify({"success": False, "error": "Template must have id and name"}), 400
    data = load_data()
    idx  = next((i for i, t in enumerate(data["templates"]) if t["id"] == tmpl["id"]), None)
    if idx is not None:
        data["templates"][idx] = tmpl
    else:
        data["templates"].append(tmpl)
    save_data(data)
    return jsonify({"success": True})


@flask_app.route("/api/templates/<tid>", methods=["DELETE"])
@require_auth
def api_delete_template(tid):
    data = load_data()
    data["templates"] = [t for t in data["templates"] if t["id"] != tid]
    save_data(data)
    return jsonify({"success": True})


# ── SERVERS ───────────────────────────────────────────────────────

@flask_app.route("/api/servers", methods=["GET"])
@require_auth
def api_get_servers():
    return jsonify({"success": True, "servers": load_data()["servers"]})


@flask_app.route("/api/servers", methods=["POST"])
@require_auth
def api_save_server():
    server = request.get_json(silent=True) or {}
    if not server.get("id"):
        return jsonify({"success": False, "error": "Server must have id"}), 400
    data = load_data()
    idx  = next((i for i, s in enumerate(data["servers"]) if s["id"] == server["id"]), None)
    if idx is not None:
        data["servers"][idx] = server
    else:
        data["servers"].append(server)
    save_data(data)
    return jsonify({"success": True})


@flask_app.route("/api/servers/<sid>", methods=["DELETE"])
@require_auth
def api_delete_server(sid):
    data = load_data()
    data["servers"] = [s for s in data["servers"] if s["id"] != sid]
    save_data(data)
    return jsonify({"success": True})


# ── CUSTOM BOTS ───────────────────────────────────────────────────

@flask_app.route("/api/custom-bots", methods=["GET"])
@require_auth
def api_get_custom_bots():
    return jsonify({"success": True, "bots": load_data().get("customBots", [])})


@flask_app.route("/api/custom-bots", methods=["POST"])
@require_auth
def api_save_custom_bot():
    b = request.get_json(silent=True) or {}
    if not b.get("id") or not b.get("name") or not b.get("clientId"):
        return jsonify({"success": False, "error": "id, name, clientId required"}), 400
    data = load_data()
    if "customBots" not in data:
        data["customBots"] = []
    if not any(x["id"] == b["id"] for x in data["customBots"]):
        data["customBots"].append(b)
        save_data(data)
    return jsonify({"success": True})


# ── DISCORD ACTIONS ───────────────────────────────────────────────

@flask_app.route("/api/setup-server", methods=["POST"])
@require_auth
def api_setup_server():
    body          = request.get_json(silent=True) or {}
    guild_id      = body.get("guildId")
    template      = body.get("template")
    invite_target = body.get("inviteTarget") or None
    if not guild_id or not template:
        return jsonify({"success": False, "error": "guildId and template required"}), 400
    try:
        result = _run_coro(_setup_server(int(guild_id), template, invite_target))
    except Exception as e:
        log.exception("setup-server failed")
        result = {"success": False, "error": str(e)}
    if result.get("success"):
        # Persist the new server record
        data   = load_data()
        record = {
            "id":         "s" + secrets.token_hex(4),
            "name":       result["serverName"],
            "icon":       template.get("icon", "🖥️"),
            "serverId":   result["serverId"],
            "inviteLink": result["inviteLink"],
            "status":     "active",
            "createdAt":  time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "templateId": template.get("id"),
        }
        data["servers"].append(record)
        save_data(data)
        result["serverRecord"] = record
    return jsonify(result)


@flask_app.route("/api/transfer-ownership", methods=["POST"])
@require_auth
def api_transfer():
    body           = request.get_json(silent=True) or {}
    server_id      = body.get("serverId")
    target_user_id = body.get("targetUserId")
    if not server_id or not target_user_id:
        return jsonify({"success": False, "error": "serverId and targetUserId required"}), 400
    try:
        result = _run_coro(_transfer_ownership(int(server_id), int(target_user_id)))
    except Exception as e:
        result = {"success": False, "error": str(e)}
    if result.get("success"):
        data = load_data()
        for s in data["servers"]:
            if s.get("serverId") == server_id:
                s["status"] = "transferred"
        save_data(data)
    return jsonify(result)


@flask_app.route("/api/fetch-template", methods=["GET"])
@require_auth
def api_fetch_template():
    code = request.args.get("code", "").strip()
    if not code:
        return jsonify({"success": False, "error": "No template code"}), 400
    try:
        r = req.get(f"https://discord.com/api/v10/guilds/templates/{code}",
                    headers={"User-Agent": "ServerForge/1.0"}, timeout=10)
        if r.status_code == 404:
            return jsonify({"success": False, "error": "Template not found"})
        if r.status_code != 200:
            return jsonify({"success": False, "error": f"Discord returned {r.status_code}"}), 500
        data = r.json()
        sd   = data.get("serialized_source_guild", {})
        cat_map, no_cat = {}, {"name": "GENERAL", "channels": []}
        for ch in sd.get("channels", []):
            if ch.get("type") == 4:
                cat_map[ch["id"]] = {"name": ch["name"].upper(), "channels": []}
        for ch in sd.get("channels", []):
            if ch.get("type") == 4: continue
            entry  = {"name": ch["name"], "type": "voice" if ch.get("type") == 2 else "text"}
            parent = ch.get("parent_id")
            (cat_map[parent]["channels"] if parent in cat_map else no_cat["channels"]).append(entry)
        categories = list(cat_map.values())
        if no_cat["channels"]: categories.insert(0, no_cat)
        roles = [{"name": r["name"], "color": f"#{r.get('color',5592405):06x}"}
                 for r in sd.get("roles", []) if r.get("id") != 0]
        return jsonify({"success": True, "template": {
            "name": data.get("name") or sd.get("name","Imported"),
            "icon": "🖥️", "description": data.get("description") or "",
            "categories": categories, "roles": roles,
        }})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ── STARTUP ───────────────────────────────────────────────────────

def _start_bot():
    log.info("Starting Discord bot…")
    bot.run(BOT_TOKEN)

threading.Thread(target=_start_bot, daemon=True).start()

if __name__ == "__main__":
    flask_app.run(host="0.0.0.0", port=PORT, debug=False)
