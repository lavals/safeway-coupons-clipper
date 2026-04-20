# Project notes for Claude Code

Context for when Claude Code is used in this repo. The user's README covers
human-facing setup; this file exists so Claude doesn't re-derive the
project's constraints from scratch on every machine.

## What this is

A single-script Playwright automation that clips every available Safeway
personalized coupon. Runs weekly under launchd. Notifies via iMessage and
Mailjet on failure.

## Architecture in one paragraph

`src/clip_coupons.py` launches real Chrome (via `channel="chrome"`) with
`playwright-stealth` applied, reuses a persistent Chromium profile at
`./profile/`, navigates to the Safeway coupons page, scrolls to load all
coupons, and clicks every "Clip Coupon" button. First run is headful for
interactive sign-in (2FA). Subsequent headless runs reuse the stored
session. `launchd/local.safeway-coupons.plist` is the weekly schedule.

## Non-obvious constraints — do not undo these

1. **Must use `channel="chrome"`, not bundled Chromium.** Safeway's WAF
   is Imperva, which fingerprints Playwright's default Chromium and
   blocks it (Error 15). Swapping to any Chromium-based-but-not-Chrome
   binary will re-trigger blocks.
2. **Must apply `playwright-stealth`** via `Stealth().use_sync(...)` as a
   wrapper around the playwright instance. Per-page `stealth_sync()` no
   longer exists in v2.x.
3. **Launch args**: keep `ignore_default_args=["--enable-automation"]`
   and `args=["--disable-blink-features=AutomationControlled"]`. Both
   are bot-detection tells.
4. **Do not set a custom `user_agent`.** Stealth + real Chrome emit a
   coherent UA automatically; overriding creates a UA-vs-fingerprint
   mismatch that is itself a detection signal.
5. **Coupon grid is virtualized.** DOM mount/unmount makes
   `page.locator('button:has-text("Clip Coupon")').count()` noisy. The
   clip loop verifies each specific button's text via an element handle
   after click — do not replace with count-diff logic.
6. **Session cookies are fingerprint-bound.** The `./profile/` directory
   cannot be copied to another machine; Imperva will re-challenge. First
   headful sign-in must happen on the machine that will run the cron.
7. **SSO redirect chain must be awaited.** After `page.goto`, Safeway
   bounces through `/bin/safeway/unified/sso/authorize?...`. Do not
   touch `page.title()` or evaluate JS until
   `page.wait_for_url(lambda url: "/sso/" not in url and "/authorize"
   not in url)` resolves.

## Files

| Path | Purpose |
|---|---|
| `src/clip_coupons.py` | Entry point; everything lives here |
| `launchd/local.safeway-coupons.plist` | launchd template; `__PROJECT_DIR__` replaced at install time |
| `.env.example` | Notification config template |
| `.env` | **Gitignored.** Real notification credentials |
| `profile/` | **Gitignored.** Chromium user_data_dir — cookies, device trust |
| `logs/` | **Gitignored.** Launchd stdout/stderr + debug screenshots |

## Commands

```bash
# Activate venv
source .venv/bin/activate

# Headful run (interactive sign-in)
python src/clip_coupons.py

# Headless run (what launchd runs)
python src/clip_coupons.py --headless

# Send a test notification through every configured channel
python src/clip_coupons.py --test-notify

# Syntax check without full run
python -c "import py_compile; py_compile.compile('src/clip_coupons.py', doraise=True)"
```

## Exit codes

| Code | Meaning | Triggers notification? |
|---|---|---|
| 0 | All coupons clipped | No |
| 1 | Uncaught exception OR partial run (`failed > 0`) | Yes |
| 2 | Headless run hit sign-in page — session expired | Yes |

## Debug workflow

- On unexpected failure the script calls `snapshot(page, label)` which
  writes `logs/<timestamp>-<label>.png` + logs the current URL/title.
  Start there.
- `log_state(page, label)` logs URL/title anywhere in the flow; it
  swallows mid-navigation exceptions, safe to call anywhere.
- If you need to diagnose auth state: add a call to `log_state` right
  before `needs_signin` and re-run headful.

## When asked about…

- **"Why only 71/394 clipped last time?"** — This was the count-based
  progress bug before the per-handle fix. Don't suggest re-adding count
  diffing; it's fundamentally broken against virtualized grids.
- **"Can we run in Docker?"** — Fingerprint mismatch between host Chrome
  (used for auth) and container Chromium (used for clip) means Imperva
  re-challenges. Not worth the complexity for a personal tool.
- **"Can we reuse the profile on another Mac?"** — No. See constraint #6
  above. Sign in fresh on the new machine.

## Safe to edit without re-reading this file

- Notification copy, schedule time in the plist, logging verbosity,
  click delays (within reason — don't drop below ~800ms), snapshot
  labels, README content.

## Not safe to edit without thinking hard

- The Playwright launch args, stealth application, coupon click loop
  logic, auth detection, SSO redirect wait. All exist because an
  earlier version broke without them.
