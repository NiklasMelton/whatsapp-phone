#!/usr/bin/env python3
"""Canary check against live https://web.whatsapp.com/ using selectors.json.

Modes:
  --mode unauthenticated : Verifies login QR canvas & 'Link with phone number' flow
                           (no WhatsApp account or secrets required).
  --mode authenticated   : Uses a linked burner Chrome profile directory to verify
                           logged-in markers and (optionally) chat header & Voice Call
                           button without initiating a call.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path

from whatsapp_phone.whatsapp.selectors import SelectorBundle, load_selectors


async def _wait_any(
    page: object,
    selectors: tuple[str, ...],
    timeout_ms: int = 15_000,
    poll_interval_s: float = 0.25,
) -> str | None:
    if not selectors:
        return None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + (timeout_ms / 1000.0)
    while True:
        for sel in selectors:
            try:
                locator = page.locator(sel).first  # type: ignore[attr-defined]
                if await locator.is_visible():
                    box = await locator.bounding_box()
                    if (
                        box is not None
                        and box["width"] > 0
                        and box["height"] > 0
                        and box["x"] + box["width"] > 0
                        and box["y"] + box["height"] > 0
                    ):
                        return sel
            except Exception:
                continue
        remaining = deadline - loop.time()
        if remaining <= 0:
            return None
        await asyncio.sleep(min(poll_interval_s, remaining))


async def _log_page_diagnostics(page: object, prefix: str) -> None:
    try:
        url = getattr(page, "url", "")
        title = await page.title()  # type: ignore[attr-defined]
        snippet = await page.evaluate(  # type: ignore[attr-defined]
            "() => (document.body && document.body.innerText || '')"
            ".replace(/\\s+/g, ' ').slice(0, 300)"
        )
        buttons = await page.evaluate(  # type: ignore[attr-defined]
            """() => [...document.querySelectorAll("button, [role='button'], a")]
                .map(el => {
                    const r = el.getBoundingClientRect();
                    return {
                        tag: el.tagName.toLowerCase(),
                        role: el.getAttribute("role"),
                        testid: el.getAttribute("data-testid"),
                        text: (el.innerText || "").replace(/\\s+/g, " ").trim().slice(0, 80),
                        rect: [Math.round(r.x), Math.round(r.y),
                               Math.round(r.width), Math.round(r.height)],
                    };
                })
                .filter(item => item.text)
                .slice(0, 20)"""
        )
        print(f"{prefix} page url={url!r} title={title!r} text={snippet!r}", file=sys.stderr)
        print(f"{prefix} interactive={buttons!r}", file=sys.stderr)
    except Exception as exc:
        print(f"{prefix} diagnostics unavailable: {exc}", file=sys.stderr)


async def run_unauthenticated_canary(bundle: SelectorBundle) -> int:
    from playwright.async_api import async_playwright

    failures: list[str] = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        chrome_ver = browser.version or "131.0.0.0"
        context = await browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) Chrome/{chrome_ver} Safari/537.36"
            ),
        )
        page = await context.new_page()
        await page.goto(bundle.urls["base"], wait_until="domcontentloaded", timeout=45_000)

        qr_hit = await _wait_any(page, bundle.app_state["qr_canvas"], timeout_ms=30_000)
        print(f"[canary] qr_canvas: {'OK -> ' + qr_hit if qr_hit else 'MISSING'}")
        if not qr_hit:
            failures.append("app_state.qr_canvas")

        link_btn_hit = await _wait_any(
            page, bundle.linking_phone_number["link_with_phone_button"], timeout_ms=10_000
        )
        print(
            "[canary] link_with_phone_button: "
            f"{'OK -> ' + link_btn_hit if link_btn_hit else 'MISSING'}"
        )
        if not link_btn_hit:
            failures.append("linking_phone_number.link_with_phone_button")
        else:
            try:
                await page.locator(link_btn_hit).first.click(timeout=10_000)
            except Exception as exc:
                print(f"[canary] link_with_phone_button click failed: {exc}", file=sys.stderr)
                failures.append("linking_phone_number.link_with_phone_button(click)")
            else:
                phone_hit = await _wait_any(
                    page, bundle.linking_phone_number["phone_input"], timeout_ms=10_000
                )
                print(f"[canary] phone_input: {'OK -> ' + phone_hit if phone_hit else 'MISSING'}")
                if not phone_hit:
                    failures.append("linking_phone_number.phone_input")

                next_hit = await _wait_any(
                    page, bundle.linking_phone_number["next_button"], timeout_ms=5_000
                )
                print(f"[canary] next_button: {'OK -> ' + next_hit if next_hit else 'MISSING'}")
                if not next_hit:
                    failures.append("linking_phone_number.next_button")

        if failures:
            await _log_page_diagnostics(page, "[canary]")
        await browser.close()

    if failures:
        print(f"[canary] FAILED selector groups: {', '.join(failures)}", file=sys.stderr)
        return 1
    print("[canary] All unauthenticated WhatsApp Web selectors verified!")
    return 0


async def run_authenticated_canary(
    bundle: SelectorBundle, profile_dir: Path, test_phone: str | None
) -> int:
    from playwright.async_api import async_playwright

    failures: list[str] = []
    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            str(profile_dir),
            headless=True,
            viewport={"width": 1280, "height": 800},
            args=["--use-fake-ui-for-media-stream", "--disable-dev-shm-usage"],
        )
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(bundle.urls["base"], wait_until="domcontentloaded", timeout=45_000)

        logged_in = await _wait_any(page, bundle.app_state["logged_in_markers"], timeout_ms=30_000)
        print(f"[canary-auth] logged_in_markers: {'OK -> ' + logged_in if logged_in else 'MISSING'}")
        if not logged_in:
            failures.append("app_state.logged_in_markers (burner session may have expired)")
        elif test_phone:
            url = bundle.send_url(test_phone)
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            header = await _wait_any(
                page, bundle.chat_and_dial["chat_header_title"], timeout_ms=20_000
            )
            print(f"[canary-auth] chat_header_title: {'OK -> ' + header if header else 'MISSING'}")
            if not header:
                failures.append("chat_and_dial.chat_header_title")

            call_btn = await _wait_any(
                page, bundle.chat_and_dial["voice_call_button"], timeout_ms=10_000
            )
            print(
                f"[canary-auth] voice_call_button: {'OK -> ' + call_btn if call_btn else 'MISSING'}"
            )
            if not call_btn:
                failures.append("chat_and_dial.voice_call_button")

        if failures:
            await _log_page_diagnostics(page, "[canary-auth]")
        await context.close()

    if failures:
        print(f"[canary-auth] FAILED selector groups: {', '.join(failures)}", file=sys.stderr)
        return 1
    print("[canary-auth] Authenticated burner WhatsApp Web selectors verified!")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Live WhatsApp Web selector canary")
    parser.add_argument(
        "--mode", choices=["unauthenticated", "authenticated"], default="unauthenticated"
    )
    parser.add_argument("--profile-dir", type=Path, default=None)
    parser.add_argument("--test-phone", type=str, default=os.environ.get("WHATSAPP_CANARY_TEST_PHONE"))
    args = parser.parse_args()

    bundle = load_selectors()
    if args.mode == "unauthenticated":
        return asyncio.run(run_unauthenticated_canary(bundle))

    profile_dir = args.profile_dir or Path(tempfile.mkdtemp(prefix="wa-canary-"))
    return asyncio.run(run_authenticated_canary(bundle, profile_dir, args.test_phone))


if __name__ == "__main__":
    sys.exit(main())
