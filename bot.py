import os
import sys
import json
import asyncio
import threading
import traceback
from pathlib import Path
from flask import Flask
import discord

# ── Keep-alive (Flask on port 5000) ──────────────────────────
app = Flask(__name__)

@app.route("/")
def home():
    return "Bot is alive!"

def run_flask():
    import time
    from werkzeug.serving import make_server
    for _ in range(15):
        try:
            srv = make_server("0.0.0.0", 5000, app)
            print("[Flask] Running on port 5000")
            srv.serve_forever()
            return
        except OSError:
            time.sleep(2)

threading.Thread(target=run_flask, daemon=True).start()

# ── Config ────────────────────────────────────────────────────
CONFIG_PATH = Path("config.json")

def load_config() -> dict:
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH) as f:
            return json.load(f)
    return {
        "room_id": "",
        "stream_title": "Streaming",
        "stream_url": "",
        "custom_statuses": ["Hi", "My", "World"],
        "owner_id": ""
    }

def get_room_id() -> str:
    """ROOM_ID secret takes priority over config.json room_id."""
    return (
        os.environ.get("ROOM_ID", "").strip()
        or load_config().get("room_id", "").strip()
    )

def get_stream_url() -> str:
    """STREAM_URL secret takes priority over config.json stream_url.
    Must be a Twitch URL (https://twitch.tv/username) for the purple LIVE badge."""
    return (
        os.environ.get("STREAM_URL", "").strip()
        or load_config().get("stream_url", "").strip()
    )

def get_stream_title() -> str:
    return (
        os.environ.get("STREAM_TITLE", "").strip()
        or load_config().get("stream_title", "Streaming").strip()
    )

# ── Safe restart ──────────────────────────────────────────────
def safe_restart():
    try:
        import resource
        maxfd = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
        if maxfd == resource.RLIM_INFINITY:
            maxfd = 4096
    except Exception:
        maxfd = 4096
    os.closerange(3, maxfd)
    os.execv(sys.executable, [sys.executable] + sys.argv)

# ── Shared state ──────────────────────────────────────────────
# soundcloud_loop sets this when a track is detected.
# status_loop pauses while this is not None so the two don't fight.
sc_now_playing: dict | None = None

# ── Client ────────────────────────────────────────────────────
client = discord.Client()

@client.event
async def on_ready():
    print(f"[Bot] Online as {client.user} (ID: {client.user.id})")
    loop = asyncio.get_event_loop()
    loop.create_task(status_loop())
    loop.create_task(voice_loop())
    loop.create_task(soundcloud_loop())

# ─────────────────────────────────────────────────────────────
# NOTIFY OWNER — sends a DM to owner_id from config.json.
# ─────────────────────────────────────────────────────────────
async def notify_owner(message: str):
    try:
        cfg = load_config()
        owner_id = str(cfg.get("owner_id", "")).strip()
        if not owner_id:
            return
        user = await client.fetch_user(int(owner_id))
        dm = await user.create_dm()
        await dm.send(message)
        print(f"[Notify] DM sent to owner ({owner_id}).")
    except Exception as e:
        print(f"[Notify] Could not send DM: {e}")

# ─────────────────────────────────────────────────────────────
# STATUS LOOP — cycles Hi → My → World every 12 s.
# Also shows the Streaming badge when STREAM_URL is set.
# Completely yields to soundcloud_loop while music is playing.
# ─────────────────────────────────────────────────────────────
async def status_loop():
    await client.wait_until_ready()
    i = 0
    while not client.is_closed():
        try:
            if sc_now_playing is None:
                cfg = load_config()
                statuses = cfg.get("custom_statuses", ["Hi", "My", "World"])
                text = statuses[i % len(statuses)]
                stream_url   = get_stream_url()
                stream_title = get_stream_title()

                activities = []

                # Streaming activity — shows the purple LIVE badge.
                # Requires a real Twitch URL: https://twitch.tv/yourname
                # Set STREAM_URL in Replit Secrets (or stream_url in config.json).
                if stream_url:
                    activities.append(discord.Activity(
                        type=discord.ActivityType.streaming,
                        name=stream_title,
                        url=stream_url
                    ))

                # Custom status (Hi / My / World)
                activities.append(discord.CustomActivity(name=text))

                await client.change_presence(
                    status=discord.Status.online,
                    activities=activities
                )
                print(f"[Status] → {text}" + (f"  |  🔴 Streaming: {stream_title}" if stream_url else ""))
                i = (i + 1) % len(statuses)

        except Exception as e:
            print(f"[Status Loop] {e}")
        await asyncio.sleep(12)

# ─────────────────────────────────────────────────────────────
# SOUNDCLOUD PRESENCE LOOP
#
# Reads SC_OAUTH_TOKEN from Replit Secrets every cycle —
# updating the secret + restarting picks up a new token instantly.
#
# How to get your token:
#   1. Log into soundcloud.com in your browser.
#   2. Press F12 → Application → Cookies → soundcloud.com
#   3. Copy the cookie named "oauth_token" (starts with 2-AAAA…).
#   4. Replit Secrets → SC_OAUTH_TOKEN = <paste value> → Save.
#
# Discord Client ID for reference: 1515216796121043055
# (discord.py-self sets the Listening activity directly — no
#  pypresence / local Discord desktop app required.)
# ─────────────────────────────────────────────────────────────
async def soundcloud_loop():
    global sc_now_playing
    await client.wait_until_ready()

    import time as _time

    sc               = None
    last_oauth_token = None   # detect secret rotation → reconnect
    last_track_id    = None   # detect track change → update presence
    cached_assets    = None   # reuse proxied artwork while track is the same
    warned_no_token  = False
    expired_notified = False  # DM owner only once per failure episode

    POLL_INTERVAL  = 5         # seconds between API calls
    STOP_GRACE_SEC = 30        # seconds after track should have ended before clearing

    while not client.is_closed():
        try:
            oauth_token = os.environ.get("SC_OAUTH_TOKEN", "").strip()

            # ── No token configured ───────────────────────────
            if not oauth_token:
                if not warned_no_token:
                    print("[SoundCloud] SC_OAUTH_TOKEN not set — presence disabled.")
                    print("[SoundCloud] Add it to Replit Secrets to enable.")
                    warned_no_token = True
                await asyncio.sleep(POLL_INTERVAL)
                continue
            warned_no_token = False

            # ── Token rotated — rebuild client with new token ─
            if oauth_token != last_oauth_token:
                print("[SoundCloud] Token changed — reconnecting...")
                sc = None
                last_oauth_token = oauth_token
                last_track_id    = None
                cached_assets    = None

            if sc is None:
                from soundcloud import SoundCloud as _SC
                sc = _SC(auth_token=oauth_token)
                print("[SoundCloud] Connected.")

            # ── Fetch most-recently played track ──────────────
            history = sc.get_my_history(limit=1)
            item = next(iter(history), None)

            # Token worked — clear any expiry notification
            if expired_notified:
                expired_notified = False
                print("[SoundCloud] ✅ Token valid again — presence resumed.")
                await notify_owner(
                    "✅ **SoundCloud token is working again!**\n"
                    "Listening presence has resumed automatically."
                )

            # ── No history at all ─────────────────────────────
            if item is None:
                if sc_now_playing is not None:
                    print("[SoundCloud] ⏹  No history — clearing presence.")
                    sc_now_playing = None
                    last_track_id  = None
                    cached_assets  = None
                await asyncio.sleep(POLL_INTERVAL)
                continue

            # ── "Stopped" detection ───────────────────────────
            # SoundCloud history always keeps the last track even after
            # you stop. We detect a stop by checking whether the track's
            # play window (played_at → played_at + duration) has expired.
            #
            # played_at: Unix timestamp. Normalise to seconds regardless
            # of whether SC returns seconds or milliseconds.
            played_at_raw = item.played_at
            if played_at_raw > 1e11:          # milliseconds → convert
                played_at_s = played_at_raw / 1000.0
            else:                             # already seconds
                played_at_s = float(played_at_raw)

            duration_s   = getattr(item.track, "full_duration", 0) / 1000.0
            now_s        = _time.time()
            expected_end = played_at_s + duration_s

            if now_s > expected_end + STOP_GRACE_SEC:
                # Track ended and nothing new started — user has stopped
                if sc_now_playing is not None:
                    elapsed = int(now_s - expected_end)
                    print(f"[SoundCloud] ⏹  Stopped ({elapsed}s since track ended) — clearing presence.")
                    sc_now_playing = None
                    last_track_id  = None
                    cached_assets  = None
                await asyncio.sleep(POLL_INTERVAL)
                continue

            # ── Same track still playing — no update needed ───
            if item.track_id == last_track_id:
                await asyncio.sleep(POLL_INTERVAL)
                continue

            # ── New / changed track ───────────────────────────
            last_track_id = item.track_id
            track  = item.track
            title  = getattr(track, "title", "Unknown Track")
            artist = getattr(getattr(track, "user", None), "username", "Unknown Artist")
            sc_now_playing = {"title": title, "artist": artist}
            print(f"[SoundCloud] ♪  {artist} — {title}")

            # ── Proxy album artwork through Discord's media CDN ──
            # SoundCloud artwork_url is a 100px "-large" thumbnail; we
            # upgrade it to 500px before proxying. Discord rejects raw
            # external URLs in Rich Presence — proxy_external_application_assets
            # returns a Discord-hosted "mp:…" URL that always renders.
            # App ID 1515216796121043055 is the proxy namespace.
            cached_assets = None
            raw_art = getattr(track, "artwork_url", None)
            if raw_art:
                try:
                    art_url = raw_art.replace("-large.", "-t500x500.")
                    proxied = await client.proxy_external_application_assets(
                        1515216796121043055, art_url
                    )
                    if proxied:
                        cached_assets = discord.ActivityAssets(
                            large_image=proxied[0],
                            large_text=f"{artist} — {title}",
                        )
                        print(f"[SoundCloud] 🖼  Artwork proxied.")
                except Exception as art_err:
                    print(f"[SoundCloud] Artwork proxy failed: {art_err}")

            # ── Push updated presence ─────────────────────────
            # Step 1: wipe all current activities so Discord never
            # shows the old "Listening to" alongside the new one.
            await client.change_presence(
                status=discord.Status.online,
                activities=[]
            )

            # Step 2: set the new single Listening activity.
            activity_kwargs: dict = dict(
                type=discord.ActivityType.listening,
                name=f"{artist} — {title}",
            )
            if cached_assets:
                activity_kwargs["assets"] = cached_assets

            await client.change_presence(
                status=discord.Status.online,
                activities=[discord.Activity(**activity_kwargs)]
            )

        except Exception as e:
            err = str(e)
            is_401 = "401" in err or "nauthorized" in err

            if is_401:
                print("[SoundCloud] ❌ Token expired or rejected (401).")
                if not expired_notified:
                    expired_notified = True
                    sc_now_playing = None
                    await notify_owner(
                        "⚠️ **SoundCloud token has expired!**\n\n"
                        "Your Discord listening presence has been paused.\n\n"
                        "**To fix it:**\n"
                        "1. Go to soundcloud.com (stay logged in)\n"
                        "2. F12 → Application → Cookies → soundcloud.com\n"
                        "3. Copy the `oauth_token` cookie value\n"
                        "4. Update `SC_OAUTH_TOKEN` in Replit Secrets\n"
                        "5. Restart the bot — presence resumes automatically."
                    )
            else:
                print(f"[SoundCloud] Error: {e}")

            sc            = None
            sc_now_playing = None
            cached_assets  = None
            await asyncio.sleep(60)
            continue

        await asyncio.sleep(POLL_INTERVAL)

# ─────────────────────────────────────────────────────────────
# VOICE LOOP — joins and holds a voice channel.
# Reads from ROOM_ID secret first, then config.json room_id.
# Detects E2EE (code 4017) and stops retrying that channel.
# Tries immediately on startup, then polls every 30 s.
# ─────────────────────────────────────────────────────────────
async def voice_loop():
    await client.wait_until_ready()
    vc        = None
    e2ee_room = None   # channel ID that has E2EE — skip it

    first_run = True
    while not client.is_closed():
        if not first_run:
            await asyncio.sleep(30)
        first_run = False

        try:
            room_id = get_room_id()

            if not room_id:
                print("[Voice] No room_id configured. Set ROOM_ID in Secrets or room_id in config.json.")
                continue

            # Reset E2EE block when the channel is changed
            if room_id != e2ee_room:
                e2ee_room = None

            if room_id == e2ee_room:
                continue  # E2EE channel — not retrying

            # Already in the right channel
            if vc and vc.is_connected() and str(vc.channel.id) == room_id:
                continue

            # Disconnect from stale/wrong channel
            if vc and vc.is_connected():
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
                vc = None

            channel = client.get_channel(int(room_id))
            if not channel:
                # Channel not in cache yet — try fetching it
                try:
                    channel = await client.fetch_channel(int(room_id))
                except Exception:
                    pass
            if not channel:
                print(f"[Voice] Channel {room_id} not found — retrying in 30s.")
                continue

            print(f"[Voice] Connecting to: {channel.name} ({room_id})...")
            vc = await channel.connect(self_deaf=False, self_mute=False, reconnect=False)
            print(f"[Voice] ✅ Joined: {channel.name}")

        except discord.ConnectionClosed as e:
            code = getattr(e, "code", None) or 0
            if code == 4017 or "4017" in str(e):
                e2ee_room = get_room_id()
                print(f"[Voice] ❌ E2EE is enabled on channel {e2ee_room}.")
                print("[Voice]    Disable End-to-End Encryption on that channel")
                print("[Voice]    (or set ROOM_ID to a non-E2EE channel).")
            else:
                print(f"[Voice] Closed (code {code}) — retrying in 30s...")
            vc = None

        except Exception as e:
            print(f"[Voice] Error: {e} — retrying in 30s...")
            vc = None

# ── Runner ────────────────────────────────────────────────────
def run():
    import time
    token = os.environ.get("TOKEN", "").strip()
    if not token:
        print("[Fatal] TOKEN secret is not set.")
        time.sleep(10)
        safe_restart()
        return
    try:
        client.run(token)
    except discord.LoginFailure:
        print("[Error] Authentication failed — Discord rejected the token (401).")
    except Exception as e:
        print(f"[Error] {type(e).__name__}: {e}")
        traceback.print_exc()
    finally:
        try:
            loop = asyncio.get_event_loop()
            if not loop.is_closed():
                loop.close()
        except Exception:
            pass
    time.sleep(5)
    safe_restart()


run()
