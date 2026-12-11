import threading
import asyncio
import os
import time
from flask import Flask, jsonify, request, render_template
from flask_cors import CORS
from flask_socketio import SocketIO
import bot

# Hard cap: at most 1 refresh_message Discord API call at a time, and no more
# than 1 per 2 seconds globally.  This prevents old cached JS from rate-limiting
# Discord no matter how many concurrent requests come in.
_refresh_lock = threading.Lock()
_refresh_last  = 0.0
_REFRESH_MIN_INTERVAL = 2.0  # seconds between calls

app = Flask(__name__)
CORS(app)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")
bot.set_socketio(socketio)


@app.route("/")
def index():
    resp = app.make_response(render_template("index.html"))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.route("/api/messages")
def get_messages():
    channel_id = request.args.get("channel_id")
    return jsonify(bot.get_messages(channel_id=channel_id))


@app.route("/api/guilds")
def get_guilds():
    return jsonify(bot.get_guilds())


@app.route("/api/guilds/<guild_id>/members")
def get_guild_members(guild_id):
    try:
        offset = max(0, int(request.args.get("offset", "0")))
        limit = min(200, max(1, int(request.args.get("limit", "100"))))
    except ValueError:
        return jsonify({"error": "offset and limit must be integers"}), 400

    data = bot.get_guild_members(
        guild_id,
        query=request.args.get("q", "")[:100],
        offset=offset,
        limit=limit,
    )
    if data is None:
        return jsonify({"error": "Guild not found"}), 404
    return jsonify(data)


@app.route("/api/send", methods=["POST"])
def send_message():
    if request.content_type and "multipart" in request.content_type:
        channel_id  = request.form.get("channel_id")
        content     = request.form.get("content", "")
        file_obj    = request.files.get("file")
        file_bytes  = file_obj.read() if file_obj else None
        filename    = file_obj.filename if file_obj else None
    else:
        data        = request.json or {}
        channel_id  = data.get("channel_id")
        content     = data.get("content", "")
        file_bytes  = None
        filename    = None

    if request.content_type and "multipart" in request.content_type:
        reply_to_id = request.form.get("reply_to_id")
    else:
        reply_to_id = (request.json or {}).get("reply_to_id")

    if not channel_id:
        return jsonify({"error": "channel_id required"}), 400
    if not content and not file_bytes:
        return jsonify({"error": "content or file required"}), 400

    future = asyncio.run_coroutine_threadsafe(
        bot.send_message(channel_id, content, file_bytes=file_bytes, filename=filename,
                         reply_to_id=reply_to_id),
        bot.client.loop
    )
    try:
        future.result(timeout=30)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/member/<user_id>")
def get_member(user_id):
    data = bot.get_member_data(user_id, request.args.get("guild_id"))
    if data is None:
        return jsonify({"error": "Member not found"}), 404
    return jsonify(data)


@app.route("/api/bot")
def get_bot():
    return jsonify(bot.get_bot_user())


@app.route("/api/members")
def get_members():
    q = request.args.get("q", "")
    guild_id = request.args.get("guild_id")
    return jsonify(bot.get_members_matching(q, guild_id=guild_id))


@app.route("/api/delete", methods=["POST"])
def delete_msg():
    data = request.json or {}
    channel_id = data.get("channel_id")
    message_id = data.get("message_id")
    if not channel_id or not message_id:
        return jsonify({"error": "channel_id and message_id required"}), 400
    future = asyncio.run_coroutine_threadsafe(
        bot.delete_message(channel_id, message_id), bot.client.loop
    )
    try:
        future.result(timeout=10)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/edit", methods=["POST"])
def edit_msg():
    data = request.json or {}
    channel_id  = data.get("channel_id")
    message_id  = data.get("message_id")
    new_content = data.get("content", "")
    if not channel_id or not message_id or not new_content:
        return jsonify({"error": "channel_id, message_id and content required"}), 400
    future = asyncio.run_coroutine_threadsafe(
        bot.edit_message(channel_id, message_id, new_content), bot.client.loop
    )
    try:
        future.result(timeout=10)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/refresh_message")
def refresh_message():
    global _refresh_last
    msg_id     = request.args.get("msg_id")
    channel_id = request.args.get("channel_id")
    if not msg_id or not channel_id:
        return jsonify({"error": "msg_id and channel_id required"}), 400
    # Reject immediately if another refresh is in progress or called too recently
    acquired = _refresh_lock.acquire(blocking=False)
    if not acquired:
        return jsonify({"error": "rate limited"}), 429
    try:
        now = time.time()
        if now - _refresh_last < _REFRESH_MIN_INTERVAL:
            return jsonify({"error": "rate limited"}), 429
        _refresh_last = now
        future = asyncio.run_coroutine_threadsafe(
            bot.refresh_message_urls(channel_id, msg_id), bot.client.loop
        )
        entry = future.result(timeout=10)
        if entry is None:
            return jsonify({"error": "not found"}), 404
        return jsonify(entry)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        _refresh_lock.release()


@app.route("/api/voice/join", methods=["POST"])
def voice_join():
    data = request.json
    channel_id = data.get("channel_id")
    if not channel_id:
        return jsonify({"error": "channel_id required"}), 400
    future = asyncio.run_coroutine_threadsafe(
        bot.join_voice(channel_id),
        bot.client.loop
    )
    try:
        result = future.result(timeout=15)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/voice/leave", methods=["POST"])
def voice_leave():
    data = request.json
    guild_id = data.get("guild_id")
    if not guild_id:
        return jsonify({"error": "guild_id required"}), 400
    future = asyncio.run_coroutine_threadsafe(
        bot.leave_voice(guild_id),
        bot.client.loop
    )
    try:
        result = future.result(timeout=10)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/voice/status")
def voice_status():
    return jsonify(bot.get_voice_status())


@app.route("/api/voice/streams")
def voice_streams():
    return jsonify(bot.get_active_streams())


@app.route("/api/voice/watch", methods=["POST"])
def voice_watch():
    data = request.get_json() or {}
    guild_id = data.get("guild_id")
    user_id  = data.get("user_id")
    if not guild_id or not user_id:
        return jsonify({"error": "guild_id and user_id required"}), 400
    future = asyncio.run_coroutine_threadsafe(
        bot.watch_stream(guild_id, int(user_id)),
        bot.client.loop
    )
    try:
        result = future.result(timeout=10)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/voice/stop_watching", methods=["POST"])
def voice_stop_watching():
    data = request.get_json() or {}
    guild_id = data.get("guild_id", "")
    future = asyncio.run_coroutine_threadsafe(
        bot.stop_watching(guild_id),
        bot.client.loop
    )
    try:
        result = future.result(timeout=5)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/voice/start_stream", methods=["POST"])
def voice_start_stream():
    data = request.get_json() or {}
    guild_id = data.get("guild_id")
    source   = data.get("source")
    if not guild_id:
        return jsonify({"error": "guild_id required"}), 400
    future = asyncio.run_coroutine_threadsafe(
        bot.start_stream(guild_id, source),
        bot.client.loop
    )
    try:
        result = future.result(timeout=10)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/voice/stop_stream", methods=["POST"])
def voice_stop_stream():
    data = request.get_json() or {}
    guild_id = data.get("guild_id", "")
    future = asyncio.run_coroutine_threadsafe(
        bot.stop_stream(guild_id),
        bot.client.loop
    )
    try:
        result = future.result(timeout=5)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/voice/volume", methods=["POST"])
def voice_volume():
    data = request.get_json()
    user_id = data.get("user_id")
    volume = data.get("volume")
    if user_id is None or volume is None:
        return jsonify({"error": "user_id and volume required"}), 400
    bot.set_user_volume(int(user_id), float(volume))
    return jsonify({"ok": True})


def start_web():
    socketio.run(app, host="0.0.0.0", port=5000,
                 use_reloader=False, allow_unsafe_werkzeug=True)


if __name__ == "__main__":
    web_thread = threading.Thread(target=start_web, daemon=True)
    web_thread.start()
    bot.run_bot()
