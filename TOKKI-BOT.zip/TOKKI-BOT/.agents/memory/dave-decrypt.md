---
name: DAVE E2E decryption in davey library
description: Correct API for Discord DAVE E2E audio decryption via the davey library in discord.py 2.7.x
---

# DAVE Decryption — davey library API

## Rule
`DaveSession.can_passthrough()` requires a `user_id` argument: `dave.can_passthrough(uid)`.  
Calling it without args raises `TypeError: missing 1 required positional argument: 'user_id'`.  
This TypeError was silently swallowed by the outer `except Exception: pass` in `write()`, making it look like `_dave_decrypt` was never called.

## Full correct API
```python
# Access session
conn = getattr(vc, '_connection', None)  # VoiceConnectionState
dave = getattr(conn, 'dave_session', None)  # Optional[DaveSession]

# Resolve user ID (needed for both calls)
uid = getattr(user, 'id', None) or vc._get_id_from_ssrc(ssrc)

is_ready   = dave.ready                    # property, bool
passthrough = dave.can_passthrough(uid)    # METHOD, takes user_id int
decrypted  = dave.decrypt(uid, davey.MediaType.audio, opus_bytes)  # returns bytes
```

## Session lifecycle
- On first audio packet, `status=SessionStatus.pending, ready=False` is normal.
- The MLS handshake completes asynchronously; subsequent packets see `ready=True, status=SessionStatus.active`.
- Drop packets when `not passthrough and not is_ready` (raise so `write()` skips them).

## PCM frame sanity check
A correct 20ms stereo 48kHz Opus decode produces exactly **3840 bytes** of PCM (960 samples × 2 ch × 2 bytes).

**Why:** The `user_id` param was undocumented and not reflected in the discord.py usage examples we had. Found by catching the exception with a diagnostic print — the error was invisible because the outer write() swallowed all exceptions.
