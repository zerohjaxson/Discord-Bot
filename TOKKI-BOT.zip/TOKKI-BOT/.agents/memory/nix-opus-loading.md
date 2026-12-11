---
name: NixOS libopus loading
description: How to load libopus on Replit NixOS where ctypes auto-discovery fails
---

# NixOS libopus loading

`ctypes.util.find_library("opus")` always returns `None` on Replit NixOS because `ldconfig` is not available. The library lives in the nix store at an unpredictable hash path.

**Why:** NixOS stores packages in `/nix/store/<hash>-libopus-<ver>/lib/libopus.so.0`. The hash changes on version updates. The path is never on `LD_LIBRARY_PATH` unless explicitly added.

**How to apply:** Use the nix store SQLite DB to find the path dynamically:

```python
import sqlite3, os
conn = sqlite3.connect("file:/nix/var/nix/db/db.sqlite?mode=ro", uri=True, timeout=5)
cur = conn.execute("SELECT path FROM ValidPaths WHERE path LIKE '%-libopus-%' AND path NOT LIKE '%.drv' AND path NOT LIKE '%.tar%'")
rows = [r[0] for r in cur.fetchall()]
conn.close()
for store_path in rows:
    full = os.path.join(store_path, "lib", "libopus.so.0")
    if os.path.exists(full):
        discord.opus.load_opus(full)
```

The query pattern must be `'%-libopus-%'` (dash before the name), NOT `'%/libopus-%'` — nix paths are `<hash>-libopus-<ver>`, not `<hash>/libopus-<ver>`.

Also declare `libopus` in `.replit [nix] packages` (not just `replit.nix`) — Replit reads the former for actual installation.

Current known path (as of libopus 1.5.2): `/nix/store/0py9xncsn0s6vqxhvqblvhs2cqbb30s8-libopus-1.5.2/lib/libopus.so.0`
