import discord
import asyncio
import os
import re
import array as _array
import collections as _collections
import subprocess
import threading as _threading
import base64 as _base64
import db
from discord.ext import voice_recv
try:
    import davey as _davey
    _DAVE_AUDIO = _davey.MediaType.audio
    _DAVE_VIDEO = _davey.MediaType.video
except ImportError:
    _davey = None
    _DAVE_AUDIO = None
    _DAVE_VIDEO = None

# libopus is present but ctypes.util.find_library can't locate it on NixOS;
# query the nix store DB to find the absolute path, then load it explicitly.
def _find_and_load_opus():
    import ctypes, ctypes.util, glob as _glob, sqlite3 as _sqlite3, os as _os

    if discord.opus.is_loaded():
        return

    # 1. Standard ctypes discovery (works on most non-NixOS systems)
    std = ctypes.util.find_library("opus")
    if std:
        try:
            discord.opus.load_opus(std)
            print(f"Opus loaded (ctypes): {std}")
            return
        except Exception:
            pass

    # 2. Common bare names
    for name in ("libopus.so.0", "libopus.so"):
        try:
            discord.opus.load_opus(name)
            print(f"Opus loaded (bare): {name}")
            return
        except Exception:
            pass

    # 3. Query nix store SQLite DB for the store path
    # NixOS store paths: /nix/store/<hash>-libopus-<ver>/lib/libopus.so.0
    nix_db = "/nix/var/nix/db/db.sqlite"
    if _os.path.exists(nix_db):
        try:
            conn = _sqlite3.connect(f"file:{nix_db}?mode=ro", uri=True, timeout=5)
            cur = conn.execute(
                "SELECT path FROM ValidPaths WHERE path LIKE '%-libopus-%' "
                "AND path NOT LIKE '%.drv' AND path NOT LIKE '%.tar%'"
            )
            rows = [r[0] for r in cur.fetchall()]
            conn.close()
            for store_path in rows:
                for so in ("libopus.so.0", "libopus.so"):
                    full = _os.path.join(store_path, "lib", so)
                    if _os.path.exists(full):
                        try:
                            discord.opus.load_opus(full)
                            print(f"Opus loaded (nix db): {full}")
                            return
                        except Exception:
                            pass
        except Exception as e:
            print(f"[opus] nix db lookup failed: {e}")

    # 4. Known nix store path (fallback if DB is unavailable)
    _KNOWN_NIX_OPUS = "/nix/store/0py9xncsn0s6vqxhvqblvhs2cqbb30s8-libopus-1.5.2/lib/libopus.so.0"
    if _os.path.exists(_KNOWN_NIX_OPUS):
        try:
            discord.opus.load_opus(_KNOWN_NIX_OPUS)
            print(f"Opus loaded (known path): {_KNOWN_NIX_OPUS}")
            return
        except Exception as e:
            print(f"[opus] known path failed: {e}")

    print("Warning: could not load opus — voice receive will not work")

_find_and_load_opus()

intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
intents.messages = True
intents.voice_states = True
intents.members = True  # Privileged — enable "Server Members Intent" in Discord Developer Portal

client = discord.Client(intents=intents)

db.init_db()

_socketio = None
_voice_connections = {}  # guild_id (str) -> VoiceRecvClient
_user_volumes = {}        # user_id (int) -> float volume (0.0–2.0, default 1.0)

# Load saved volumes from DB immediately so they survive restarts
_user_volumes.update(db.load_volumes())

# ── Video / Stream state ───────────────────────────────────────────────────
_video_ssrcs: dict = {}       # video_ssrc (int) → user_id (int)
_active_streams: dict = {}    # user_id (int) → stream info dict
_watching_ssrc = None         # int: SSRC we're decoding video from
_video_ffmpeg = None          # ffmpeg H.264→JPEG subprocess
_video_ffmpeg_lock = _threading.Lock()
_h264_assembler = None        # H264RtpAssembler instance, set when watching


def set_socketio(sio):
    global _socketio
    _socketio = sio


def set_user_volume(user_id: int, volume: float):
    """Set per-user volume multiplier. 1.0 = normal, 0.0 = mute, 2.0 = double."""
    vol = max(0.0, min(2.0, volume))
    _user_volumes[user_id] = vol
    db.save_volume(user_id, vol)  # persist across restarts


def _scale_pcm(pcm: bytes, volume: float) -> bytes:
    """Scale int16 little-endian stereo PCM by volume factor."""
    arr = _array.array('h', pcm)
    return _array.array('h', (
        max(-32768, min(32767, int(s * volume))) for s in arr
    )).tobytes()


# ── Server-side audio mixer ─────────────────────────────────────────────────
# Instead of emitting one Socket.IO event per user per 20ms frame (which
# causes overlapping/choppy playback with multiple speakers), we collect PCM
# from every active speaker and mix it into a single frame emitted once per tick.

_PCM_FRAME_BYTES = 3840              # 48 kHz × 20 ms × 2 ch × 2 bytes
_pcm_queues: dict = {}              # ssrc → deque[bytes], max 4 frames
_pcm_lock = _threading.Lock()
_mixer_started = False


def _start_mixer():
    global _mixer_started
    if _mixer_started:
        return
    _mixer_started = True
    t = _threading.Thread(target=_mixer_loop, daemon=True, name="audio-mixer")
    t.start()
    print("[mixer] Audio mixer thread started")


def _mixer_loop():
    import time
    interval = 0.020          # 20 ms tick
    next_tick = time.monotonic() + interval
    while True:
        wait = next_tick - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        next_tick += interval

        if not _socketio:
            continue

        # Collect one buffered frame from each speaking user
        frames = []
        with _pcm_lock:
            for ssrc, q in list(_pcm_queues.items()):
                if q:
                    frames.append(q.popleft())

        if not frames:
            continue

        # Mix: if only one speaker, skip mixing overhead
        if len(frames) == 1:
            mixed = frames[0]
        else:
            arrs = [_array.array('h', f) for f in frames]
            n = min(len(a) for a in arrs)
            mixed = _array.array('h', (
                max(-32768, min(32767, sum(a[i] for a in arrs)))
                for i in range(n)
            )).tobytes()

        _socketio.emit("audio", mixed)


class H264RtpAssembler:
    """Reassembles H.264 NAL units from fragmented RTP payloads (RFC 6184)."""

    def __init__(self):
        self._fua_buf = {}   # ssrc → bytearray

    def feed(self, ssrc: int, payload: bytes):
        if len(payload) < 1:
            return None
        nalu_type = payload[0] & 0x1F

        if 1 <= nalu_type <= 23:              # single NALU
            return b'\x00\x00\x00\x01' + bytes(payload)

        if nalu_type == 24:                   # STAP-A: multiple NALUs per packet
            result = bytearray()
            i = 1
            while i + 2 <= len(payload):
                size = (payload[i] << 8) | payload[i + 1]
                i += 2
                if i + size > len(payload):
                    break
                result += b'\x00\x00\x00\x01' + payload[i:i + size]
                i += size
            return bytes(result) if result else None

        if nalu_type == 28:                   # FU-A: fragmented NALU
            if len(payload) < 2:
                return None
            fu_hdr = payload[1]
            start  = bool(fu_hdr & 0x80)
            end    = bool(fu_hdr & 0x40)
            inner  = fu_hdr & 0x1F
            if start:
                nalu_hdr = (payload[0] & 0xE0) | inner
                self._fua_buf[ssrc] = bytearray([nalu_hdr]) + bytearray(payload[2:])
            elif ssrc in self._fua_buf:
                self._fua_buf[ssrc] += payload[2:]
            else:
                return None   # missed start packet
            if end and ssrc in self._fua_buf:
                nalu = bytes(self._fua_buf.pop(ssrc, b''))
                return b'\x00\x00\x00\x01' + nalu
        return None


class RobustSink(voice_recv.AudioSink):
    """
    Full receive pipeline: transport decrypt (library) → DAVE E2E decrypt
    (davey) → per-user Opus decode (discord.opus.Decoder) → PCM to browser.

    Packet-level errors are swallowed so a single bad packet never kills the
    audio thread.
    """

    def __init__(self):
        super().__init__()
        self._decoders = {}  # ssrc -> discord.opus.Decoder

    def wants_opus(self):
        return True  # we handle Opus decoding ourselves

    def _dave_decrypt(self, user, ssrc, opus_bytes: bytes) -> bytes:
        """Apply DAVE E2E decryption if the session is active; return opus_bytes unchanged otherwise."""
        vc = self.voice_client
        conn = getattr(vc, '_connection', None) if vc else None
        dave = getattr(conn, 'dave_session', None) if conn else None

        if dave is None:
            return opus_bytes

        # Resolve user ID needed for both can_passthrough and decrypt
        uid = getattr(user, 'id', None)
        if uid is None and vc is not None:
            uid = vc._get_id_from_ssrc(ssrc)
        if uid is None:
            return opus_bytes  # can't identify user, skip decryption

        try:
            is_ready = dave.ready
        except Exception:
            return opus_bytes

        # can_passthrough(user_id) → True means no DAVE encryption for this user
        try:
            passthrough = dave.can_passthrough(uid)
        except Exception as e:
            print(f"[DAVE] can_passthrough({uid}) raised: {e}", flush=True)
            passthrough = True


        if passthrough:
            return opus_bytes  # plain transport-encrypted Opus, no extra layer

        if not is_ready:
            raise ValueError("DAVE session not ready — dropping packet")

        try:
            return dave.decrypt(uid, _DAVE_AUDIO, opus_bytes)
        except Exception as e:
            print(f"[DAVE] decrypt failed uid={uid}: {e}", flush=True)
            raise

    def _dave_decrypt_video(self, ssrc: int, payload: bytes) -> bytes:
        """DAVE E2E decrypt for a video SSRC using the currently-watched user's ID."""
        if _DAVE_VIDEO is None:
            return payload  # davey not installed

        vc = self.voice_client
        conn = getattr(vc, '_connection', None) if vc else None
        dave = getattr(conn, 'dave_session', None) if conn else None
        if dave is None:
            return payload  # no DAVE session → transport-only encryption already stripped

        # Video SSRCs are not in voice_recv's ssrc→uid map, so we use the
        # uid of the stream we're watching.
        watching_uid = _active_streams.get('_watching_uid')
        if watching_uid is None:
            return payload

        uid = int(watching_uid)

        try:
            is_ready = dave.ready
        except Exception:
            return payload

        try:
            passthrough = dave.can_passthrough(uid)
        except Exception:
            passthrough = True

        if passthrough:
            print(f"[DAVE-video] passthrough for uid={uid}", flush=True)
            return payload

        if not is_ready:
            return payload  # session not ready yet — drop silently

        try:
            decrypted = dave.decrypt(uid, _DAVE_VIDEO, payload)
            return decrypted
        except Exception as e:
            # Log once per SSRC, not every packet
            if ssrc not in getattr(self, '_dave_video_errors', set()):
                if not hasattr(self, '_dave_video_errors'):
                    self._dave_video_errors = set()
                self._dave_video_errors.add(ssrc)
                print(f"[DAVE-video] decrypt failed ssrc={ssrc} uid={uid}: {e}", flush=True)
            return payload  # return undecrypted rather than dropping

    def write(self, user, data):
        try:
            raw = data.opus          # raw decrypted RTP payload (Opus or video)
            if not raw or len(raw) < 2:
                return
            ssrc = getattr(data.packet, 'ssrc', 0)

            # ── Video SSRC routing — only route explicitly-known video SSRCs ──
            # We only use SSRCs registered via op=12 (on_voice_member_video) or
            # latched during watch_stream(). Guessing by PT is unsafe because
            # silence/RTX/comfort-noise packets can corrupt the audio SSRC table.
            if ssrc in _video_ssrcs:
                # Route to H.264 decoder only when we are actively watching
                if _h264_assembler is not None and _active_streams.get('_watching_uid') is not None:
                    if _watching_ssrc is None or _watching_ssrc == ssrc:
                        video_payload = self._dave_decrypt_video(ssrc, raw)
                        _handle_video_rtp(ssrc, video_payload)
                return

            # ── Audio path ───────────────────────────────────────────────────
            # DAVE E2E decryption (no-op if session not active / passthrough)
            try:
                raw = self._dave_decrypt(user, ssrc, raw)
            except Exception:
                return  # can't decrypt → drop packet

            # Per-user Opus decode
            if ssrc not in self._decoders:
                self._decoders[ssrc] = discord.opus.Decoder()
            try:
                pcm = self._decoders[ssrc].decode(raw, fec=False)
            except Exception:
                self._decoders[ssrc] = discord.opus.Decoder()
                return

            if pcm:
                uid = getattr(user, 'id', None)
                vol = _user_volumes.get(uid, 1.0) if uid is not None else 1.0
                if abs(vol - 1.0) > 0.01:
                    pcm = _scale_pcm(pcm, vol)
                # Push into the per-user mixer queue (max 4 frames = 80ms buffer)
                with _pcm_lock:
                    if ssrc not in _pcm_queues:
                        _pcm_queues[ssrc] = _collections.deque(maxlen=4)
                    _pcm_queues[ssrc].append(pcm)
        except Exception:
            pass  # never crash the audio thread

    def cleanup(self):
        self._decoders.clear()


# ── Video pipeline ─────────────────────────────────────────────────────────

_video_rtp_count  = 0   # total RTP packets sent to assembler
_video_nalu_count = 0   # total NALUs the assembler emitted

def _handle_video_rtp(ssrc: int, payload: bytes):
    """Reassemble H.264 NAL unit from RTP payload and feed to ffmpeg decoder."""
    global _video_rtp_count, _video_nalu_count
    _video_rtp_count += 1
    if _video_rtp_count <= 5 or _video_rtp_count % 100 == 0:
        nalu_type = payload[0] & 0x1F if payload else -1
        print(f"[video] rtp#{_video_rtp_count} ssrc={ssrc} len={len(payload)} nalu_type={nalu_type}", flush=True)

    nalu = _h264_assembler.feed(ssrc, payload)
    if not nalu:
        return
    _video_nalu_count += 1
    if _video_nalu_count <= 5 or _video_nalu_count % 20 == 0:
        print(f"[video] NALU #{_video_nalu_count} len={len(nalu)} bytes → ffmpeg", flush=True)

    with _video_ffmpeg_lock:
        proc = _video_ffmpeg
    if proc and proc.stdin:
        try:
            proc.stdin.write(nalu)
            proc.stdin.flush()
        except Exception as e:
            print(f"[video] ffmpeg stdin write error: {e}", flush=True)


def _start_video_decode():
    """Launch an ffmpeg subprocess that reads raw H.264 Annex-B and writes JPEG frames."""
    global _video_ffmpeg, _h264_assembler
    _stop_video_decode_proc()
    _h264_assembler = H264RtpAssembler()
    with _video_ffmpeg_lock:
        try:
            proc = subprocess.Popen(
                [
                    'ffmpeg', '-hide_banner', '-loglevel', 'warning',
                    '-fflags', 'nobuffer',
                    '-flags', 'low_delay',
                    '-f', 'h264',
                    '-i', 'pipe:0',
                    '-f', 'image2pipe',
                    '-vcodec', 'mjpeg',
                    '-vf', 'fps=10,scale=854:-2',
                    '-q:v', '4',
                    '-flush_packets', '1',
                    'pipe:1',
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            _video_ffmpeg = proc
        except Exception as e:
            print(f"[video] ffmpeg start failed: {e}", flush=True)
            return

    def _ffmpeg_stderr_reader(p):
        for line in p.stderr:
            print(f"[ffmpeg] {line.decode(errors='replace').rstrip()}", flush=True)

    _threading.Thread(target=_video_frame_reader, daemon=True,
                      name='video-frame-reader').start()
    _threading.Thread(target=_ffmpeg_stderr_reader, args=(proc,), daemon=True,
                      name='ffmpeg-stderr').start()


def _stop_video_decode_proc():
    """Kill the ffmpeg decode process and clear the assembler, but keep _watching_ssrc."""
    global _video_ffmpeg, _h264_assembler
    _h264_assembler = None
    with _video_ffmpeg_lock:
        proc = _video_ffmpeg
        _video_ffmpeg = None
    if proc:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass


def _stop_video_decode():
    """Stop watching: clear SSRC tracking and kill ffmpeg."""
    global _watching_ssrc
    _watching_ssrc = None
    _stop_video_decode_proc()


def _video_frame_reader():
    """Daemon thread: reads JPEG frames from ffmpeg stdout and emits via Socket.IO."""
    with _video_ffmpeg_lock:
        proc = _video_ffmpeg
    if not proc:
        return
    buf = bytearray()
    while True:
        try:
            chunk = proc.stdout.read(8192)
        except Exception:
            break
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            soi = buf.find(b'\xff\xd8')
            if soi < 0:
                buf = bytearray()
                break
            eoi = buf.find(b'\xff\xd9', soi + 2)
            if eoi < 0:
                buf = buf[soi:]
                break
            frame = bytes(buf[soi:eoi + 2])
            buf = buf[eoi + 2:]
            print(f"[video] Emitting JPEG frame {len(frame)} bytes", flush=True)
            if _socketio:
                try:
                    _socketio.emit('video_frame', {
                        'data': _base64.b64encode(frame).decode()
                    })
                except Exception as e:
                    print(f"[video] socketio emit error: {e}", flush=True)


# ── Stream-facing public helpers ───────────────────────────────────────────

def get_active_streams() -> list:
    """Return serialisable list of active video streams across all voice connections.

    Uses discord.py's live VoiceState (self_stream / self_video) as the source
    of truth — bots receive voice state updates but NOT op=12 VIDEO events.
    """
    result = []
    watching_uid = _active_streams.get('_watching_uid')

    for gid, vc in _voice_connections.items():
        for member in vc.channel.members:
            if member.id == client.user.id:
                continue  # skip the bot itself
            vs = member.voice
            if vs is None:
                continue
            if not (vs.self_stream or vs.self_video):
                continue
            stream_type = 'SCREEN' if vs.self_stream else 'CAM'
            result.append({
                'user_id':   str(member.id),
                'name':      member.display_name,
                'avatar':    str(member.display_avatar.url),
                'guild_id':  gid,
                'streams':   [{'type': stream_type, 'active': True, 'width': 0, 'height': 0}],
                'video_ssrc': _video_ssrcs.get(member.id, 0),
                'audio_ssrc': 0,
                'watching':  str(member.id) == str(watching_uid),
            })
    return result


async def watch_stream(guild_id: str, user_id: int):
    """Start watching a user's video stream in the given guild's voice channel."""
    global _watching_ssrc
    vc = _voice_connections.get(guild_id)
    if not vc:
        raise ValueError("Not in a voice channel in that guild")

    # Verify the member is actually streaming via discord.py voice state
    member = vc.guild.get_member(int(user_id))
    if not member or not member.voice or not (member.voice.self_stream or member.voice.self_video):
        raise ValueError("That user is not currently streaming")

    # Record who we're watching (for UI indicator)
    _active_streams['_watching_uid'] = user_id

    # Tell Discord to route video packets to us; this may trigger op=12 with SSRC
    try:
        await vc._connection.ws.send_as_json({'op': 15, 'd': {'any': 100}})
        print(f"[stream] Sent MEDIA_SINK_WANTS to watch uid={user_id}")
    except Exception as e:
        print(f"[stream] MEDIA_SINK_WANTS failed: {e}")

    # Only use a real video SSRC (from op=12).  DO NOT fall back to the audio
    # SSRC — it's a different SSRC entirely and will never carry H.264 data.
    # If _video_ssrcs is empty, write() will auto-detect the video SSRC by
    # checking RTP payload type (PT != 111 → not Opus → video).
    ssrc = _video_ssrcs.get(int(user_id))
    if ssrc:
        _watching_ssrc = ssrc
    else:
        _watching_ssrc = None   # let write() latch on first non-Opus packet

    _start_video_decode()
    return {'ok': True, 'ssrc': ssrc, 'user_id': user_id}


async def stop_watching(guild_id: str):
    """Stop watching the current video stream."""
    _stop_video_decode()
    _active_streams.pop('_watching_uid', None)
    return {'ok': True}


async def start_stream(guild_id: str, source: str = None):
    """
    Attempt Go Live streaming in the guild's voice channel.
    Note: Discord does not support Go Live for bot accounts.
    """
    return {
        'ok': False,
        'error': 'Go Live streaming is not available for bot accounts on Discord.'
    }


async def stop_stream(guild_id: str):
    return {'ok': True}


_CDN_HOSTS = ("cdn.discordapp.com", "media.discordapp.net", "media.discordapp.com")

def _is_cdn(url: str) -> bool:
    """Return True if the URL is a Discord CDN link (signed, expires)."""
    try:
        from urllib.parse import urlparse
        return urlparse(url).hostname in _CDN_HOSTS
    except Exception:
        return False


def _build_entry(message):
    images = []
    videos = []
    rich_embeds = []

    # ── Attachments — uploaded images/gifs/videos ──────────────────────
    # These CDN URLs carry signed expiry tokens and will eventually 404;
    # the frontend's onImgError handler calls /api/refresh_message to
    # re-fetch the message and get fresh URLs when that happens.
    _IMG_EXTS = ('.png', '.jpg', '.jpeg', '.webp', '.bmp', '.gif')
    _VID_EXTS = ('.mp4', '.webm', '.mov')
    for att in message.attachments:
        try:
            ctype = (att.content_type or '').lower()
            fname = (att.filename or '').lower()
            if ctype.startswith('image/') or fname.endswith(_IMG_EXTS):
                images.append(att.url)
            elif ctype.startswith('video/') or fname.endswith(_VID_EXTS):
                videos.append(att.url)
        except Exception:
            pass

    # ── Embeds ────────────────────────────────────────────────────────
    for embed in message.embeds:
        try:
            if embed.type in ("rich", "article", "link", "video"):
                e = {}
                if embed.title:       e["title"]       = embed.title
                if embed.url:         e["url"]          = embed.url
                if embed.description: e["description"]  = embed.description[:400]
                if embed.color:       e["color"]        = f"#{embed.color.value:06x}"
                try:
                    url = embed.thumbnail.url if embed.thumbnail else None
                    if url:
                        e["thumbnail"] = url
                except Exception:
                    pass
                try:
                    url = embed.image.url if embed.image else None
                    if url:
                        e["image"] = url
                except Exception:
                    pass
                try:
                    url = embed.video.url if embed.video else None
                    if url:
                        e["video"] = url
                except Exception:
                    pass
                if e:
                    rich_embeds.append(e)
        except Exception:
            pass

    # ── Bare image/video URLs in message content ────────────────────────
    # Note: we deliberately do NOT skip CDN links here. A URL only ends up
    # in message.attachments if Discord attached the file to the message;
    # plain-text pasted CDN/media links (e.g. a copy-pasted .gif URL) are
    # NOT attachments and would otherwise be silently dropped.
    _IMG_RE = re.compile(
        r'https?://\S+?\.(?:png|jpe?g|webp|bmp|gif)(?:\?\S*)?(?=\s|$)',
        re.IGNORECASE
    )
    _VID_RE = re.compile(
        r'https?://\S+?\.(?:mp4|webm|mov)(?:\?\S*)?(?=\s|$)',
        re.IGNORECASE
    )
    _seen_att_urls = {att.url for att in message.attachments}
    if message.content:
        seen_img: set = set(images)
        for url in _IMG_RE.findall(message.content):
            if url not in seen_img and url not in _seen_att_urls:
                images.append(url)
                seen_img.add(url)
        seen_vid: set = set(videos)
        for url in _VID_RE.findall(message.content):
            if url not in seen_vid and url not in _seen_att_urls:
                videos.append(url)
                seen_vid.add(url)

    # ── Role color ────────────────────────────────────────────────────
    color = None
    if message.guild:
        member = message.guild.get_member(message.author.id)
        if member and member.color.value != 0:
            color = f"#{member.color.value:06x}"

    # ── Mentions — prefer guild member display name (nick > global > username) ──
    mentions = []
    for u in message.mentions:
        name = u.display_name
        if message.guild:
            m = message.guild.get_member(u.id)
            if m:
                name = m.display_name
        mentions.append({"id": str(u.id), "name": name, "type": "user"})
    for r in message.role_mentions:
        mentions.append({"id": str(r.id), "name": r.name, "type": "role"})
    for c in message.channel_mentions:
        mentions.append({"id": str(c.id), "name": c.name, "type": "channel"})

    # ── Reply reference ───────────────────────────────────────────────
    reference_id      = None
    reference_author  = None
    reference_avatar  = None
    reference_color   = None
    reference_content = None
    if message.reference:
        try:
            resolved = message.reference.resolved
            if resolved and hasattr(resolved, "content"):
                reference_id     = str(resolved.id)
                ref_author       = resolved.author
                reference_author = ref_author.display_name if ref_author else "Unknown"
                reference_avatar = str(ref_author.display_avatar.url) if ref_author else None
                # Use guild display name for the replied-to user too
                if message.guild and ref_author:
                    ref_member = (
                        message.guild.get_member(ref_author.id)
                        or (ref_author if isinstance(ref_author, discord.Member) else None)
                    )
                    if ref_member:
                        reference_author = ref_member.display_name
                        if ref_member.color.value != 0:
                            reference_color = f"#{ref_member.color.value:06x}"
                body = resolved.content or ""
                if not body and resolved.attachments:
                    body = "📎 Attachment"
                elif not body and resolved.embeds:
                    body = "📊 Embed"
                reference_content = body[:150] + ("…" if len(body) > 150 else "")
        except Exception:
            pass

    return {
        "id":               str(message.id),
        "author":           str(message.author),
        "author_id":        str(message.author.id),
        "author_display":   message.author.display_name,
        "avatar":           str(message.author.display_avatar.url),
        "content":          message.content,
        "images":           images,
        "videos":           videos,
        "rich_embeds":      rich_embeds,
        "mentions":         mentions,
        "color":            color,
        "reference_id":     reference_id,
        "reference_author": reference_author,
        "reference_avatar": reference_avatar,
        "reference_color":  reference_color,
        "reference_content":reference_content,
        "channel":          message.channel.name,
        "channel_id":       str(message.channel.id),
        "guild_id":         str(message.guild.id) if message.guild else None,
        "guild":            message.guild.name if message.guild else "DM",
        "timestamp":        message.created_at.isoformat(),
    }


async def refresh_message_urls(channel_id, message_id):
    """Re-fetch a message from Discord to get fresh signed attachment URLs."""
    channel = client.get_channel(int(channel_id))
    if channel is None:
        return None
    try:
        msg = await channel.fetch_message(int(message_id))
    except Exception:
        return None
    entry = _build_entry(msg)
    db.upsert_message(entry)
    return entry


async def _backfill_channel(channel, limit=500):
    count = 0
    try:
        async for msg in channel.history(limit=limit, oldest_first=False):
            db.upsert_message(_build_entry(msg))
            count += 1
        print(f"  Backfilled #{channel.name} ({count} messages)")
    except discord.Forbidden:
        print(
            f"  No access to #{channel.name}; grant the bot View Channel "
            "and Read Message History, then restart to backfill it"
        )
    except Exception as e:
        print(f"  Error backfilling #{channel.name}: {e}")


async def _backfill_guild(guild):
    print(f"Fetching message history for {guild.name}...")
    for channel in guild.text_channels:
        await _backfill_channel(channel)
    print(f"History fetch complete for {guild.name}.")


@client.event
async def on_voice_member_video(member, streams):
    """Fired by voice_recv op=12 — bots rarely receive this, but if we do, grab the SSRCs."""
    global _watching_ssrc
    if member is None:
        return
    uid = member.id
    for s in streams.streams:
        if s.ssrc:
            _video_ssrcs[s.ssrc] = uid
        if s.rtx_ssrc:
            _video_ssrcs[s.rtx_ssrc] = uid
    if streams.video_ssrc:
        _video_ssrcs[streams.video_ssrc] = uid
    print(f"[stream] op=12 received: uid={uid} video_ssrc={streams.video_ssrc} ssrcs={list(_video_ssrcs)}")
    # Update watching SSRC if this is the user we're watching
    watching_uid = _active_streams.get('_watching_uid')
    if watching_uid and int(watching_uid) == uid and not _watching_ssrc:
        ssrc = streams.video_ssrc or (streams.streams[0].ssrc if streams.streams else None)
        if ssrc:
            _watching_ssrc = ssrc
            print(f"[stream] Latched watching SSRC={ssrc} for uid={uid}")


@client.event
async def on_voice_state_update(member, before, after):
    """Detect stream start/stop via voice state flags — works for all bot-visible members."""
    our_channels = {vc.channel for vc in _voice_connections.values()}
    channel = after.channel or before.channel
    if channel not in our_channels:
        return

    was_streaming = before.self_stream or before.self_video
    now_streaming = after.self_stream or after.self_video
    if was_streaming == now_streaming:
        return  # no stream state change

    print(f"[stream] {member.display_name} stream={after.self_stream} video={after.self_video}")

    # Clean up SSRCs if member stopped streaming
    if not now_streaming:
        dead = [k for k, v in _video_ssrcs.items() if v == member.id]
        for k in dead:
            _video_ssrcs.pop(k, None)
        watching_uid = _active_streams.get('_watching_uid')
        if watching_uid and int(watching_uid) == member.id:
            _stop_video_decode()
            _active_streams.pop('_watching_uid', None)

    if _socketio:
        _socketio.emit('streams_update', get_active_streams())


@client.event
async def on_ready():
    print(f"Bot logged in as {client.user}")
    print("Fetching message history...")
    for guild in client.guilds:
        print(f"Guild: {guild.name}")
        await _backfill_guild(guild)
    print("History fetch complete.")


@client.event
async def on_guild_join(guild):
    await _backfill_guild(guild)


@client.event
async def on_message(message):
    db.upsert_message(_build_entry(message))


@client.event
async def on_message_edit(before, after):
    # Discord often attaches link-preview embeds (tenor/klipy/etc gifs) via an
    # edit event shortly after the original message, not in on_message itself.
    # Rebuild the full entry so images/videos/rich_embeds pick those up too.
    entry = _build_entry(after)
    if after.content != before.content:
        with db.get_conn() as conn:
            conn.execute("UPDATE messages SET content=? WHERE id=?",
                         (after.content, str(after.id)))
    db.upsert_message(entry)


@client.event
async def on_message_delete(message):
    with db.get_conn() as conn:
        conn.execute("DELETE FROM messages WHERE id=?", (str(message.id),))


async def send_message(channel_id: str, content: str,
                       file_bytes: bytes = None, filename: str = None,
                       reply_to_id: str = None):
    import io
    channel = client.get_channel(int(channel_id))
    if channel is None:
        channel = await client.fetch_channel(int(channel_id))
    discord_file = discord.File(io.BytesIO(file_bytes), filename=filename) if file_bytes and filename else None
    reference = None
    if reply_to_id:
        reference = discord.MessageReference(
            message_id=int(reply_to_id),
            channel_id=int(channel_id),
            fail_if_not_exists=False
        )
    kwargs = {}
    if discord_file: kwargs["file"] = discord_file
    if reference:    kwargs["reference"] = reference
    msg = await channel.send(content=content or None, **kwargs)
    db.upsert_message(_build_entry(msg))


async def delete_message(channel_id: str, message_id: str):
    channel = client.get_channel(int(channel_id))
    if channel is None:
        channel = await client.fetch_channel(int(channel_id))
    msg = await channel.fetch_message(int(message_id))
    await msg.delete()
    with db.get_conn() as conn:
        conn.execute("DELETE FROM messages WHERE id=?", (message_id,))


async def edit_message(channel_id: str, message_id: str, new_content: str):
    channel = client.get_channel(int(channel_id))
    if channel is None:
        channel = await client.fetch_channel(int(channel_id))
    msg = await channel.fetch_message(int(message_id))
    await msg.edit(content=new_content)
    with db.get_conn() as conn:
        conn.execute("UPDATE messages SET content=? WHERE id=?", (new_content, message_id))


def get_bot_user() -> dict:
    if client.user:
        return {"id": str(client.user.id), "name": str(client.user)}
    return {"id": None, "name": None}


def _guilds_for_scope(guild_id: str | None = None) -> list:
    if guild_id is None or not str(guild_id).strip():
        return list(client.guilds)
    try:
        guild = client.get_guild(int(guild_id))
    except (TypeError, ValueError):
        return []
    return [guild] if guild else []


def _member_for_guild(guild, user_id: int, fetch_if_missing: bool = False):
    member = guild.get_member(user_id)
    if member is not None or not fetch_if_missing:
        return member

    future = asyncio.run_coroutine_threadsafe(guild.fetch_member(user_id), client.loop)
    try:
        return future.result(timeout=10)
    except discord.NotFound:
        return None


def get_members_matching(query: str, limit: int = 8, guild_id: str | None = None) -> list:
    q = query.lower()
    seen = set()
    results = []
    for guild in _guilds_for_scope(guild_id):
        for member in guild.members:
            if member.id in seen:
                continue
            dn = member.display_name.lower()
            un = member.name.lower()
            if not q or dn.startswith(q) or un.startswith(q):
                seen.add(member.id)
                results.append({
                    "id":           str(member.id),
                    "username":     member.name,
                    "display_name": member.display_name,
                    "avatar":       str(member.display_avatar.url),
                    "color":        f"#{member.color.value:06x}" if member.color.value else None,
                })
                if len(results) >= limit:
                    return results
    return results


def get_guild_members(
    guild_id: str, query: str = "", offset: int = 0, limit: int = 100
) -> dict | None:
    guilds = _guilds_for_scope(guild_id)
    if not guilds:
        return None

    guild = guilds[0]
    normalized_query = (query or "").strip().casefold()
    members = [
        member for member in guild.members
        if not normalized_query
        or normalized_query in member.display_name.casefold()
        or normalized_query in member.name.casefold()
    ]
    members.sort(key=lambda member: (
        member.display_name.casefold(),
        member.name.casefold(),
        member.id,
    ))

    total = len(members)
    page = members[offset:offset + limit]
    next_offset = offset + len(page)
    return {
        "guild_id": str(guild.id),
        "guild_name": guild.name,
        "total": total,
        "offset": offset,
        "next_offset": next_offset if next_offset < total else None,
        "members": [
            {
                "id": str(member.id),
                "display_name": member.display_name,
                "username": member.name,
                "avatar": str(member.display_avatar.url),
                "color": f"#{member.color.value:06x}" if member.color.value else None,
                "bot": member.bot,
            }
            for member in page
        ],
    }


def get_member_data(user_id: str, guild_id: str | None = None) -> dict | None:
    try:
        uid = int(user_id)
    except ValueError:
        return None
    for guild in _guilds_for_scope(guild_id):
        member = _member_for_guild(guild, uid, fetch_if_missing=bool(guild_id))
        if not member:
            continue
        roles = []
        for r in reversed(member.roles):
            if r.name != "@everyone":
                roles.append({
                    "id": str(r.id),
                    "name": r.name,
                    "color": f"#{r.color.value:06x}" if r.color.value else None,
                })
        banner_color = f"#{member.color.value:06x}" if member.color.value else "#5865f2"
        return {
            "id":           str(member.id),
            "display_name": member.display_name,
            "username":     member.name,
            "global_name":  member.global_name,
            "nick":         member.nick,
            "avatar":       str(member.display_avatar.url),
            "banner_color": banner_color,
            "joined_at":    member.joined_at.isoformat() if member.joined_at else None,
            "created_at":   member.created_at.isoformat() if member.created_at else None,
            "premium_since":member.premium_since.isoformat() if member.premium_since else None,
            "roles":        roles,
            "guild_name":   guild.name,
        }
    return None


async def join_voice(channel_id: str):
    channel = client.get_channel(int(channel_id))
    if channel is None:
        channel = await client.fetch_channel(int(channel_id))
    if not isinstance(channel, discord.VoiceChannel):
        raise ValueError("Not a voice channel")

    guild_id = str(channel.guild.id)

    # Disconnect from existing voice in this guild first
    if guild_id in _voice_connections:
        try:
            await _voice_connections[guild_id].disconnect(force=True)
        except Exception:
            pass
        del _voice_connections[guild_id]

    vc = await channel.connect(cls=voice_recv.VoiceRecvClient)
    _voice_connections[guild_id] = vc
    vc.listen(RobustSink())
    _start_mixer()
    return {"ok": True, "channel": channel.name, "guild_id": guild_id}


async def leave_voice(guild_id: str):
    vc = _voice_connections.pop(guild_id, None)
    if vc:
        try:
            vc.stop_listening()
        except Exception:
            pass
        await vc.disconnect(force=True)
        with _pcm_lock:
            _pcm_queues.clear()
        return {"ok": True}
    return {"ok": False, "error": "Not in a voice channel in that guild"}


def get_guilds():
    result = []
    for guild in client.guilds:
        categories = []

        for cat in sorted(guild.categories, key=lambda c: c.position):
            text_chs = [
                {"id": str(c.id), "name": c.name}
                for c in cat.channels
                if isinstance(c, discord.TextChannel)
            ]
            voice_chs = [
                {
                    "id": str(c.id),
                    "name": c.name,
                    "members": [
                        {"name": m.display_name, "avatar": str(m.display_avatar.url)}
                        for m in c.members
                    ],
                }
                for c in cat.channels
                if isinstance(c, discord.VoiceChannel)
            ]
            categories.append({
                "id": str(cat.id),
                "name": cat.name,
                "text_channels": text_chs,
                "voice_channels": voice_chs,
            })

        # Channels not under any category
        uncategorized_text = [
            {"id": str(c.id), "name": c.name}
            for c in sorted(guild.text_channels, key=lambda c: c.position)
            if c.category is None
        ]
        uncategorized_voice = [
            {
                "id": str(c.id),
                "name": c.name,
                "members": [
                    {"name": m.display_name, "avatar": str(m.display_avatar.url)}
                    for m in c.members
                ],
            }
            for c in sorted(guild.voice_channels, key=lambda c: c.position)
            if c.category is None
        ]

        result.append({
            "id": str(guild.id),
            "name": guild.name,
            "categories": categories,
            "uncategorized_text": uncategorized_text,
            "uncategorized_voice": uncategorized_voice,
        })
    return result


def get_voice_status():
    result = {}
    for guild_id, vc in _voice_connections.items():
        members = [
            {
                "id": str(m.id),
                "name": m.display_name,
                "avatar": str(m.display_avatar.url),
                "volume": _user_volumes.get(m.id, 1.0),
            }
            for m in vc.channel.members
            if m.id != client.user.id
        ]
        result[guild_id] = {
            "channel_id": str(vc.channel.id),
            "channel_name": vc.channel.name,
            "members": members,
        }
    return result


def get_messages(channel_id: str = None):
    messages = db.fetch_messages(channel_id=channel_id)
    if not channel_id:
        return messages

    try:
        channel_id_int = int(channel_id)
    except (TypeError, ValueError):
        return messages

    channel = client.get_channel(channel_id_int)
    guild = getattr(channel, "guild", None)
    if guild is None:
        guild = next(
            (g for g in client.guilds if g.get_channel(channel_id_int) is not None),
            None,
        )
    if guild is not None:
        guild_id = str(guild.id)
        for message in messages:
            message["guild_id"] = guild_id
    return messages


def run_bot():
    token = os.environ.get("DISCORD_BOT_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_BOT_TOKEN is not set")
    client.run(token)
