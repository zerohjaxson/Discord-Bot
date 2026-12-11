---
name: Guild-scoped Discord data
description: Keep member profile and role lookups isolated to the server containing the selected channel.
---

Discord data comes from multiple guilds, including Reborn and Reborn | JVL, and their role assignments are distinct.

**Why:** The user reported that profile views in the second server showed roles from the original server.

**How to apply:** Carry the source message's or channel's guild ID through member/profile requests. Never select a member by user ID across all guilds when presenting guild-specific roles, colors, or nicknames.
