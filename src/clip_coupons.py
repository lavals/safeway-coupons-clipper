"""Clip every available Safeway personalized coupon.

First run: `python src/clip_coupons.py` (headful). Sign in by hand in the
browser window that opens; the script waits, then clips once it sees the
coupons page.

Later runs: the Chromium profile at ./profile persists cookies and device
trust, so the same command works without interaction. Add --headless for
launchd. If the session ever expires, --headless exits with code 2 so the
scheduler can notify you to re-auth manually.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import random
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeout, sync_playwright
from playwright_stealth import Stealth

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = PROJECT_ROOT / "profile"
LOGS_DIR = PROJECT_ROOT / "logs"
COUPONS_URL = "https://www.safeway.com/loyalty/coupons-deals"
CLIP_SELECTOR = 'button:has-text("Clip Coupon")'


def load_env_file(path: Path) -> None:
    """Tiny .env loader. Existing env vars win — no overwrite."""
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _osa_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _notify_osa(title: str, message: str) -> None:
    script = (
        f'display notification "{_osa_escape(message)}" '
        f'with title "{_osa_escape(title)}"'
    )
    subprocess.run(["osascript", "-e", script], check=False, timeout=5)


def _notify_imessage(to: str, message: str) -> None:
    # Service must be "iMessage" or "SMS". SMS routes through Text Message
    # Forwarding on a paired iPhone — required for non-iMessage numbers
    # (e.g. Google Voice, carriers that never activated iMessage).
    service = os.environ.get("NOTIFY_IMESSAGE_SERVICE", "iMessage").strip() or "iMessage"
    if service not in ("iMessage", "SMS"):
        raise RuntimeError(f"NOTIFY_IMESSAGE_SERVICE must be 'iMessage' or 'SMS', got {service!r}")
    script = (
        'tell application "Messages"\n'
        f'  set targetService to 1st service whose service type = {service}\n'
        f'  set targetBuddy to buddy "{_osa_escape(to)}" of targetService\n'
        f'  send "{_osa_escape(message)}" to targetBuddy\n'
        'end tell'
    )
    result = subprocess.run(
        ["osascript", "-e", script], capture_output=True, timeout=15
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode(errors="replace").strip() or "osascript error")


def _notify_mailjet(
    api_key: str, api_secret: str, from_addr: str, to_addr: str,
    subject: str, body: str,
) -> None:
    payload = json.dumps({
        "Messages": [{
            "From": {"Email": from_addr},
            "To": [{"Email": to_addr}],
            "Subject": subject,
            "TextPart": body,
        }]
    }).encode("utf-8")
    auth = base64.b64encode(f"{api_key}:{api_secret}".encode()).decode()
    req = urllib.request.Request(
        "https://api.mailjet.com/v3.1/send",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Basic {auth}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"Mailjet HTTP {resp.status}: {resp.read()!r}")


def notify(title: str, message: str) -> None:
    """Best-effort multi-channel notification.

    Sends to every configured channel; failures are logged, not raised,
    so one channel breaking can't silence the others.
    """
    # 1. Local macOS banner (visible at console).
    try:
        _notify_osa(title, message)
    except Exception as e:
        print(f"  [notify] osascript failed: {e}", file=sys.stderr, flush=True)

    # 2. iMessage — pushes to your phone + every signed-in Apple device.
    imessage_to = os.environ.get("NOTIFY_IMESSAGE_TO", "").strip()
    if imessage_to:
        try:
            _notify_imessage(imessage_to, f"{title}: {message}")
            print(f"  [notify] iMessage sent to {imessage_to}", flush=True)
        except Exception as e:
            print(f"  [notify] iMessage failed: {e}", file=sys.stderr, flush=True)

    # 3. Mailjet email — persistent record, Mail-app push on phone.
    mj_key = os.environ.get("MAILJET_API_KEY", "").strip()
    mj_secret = os.environ.get("MAILJET_API_SECRET", "").strip()
    mj_from = os.environ.get("MAILJET_FROM", "").strip()
    mj_to = os.environ.get("MAILJET_TO", "").strip()
    if mj_key and mj_secret and mj_from and mj_to:
        try:
            _notify_mailjet(mj_key, mj_secret, mj_from, mj_to, title, message)
            print(f"  [notify] Mailjet email sent to {mj_to}", flush=True)
        except Exception as e:
            print(f"  [notify] Mailjet failed: {e}", file=sys.stderr, flush=True)


def log_state(page: Page, label: str) -> None:
    """Log URL + title, tolerating mid-navigation exceptions."""
    url = "?"
    title = "?"
    try:
        url = page.url
    except Exception:
        pass
    try:
        title = page.title()
    except Exception:
        pass
    print(f"  {label}: url={url!r} title={title!r}", flush=True)


def snapshot(page: Page, label: str) -> None:
    """Save a screenshot + log URL/title for diagnosis."""
    LOGS_DIR.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = LOGS_DIR / f"{stamp}-{label}.png"
    try:
        page.screenshot(path=str(path), full_page=True)
        print(f"  [snapshot] url={page.url!r} title={page.title()!r}", flush=True)
        print(f"  [snapshot] saved {path}", flush=True)
    except Exception as e:
        print(f"  [snapshot] failed: {e}", file=sys.stderr, flush=True)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NEEDS_AUTH = 2


def needs_signin(page: Page) -> bool:
    """True when the page shows a logged-out state."""
    if "/sign-in" in page.url or "/account/login" in page.url:
        return True
    if page.locator("input[type=password]").count() > 0:
        return True
    # Logged-out users see a "Sign In" link/button in the header.
    for role in ("link", "button"):
        if page.get_by_role(role, name="Sign In").count() > 0:
            return True
    return False


def load_all_coupons(page: Page) -> int:
    """Scroll + click 'Load more' until the coupon count stops growing."""
    print("Loading all coupons...", flush=True)
    stable = 0
    last_count = -1
    for iteration in range(1, 61):
        for text in ("Show more", "Load more", "View more"):
            more = page.locator(f'button:has-text("{text}")')
            if more.count() > 0:
                try:
                    more.first.click(timeout=2000)
                    time.sleep(1.5)
                except Exception:
                    pass

        try:
            page.evaluate(
                "window.scrollTo(0, (document.body && document.body.scrollHeight) || 0)"
            )
        except Exception as e:
            # Execution context was destroyed — page is navigating.
            print(f"  scroll interrupted: {e}", file=sys.stderr, flush=True)
            snapshot(page, "scroll-fail")
            break
        time.sleep(1.5)

        current = page.locator(CLIP_SELECTOR).count()
        if current == last_count:
            stable += 1
            if stable >= 3:
                break
        else:
            stable = 0
            last_count = current
        print(f"  iteration {iteration}: {current} unclipped coupons visible", flush=True)

    return max(last_count, 0)


def clip_all(page: Page) -> tuple[int, int]:
    """Iterate through Clip Coupon buttons from top of page.

    Virtualization unmounts off-screen coupons, so count-based progress
    tracking is unreliable. We verify each specific button transitioned
    by holding an element handle and re-reading its text after click.
    """
    clipped = 0
    failed = 0
    stuck_streak = 0
    reloads = 0
    MAX_STUCK_BEFORE_RELOAD = 5
    MAX_RELOADS = 2

    while True:
        # Scroll to top so .first is a deterministic "topmost unclipped".
        page.evaluate("window.scrollTo(0, 0)")
        time.sleep(0.4)

        buttons = page.locator(CLIP_SELECTOR)
        count = buttons.count()
        if count == 0:
            # Check bottom too — virtualization may have unmounted the top.
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(1.5)
            if page.locator(CLIP_SELECTOR).count() == 0:
                print("  no unclipped coupons remain", flush=True)
                break
            continue

        btn = buttons.first
        try:
            btn.scroll_into_view_if_needed(timeout=5000)
            handle = btn.element_handle(timeout=2000)
            btn.click(timeout=5000)
        except Exception as e:
            failed += 1
            print(f"  click failed: {e}", file=sys.stderr, flush=True)
            stuck_streak += 1
            if stuck_streak < MAX_STUCK_BEFORE_RELOAD:
                continue
        else:
            time.sleep(random.uniform(1.2, 2.8))

            transitioned = True
            if handle is not None:
                try:
                    text = handle.inner_text(timeout=1000).lower()
                    if "clip coupon" in text:
                        transitioned = False
                except Exception:
                    # Handle detached — element was unmounted/replaced. Assume clipped.
                    pass

            if transitioned:
                clipped += 1
                stuck_streak = 0
                if clipped % 10 == 0:
                    print(f"  clipped {clipped}...", flush=True)
                # Brief breather every 25 clips to avoid rate limit.
                if clipped % 25 == 0:
                    time.sleep(random.uniform(4, 8))
                continue
            stuck_streak += 1
            print(f"  button did not transition (streak={stuck_streak})", flush=True)

        if stuck_streak >= MAX_STUCK_BEFORE_RELOAD:
            if reloads >= MAX_RELOADS:
                print(f"  stuck after {reloads} reloads, giving up", flush=True)
                snapshot(page, "clip-stuck")
                break
            print(f"  reloading page (reload {reloads + 1}/{MAX_RELOADS})...", flush=True)
            time.sleep(random.uniform(10, 20))  # cool-down for possible rate limit
            page.reload(wait_until="domcontentloaded")
            try:
                page.wait_for_selector(CLIP_SELECTOR, timeout=30_000)
            except PlaywrightTimeout:
                print("  no coupons after reload", flush=True)
                break
            reloads += 1
            stuck_streak = 0

    return clipped, failed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run headless. Exits 2 if sign-in is required.",
    )
    parser.add_argument(
        "--test-notify",
        action="store_true",
        help="Send a test notification via every configured channel and exit.",
    )
    args = parser.parse_args()

    load_env_file(PROJECT_ROOT / ".env")

    if args.test_notify:
        notify(
            "Safeway coupons: test",
            "If you see this, your notification channels are working.",
        )
        return EXIT_OK

    try:
        return _run(args)
    except Exception as e:
        traceback.print_exc()
        notify(
            "Safeway coupons: crashed",
            f"{type(e).__name__}: {e}",
        )
        return EXIT_ERROR


def _run(args: argparse.Namespace) -> int:
    PROFILE_DIR.mkdir(exist_ok=True)

    with Stealth().use_sync(sync_playwright()) as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            channel="chrome",  # real Chrome, not Playwright's bundled Chromium
            headless=args.headless,
            viewport={"width": 1400, "height": 900},
            ignore_default_args=["--enable-automation"],
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = context.pages[0] if context.pages else context.new_page()

        print(f"Navigating to {COUPONS_URL}", flush=True)
        page.goto(COUPONS_URL, wait_until="domcontentloaded", timeout=60_000)

        # Safeway bounces us through an SSO redirect chain
        # (/bin/safeway/unified/sso/authorize?code=...). Wait it out before
        # inspecting the page — touching it mid-redirect destroys the
        # execution context.
        if "/sso/" in page.url or "/authorize" in page.url:
            try:
                page.wait_for_url(
                    lambda url: "/sso/" not in url and "/authorize" not in url,
                    timeout=30_000,
                )
            except PlaywrightTimeout:
                print("  SSO redirect did not resolve in 30s", flush=True)

        log_state(page, "landed")

        # Let the SPA hydrate and settle before deciding auth state.
        try:
            page.wait_for_load_state("networkidle", timeout=30_000)
        except PlaywrightTimeout:
            print("  networkidle timeout (page may still be polling)", flush=True)

        log_state(page, "settled")

        if needs_signin(page):
            if args.headless:
                print("Sign-in required — cannot proceed headless.", file=sys.stderr)
                notify(
                    "Safeway coupons",
                    "Session expired. Run `python src/clip_coupons.py` to re-auth.",
                )
                context.close()
                return EXIT_NEEDS_AUTH

            print(
                "Please sign in in the browser window. Waiting up to 5 min "
                "for the coupons page to show Clip Coupon buttons...",
                flush=True,
            )
            try:
                page.wait_for_selector(CLIP_SELECTOR, timeout=300_000)
            except PlaywrightTimeout:
                print(
                    "Timed out waiting for coupons to appear after sign-in.",
                    file=sys.stderr,
                )
                context.close()
                return EXIT_NEEDS_AUTH

        total = load_all_coupons(page)
        print(f"Total unclipped coupons found: {total}", flush=True)
        if total == 0:
            snapshot(page, "zero-coupons")

        clipped, failed = clip_all(page)
        print(f"\nResult: clipped={clipped} failed={failed}", flush=True)

        context.close()
        if failed > 0:
            notify(
                "Safeway coupons: partial run",
                f"Clipped {clipped}, failed {failed}. Check logs.",
            )
            return EXIT_ERROR
        return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
