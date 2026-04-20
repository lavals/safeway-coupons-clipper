# safeway-coupons-personal

Clips every available Safeway personalized coupon automatically on a
schedule via launchd.

## Prerequisites

- macOS
- **Google Chrome** installed at `/Applications/Google Chrome.app` — the
  script uses real Chrome (not Playwright's bundled Chromium) because
  Safeway's WAF (Imperva) detects the latter.
- **Python 3.9+**
- A working Safeway account (will be signed in once, interactively).

## First-time setup on a new machine

```bash
# 1. Clone
git clone <repo-url> safeway-coupons-personal
cd safeway-coupons-personal

# 2. Virtualenv + deps
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install playwright "playwright-stealth>=2"
playwright install chromium   # installs the driver Playwright needs

# 3. First run — HEADFUL (required for interactive sign-in).
#    On a headless Mac mini, connect via macOS Screen Sharing first:
#      Finder → Go → Connect to Server → vnc://<hostname>.local
python src/clip_coupons.py
```

On first run a Chrome window opens at the Safeway sign-in page. Enter
email + password; complete any "new device" email/SMS verification. The
script waits until it detects the coupons page, then clips everything.

The authenticated session is saved to `./profile/` (gitignored).
Subsequent runs reuse it — no re-auth needed until the session expires
(typically weeks to months).

## Configure notifications (optional, but strongly recommended)

Without notifications, the Mac mini can silently stop clipping for weeks
before you notice. Two channels are supported; configure either or both.
Every channel is independent — if one fails, the others still fire.

### 1. Create `.env`

```bash
cp .env.example .env
```

Edit `.env` with whichever channels you want:

- **iMessage** — zero extra services; pushes to your iPhone and every
  signed-in Apple device. The Mac mini must be signed in to Messages
  (System Settings → Apple ID → iCloud → Messages on iCloud on).

  ```
  NOTIFY_IMESSAGE_TO=+15551234567
  ```

- **Mailjet email** — persistent searchable record, push via your mail
  client. Get API key + secret at
  <https://app.mailjet.com/account/apikeys>; `MAILJET_FROM` must be a
  verified sender in your Mailjet account.

  ```
  MAILJET_API_KEY=...
  MAILJET_API_SECRET=...
  MAILJET_FROM=alerts@yourdomain.com
  MAILJET_TO=you@example.com
  ```

Fill in both blocks if you want redundancy — they fire independently on
every alert.

### 2. Test the configuration

```bash
python src/clip_coupons.py --test-notify
```

You should get a macOS banner plus whatever channels you configured. If
a channel fails, the terminal prints the exact error (invalid key, wrong
`From`, phone not resolvable, etc.). Fix and re-run until clean.

### When you get notified

The script sends on four events:

| Event | Channels |
|---|---|
| Session expired (headless can't sign in) | all configured |
| Script crashed with an uncaught exception | all configured |
| Partial run (some clicks failed) | all configured |
| Successful full run | *no notification* |

## Installing the weekly cron (launchd)

```bash
# Substitute absolute paths and copy into LaunchAgents
sed "s|__PROJECT_DIR__|$PWD|g" launchd/local.safeway-coupons.plist \
  > ~/Library/LaunchAgents/local.safeway-coupons.plist

# Load
launchctl load ~/Library/LaunchAgents/local.safeway-coupons.plist

# Verify it's registered
launchctl list | grep safeway-coupons

# Trigger a test run immediately (doesn't affect schedule)
launchctl start local.safeway-coupons

# Watch the log
tail -f logs/launchd.out.log logs/launchd.err.log
```

The job runs every Monday at 09:00 local time. launchd catches up on
missed runs after wake/reboot, which `cron` doesn't.

## When the session expires

You'll get a macOS notification: *"Safeway coupons: Session expired."*
The launchd log will show exit code 2. To re-auth:

```bash
cd safeway-coupons-personal
source .venv/bin/activate
python src/clip_coupons.py    # headful — sign in again
```

Then the weekly job resumes on its own.

## Manual runs

```bash
python src/clip_coupons.py              # headful, for debugging
python src/clip_coupons.py --headless   # same thing launchd runs
```

## Uninstall

```bash
launchctl unload ~/Library/LaunchAgents/local.safeway-coupons.plist
rm ~/Library/LaunchAgents/local.safeway-coupons.plist
rm -rf profile/ logs/
```

## Project layout

```
.
├── README.md
├── pyproject.toml                           # dep list
├── .env.example                             # notification config template
├── src/clip_coupons.py                      # the script
├── launchd/local.safeway-coupons.plist      # cron template
├── profile/                                 # (gitignored) Chromium user_data_dir
├── logs/                                    # (gitignored) run + snapshot output
└── .env                                     # (gitignored) notification credentials
```

## Notes on portability between machines

The `profile/` directory is **not** portable across machines — Safeway's
WAF binds the session to the browser fingerprint (Chrome version,
platform, WebGL vendor, etc.). If you move to a new Mac, run headful
once there to re-authenticate; the cookie sync won't save you the
verification step.
