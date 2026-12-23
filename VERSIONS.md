# ORB CLASSIC — strategy versions

Every change to how this bot trades gets a row here and a git tag, so any
earlier version can be restored. Newest first. HUD-only changes (music,
alerts, chart labels) don't change trading and are listed only for context.

| Tag | Date | Trading rules |
|---|---|---|
| `2026-12-23-spread-limit` | 2026-12-23 | **Current.** Ranked rules plus a spread limit: an entry is skipped when the live spread is more than 5% of 1R. Expect far fewer trades. |
| `2026-12-23-before-spread-limit` | 2026-12-23 | Same trading rules as `2026-12-19-ranked-rules`. |
| `2026-12-19-ranked-rules` | 2026-12-19 | Adds the ORB RANKED premise: 09:45 breakout must agree with the move since the 03:00 ET London open; setups confirming at 09:50 are entered strongest breakout first; max 1 trade per currency per direction. |
| `2026-12-19-before-ranked-rules` | 2026-12-19 | Classic ORB: 08:00–09:30 range, 09:45 breakout, 09:50 confirmation, entries in pair-list order. 30/30/30% at 1R/1.5R/2R + 10% runner, break-even at 1R, 3.9% daily loss limit, flat 15:55. Includes the Spotify (#5) and spoken alerts (#6) HUD features. |

Earlier milestones (commits, no tag): `0b3917b` 3.9% daily loss limit (2026-12-12) ·
`19e38f8` 10 forex pairs (2026-12-10) · `fe4a730` 1R/1.5R/2R scale-out (2026-12-10) ·
`a1b26ba` break-even at 1R (2026-12-05).

## Going back to an older version

Easiest: ask Claude, e.g. *"revert ORB CLASSIC to 2026-12-19-before-ranked-rules"*.

By hand on the Linux PC (best outside market hours):

```bash
cd ~/bot/orb-paper-bot
git checkout 2026-12-19-before-ranked-rules   # switch to the old version
./launch_app.sh restart                       # bot + HUD pick it up
```

Back to the latest version: `git checkout main && ./launch_app.sh restart`.
`./launch_app.sh update` only works while on `main`.
