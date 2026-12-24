"""Playwright/CDP semantic controller for WhatsApp Web in headless Chromium.

All DOM selectors are loaded from externalized selectors.json so Meta UI tweaks
can be shipped via tiny GitHub Releases without changing call logic.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import re
from pathlib import Path
from typing import Any

from whatsapp_phone.whatsapp.interface import (
    CallAttemptResult,
    WhatsAppCallConnectedEvent,
    WhatsAppCallEndedEvent,
    WhatsAppEvent,
    WhatsAppEventCallback,
    WhatsAppIncomingCallEvent,
    WhatsAppLinkState,
    WhatsAppLinkStateChangedEvent,
    WhatsAppStatus,
)
from whatsapp_phone.whatsapp.selectors import SelectorBundle, load_selectors

logger = logging.getLogger(__name__)


_OBSERVER_JS = r"""
(selectors) => {
  if (window.__wpObserverInstalled) {
    return;
  }
  window.__wpObserverInstalled = true;

  let lastIncomingKey = null;
  let lastCallActive = false;

  const queryFirst = (list) => {
    for (const sel of list || []) {
      try {
        const el = document.querySelector(sel);
        if (el && (el.offsetParent !== null || el.getClientRects().length > 0)) {
          return el;
        }
      } catch (_) {}
    }
    return null;
  };

  const inspect = () => {
    const incoming = queryFirst(selectors.incoming_call_banner);
    if (incoming) {
      const nameEl = queryFirst(selectors.incoming_caller_name);
      const rawName = nameEl && nameEl.textContent ? nameEl.textContent.trim() : '';
      const caller = rawName || 'WhatsApp Caller';
      if (lastIncomingKey !== caller) {
        lastIncomingKey = caller;
        if (typeof window.__wpCallEvent === 'function') {
          window.__wpCallEvent({ type: 'incoming', caller_name: caller });
        }
      }
      return;
    }

    if (lastIncomingKey !== null) {
      lastIncomingKey = null;
      const nowActive = Boolean(queryFirst(selectors.active_call_markers));
      if (!nowActive && typeof window.__wpCallEvent === 'function') {
        window.__wpCallEvent({ type: 'ended', reason: 'missed_or_cancelled' });
        return;
      }
      if (nowActive) {
        lastCallActive = true;
      }
    }

    const active = Boolean(queryFirst(selectors.active_call_markers));
    if (active && !lastCallActive) {
      lastCallActive = true;
      if (typeof window.__wpCallEvent === 'function') {
        window.__wpCallEvent({ type: 'active' });
      }
    } else if (!active && lastCallActive) {
      lastCallActive = false;
      if (typeof window.__wpCallEvent === 'function') {
        window.__wpCallEvent({ type: 'ended', reason: 'call_closed' });
      }
    }
  };

  const observer = new MutationObserver(() => inspect());
  observer.observe(document.documentElement || document.body, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ['aria-label', 'data-testid', 'hidden', 'style', 'class'],
  });
  inspect();
}
"""


class PlaywrightWhatsAppController:
    """Controls WhatsApp Web via Playwright connected over CDP to system Chromium."""

    def __init__(
        self,
        cdp_url: str = "http://127.0.0.1:9222",
        *,
        selectors_path: Path | str | None = None,
        state_dir: Path | str | None = None,
        health_interval_sec: float = 5.0,
    ) -> None:
        self.cdp_url = cdp_url
        self.selectors: SelectorBundle = load_selectors(selectors_path, state_dir=state_dir)
        self.health_interval_sec = health_interval_sec

        self._callback: WhatsAppEventCallback | None = None
        self._playwright: Any = None
        self._browser: Any = None
        self._page: Any = None
        self._link_state = WhatsAppLinkState.DISCONNECTED
        self._cdp_connected = False
        self._last_error: str | None = None
        self._selector_warnings: list[str] = []

        self._running = False
        self._watchdog_task: asyncio.Task[None] | None = None
        self._nav_lock = asyncio.Lock()
        self._last_auto_reload_ts: float = 0.0
        self._loading_since_ts: float | None = None
        self._active_chat_phone: str | None = None
        self._active_chat_title: str | None = None

    def set_event_callback(self, callback: WhatsAppEventCallback) -> None:
        self._callback = callback

    def status(self) -> WhatsAppStatus:
        return WhatsAppStatus(
            link_state=self._link_state,
            cdp_connected=self._cdp_connected,
            last_error=self._last_error,
            selector_source=self.selectors.source,
            selector_warnings=tuple(self._selector_warnings),
        )

    def reload_selectors(self, bundle: SelectorBundle) -> None:
        self.selectors = bundle
        self._selector_warnings.clear()

    async def reload_page(self) -> bool:
        if not self._cdp_connected or self._page is None:
            return False
        async with self._nav_lock:
            try:
                base_url = self.selectors.urls.get("base", "https://web.whatsapp.com/")
                await self._page.goto(base_url, wait_until="domcontentloaded", timeout=25_000)
                await self._install_observer(self._page)
                return True
            except Exception as exc:
                self._last_error = f"reload_page failed: {exc}"
                return False

    async def start(self) -> None:
        self._running = True
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    async def stop(self) -> None:
        self._running = False
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            await asyncio.gather(self._watchdog_task, return_exceptions=True)
            self._watchdog_task = None
        await self._disconnect_cdp()

    async def _watchdog_loop(self) -> None:
        """Maintains CDP connection, clicks 'Use Here', and tracks link state."""
        while self._running:
            try:
                if not self._cdp_connected or self._page is None:
                    await self._connect_cdp()
                if self._page is not None and not self._nav_lock.locked():
                    await self._check_health_and_state()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("WhatsApp CDP watchdog error: %s", exc)
                if not self._nav_lock.locked():
                    await self._disconnect_cdp()
            await asyncio.sleep(self.health_interval_sec)

    async def _connect_cdp(self) -> None:
        from playwright.async_api import async_playwright

        if self._playwright is None:
            self._playwright = await async_playwright().start()

        try:
            self._browser = await self._playwright.chromium.connect_over_cdp(
                self.cdp_url, timeout=10_000
            )
        except Exception as exc:
            self._cdp_connected = False
            self._last_error = f"CDP connect failed: {exc}"
            await self._set_link_state(WhatsAppLinkState.DISCONNECTED)
            return

        contexts = self._browser.contexts
        context = contexts[0] if contexts else await self._browser.new_context()
        pages = context.pages
        page = None
        for candidate in pages:
            if "web.whatsapp.com" in (candidate.url or ""):
                page = candidate
                break
        if page is None:
            page = pages[0] if pages else await context.new_page()

        self._page = page
        self._cdp_connected = True
        self._last_error = None

        await self._bind_dom_observer(page)

        base_url = self.selectors.urls.get("base", "https://web.whatsapp.com/")
        if "web.whatsapp.com" not in (page.url or ""):
            await page.goto(base_url, wait_until="domcontentloaded", timeout=30_000)
            await self._install_observer(page)

    async def _disconnect_cdp(self) -> None:
        self._cdp_connected = False
        self._page = None
        self._active_chat_phone = None
        self._active_chat_title = None
        if self._browser is not None:
            with contextlib.suppress(Exception):
                await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            with contextlib.suppress(Exception):
                await self._playwright.stop()
            self._playwright = None

    async def _bind_dom_observer(self, page: Any) -> None:
        async def _on_dom_event(_source: Any, payload: dict[str, Any]) -> None:
            event_type = payload.get("type")
            if event_type == "incoming":
                caller = str(payload.get("caller_name") or "WhatsApp Caller")
                await self._emit(WhatsAppIncomingCallEvent(caller_name=caller))
            elif event_type == "active":
                await self._emit(WhatsAppCallConnectedEvent())
            elif event_type == "ended":
                reason = str(payload.get("reason") or "ended")
                await self._emit(WhatsAppCallEndedEvent(reason=reason))

        # Already exposed on persistent page across reconnects
        with contextlib.suppress(Exception):
            await page.expose_binding("__wpCallEvent", _on_dom_event)

        page.on("framenavigated", lambda _frame: asyncio.create_task(self._install_observer(page)))
        await self._install_observer(page)

    async def _install_observer(self, page: Any) -> None:
        with contextlib.suppress(Exception):
            await page.evaluate(
                _OBSERVER_JS,
                {
                    "incoming_call_banner": list(
                        self.selectors.call_controls.get("incoming_call_banner", ())
                    ),
                    "incoming_caller_name": list(
                        self.selectors.call_controls.get("incoming_caller_name", ())
                    ),
                    "active_call_markers": list(
                        self.selectors.call_controls.get("active_call_markers", ())
                    ),
                },
            )

    async def _check_health_and_state(self) -> None:
        assert self._page is not None
        # Ping JS runtime to catch frozen renderer tabs and detect Chromium offline error pages
        page_info: dict[str, Any] = await asyncio.wait_for(
            self._page.evaluate(
                """() => ({
                    href: window.location.href || '',
                    isErrorPage: Boolean(document.querySelector('#main-frame-error, .neterror')),
                })"""
            ),
            timeout=4.0,
        )
        href = str(page_info.get("href", ""))
        is_error_page = bool(page_info.get("isErrorPage")) or href.startswith("chrome-error://")
        now = asyncio.get_running_loop().time()

        if is_error_page or ("web.whatsapp.com" not in href):
            self._loading_since_ts = None
            await self._set_link_state(WhatsAppLinkState.LOADING)
            if now - self._last_auto_reload_ts >= 15.0:
                self._last_auto_reload_ts = now
                logger.warning(
                    "WhatsApp tab on error/blank page (%s); auto-reloading web.whatsapp.com",
                    href,
                )
                base_url = self.selectors.urls.get("base", "https://web.whatsapp.com/")
                with contextlib.suppress(Exception):
                    await self._page.goto(base_url, wait_until="domcontentloaded", timeout=25_000)
                    await self._install_observer(self._page)
            return

        await self._install_observer(self._page)

        # Single fast JS probe (~3ms) to check logged-in state without burning
        # ~1s of Playwright locator timeouts on Chromium's main thread every 5s.
        probe: dict[str, bool] = await asyncio.wait_for(
            self._page.evaluate(
                """({loggedIn, nux, qr}) => {
                    const anyVis = (sels) => {
                        for (const s of sels || []) {
                            try {
                                const el = document.querySelector(s);
                                if (
                                    el &&
                                    (el.offsetParent !== null || el.getClientRects().length > 0)
                                ) {
                                    return true;
                                }
                            } catch (_) {}
                        }
                        return false;
                    };
                    const hasUseHere = [...document.querySelectorAll("button, div[role='button']")]
                        .some(el => {
                            const r = el.getBoundingClientRect();
                            return (
                                r.width > 0 &&
                                r.height > 0 &&
                                /use here/i.test(el.innerText || "")
                            );
                        });
                    return {
                        useHere: hasUseHere,
                        nux: anyVis(nux),
                        loggedIn: anyVis(loggedIn),
                        qr: anyVis(qr),
                    };
                }""",
                {
                    "loggedIn": list(self.selectors.app_state.get("logged_in_markers", ())),
                    "nux": list(self.selectors.app_state.get("nux_close_button", ())),
                    "qr": list(self.selectors.app_state.get("qr_canvas", ())),
                },
            ),
            timeout=4.0,
        )

        # Auto-recover from "WhatsApp is open in another window -> Use Here"
        if probe.get("useHere"):
            use_here = await self._first_visible(
                self.selectors.app_state.get("use_here_button", ()), timeout_ms=250
            )
            if use_here is not None:
                logger.warning("Detected WhatsApp Web 'Use Here' conflict; auto-claiming session")
                await self._set_link_state(WhatsAppLinkState.CONFLICT_USE_HERE)
                await use_here.click()
                return

        # Dismiss one-time WhatsApp Web VoIP calling NUX popup if shown
        if probe.get("nux"):
            nux_close = await self._first_visible(
                self.selectors.app_state.get("nux_close_button", ()), timeout_ms=200
            )
            if nux_close is not None:
                logger.info("Dismissing WhatsApp Web VoIP NUX popup")
                with contextlib.suppress(Exception):
                    await nux_close.click()

        if probe.get("loggedIn"):
            self._loading_since_ts = None
            await self._dismiss_blocking_overlays()
            await self._set_link_state(WhatsAppLinkState.LINKED)
            return

        if probe.get("qr") or await self._first_visible(
            self.selectors.linking_phone_number.get("link_with_phone_button", ()), timeout_ms=250
        ):
            self._loading_since_ts = None
            await self._set_link_state(WhatsAppLinkState.NEEDS_LINK)
            return

        if self._loading_since_ts is None:
            self._loading_since_ts = now
        elif now - self._loading_since_ts >= 60.0 and now - self._last_auto_reload_ts >= 60.0:
            self._last_auto_reload_ts = now
            self._loading_since_ts = now
            logger.warning("WhatsApp Web stuck in loading state for >60s; auto-reloading")
            base_url = self.selectors.urls.get("base", "https://web.whatsapp.com/")
            with contextlib.suppress(Exception):
                await self._page.goto(base_url, wait_until="domcontentloaded", timeout=25_000)
                await self._install_observer(self._page)

        await self._set_link_state(WhatsAppLinkState.LOADING)

    async def place_voice_call(self, e164_phone: str) -> CallAttemptResult:
        if not self._cdp_connected or self._page is None:
            return CallAttemptResult.FAILED
        if self._link_state != WhatsAppLinkState.LINKED:
            return CallAttemptResult.NOT_LINKED

        t0 = asyncio.get_running_loop().time()
        async with self._nav_lock:
            try:
                await self._dismiss_blocking_overlays()

                # 1. Instant path (~0.1s): chat for this exact number is already open
                try:
                    if await self._try_click_already_open_chat(e164_phone):
                        dt = asyncio.get_running_loop().time() - t0
                        logger.info(
                            "Placed WhatsApp voice call to %s in %.2fs (same_chat)",
                            e164_phone,
                            dt,
                        )
                        return CallAttemptResult.RINGING
                except Exception as exc:
                    logger.warning("same_chat fast dial failed (%s); trying New chat", exc)

                # 2. Fast in-SPA path (~1-2s): open via New chat search without reloading page
                try:
                    if await self._try_fast_new_chat_dial(e164_phone):
                        dt = asyncio.get_running_loop().time() - t0
                        logger.info(
                            "Placed WhatsApp voice call to %s in %.2fs (fast_new_chat)",
                            e164_phone,
                            dt,
                        )
                        return CallAttemptResult.RINGING
                except Exception as exc:
                    logger.warning(
                        "fast_new_chat dial failed (%s); falling back to URL dial", exc
                    )
                    await self._close_new_chat_drawer()

                # 3. Authoritative fallback (~8-10s): full URL navigation
                #    Handles unsaved/invalid numbers and survives New Chat UI changes.
                return await self._place_voice_call_via_url(e164_phone, t0=t0)
            except Exception as exc:
                self._last_error = f"place_voice_call failed: {exc}"
                logger.exception("place_voice_call failed for %s", e164_phone)
                return CallAttemptResult.FAILED

    async def _current_chat_header_title(self) -> str:
        if self._page is None:
            return ""
        sels = list(self.selectors.chat_and_dial.get("chat_header_title", ()))
        if not sels:
            return ""
        try:
            title: str = await self._page.evaluate(
                """(selectors) => {
                    for (const sel of selectors) {
                        const el = document.querySelector(sel);
                        if (!el) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        const txt = (el.getAttribute("title") || el.innerText || "").trim();
                        if (txt) return txt;
                    }
                    return "";
                }""",
                sels,
            )
            return title
        except Exception:
            return ""

    async def _dismiss_nux_if_present(self) -> None:
        await self._dismiss_blocking_overlays()

    async def _dismiss_blocking_overlays(self) -> None:
        """Fast (~3ms when clear) dismissal of non-call WhatsApp modal overlays & NUX popups."""
        if self._page is None:
            return
        nux_sels = list(self.selectors.app_state.get("nux_close_button", ()))
        call_guard_sels = list(
            self.selectors.call_controls.get("accept_call_button", ())
        ) + list(self.selectors.call_controls.get("active_call_markers", ()))
        try:
            action: str = await self._page.evaluate(
                """({nuxSels, callGuardSels}) => {
                    const isVis = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    };
                    for (const sel of nuxSels) {
                        const el = document.querySelector(sel);
                        if (isVis(el)) {
                            el.click();
                            return "nux_clicked";
                        }
                    }
                    const overlay = document.querySelector("[data-wds-dialog-overlay='true']");
                    if (!isVis(overlay)) return "none";
                    for (const sel of callGuardSels) {
                        if (isVis(document.querySelector(sel))) return "call_active";
                    }
                    const btns = [...overlay.querySelectorAll("button")];
                    const match = btns.find(b =>
                        isVis(b) && /^(close|continue|ok|not now|cancel)$/i.test(
                            (b.getAttribute("aria-label") || b.innerText || "").trim()
                        )
                    ) || btns.find(b =>
                        b.getAttribute("tabindex") === "-1" &&
                        b.getAttribute("aria-hidden") === "true"
                    );
                    if (match) {
                        match.click();
                        return "overlay_clicked";
                    }
                    return "overlay_escape";
                }""",
                {"nuxSels": nux_sels, "callGuardSels": call_guard_sels},
            )
        except Exception:
            return

        if action in {"nux_clicked", "overlay_clicked"}:
            logger.info("Dismissed blocking WhatsApp overlay (%s)", action)
            await asyncio.sleep(0.1)
        elif action == "overlay_escape":
            logger.info("Dismissing blocking WhatsApp overlay via Escape")
            with contextlib.suppress(Exception):
                await self._page.keyboard.press("Escape")
                await asyncio.sleep(0.1)

    async def _try_click_already_open_chat(self, e164_phone: str) -> bool:
        if (
            self._page is None
            or self._active_chat_phone != e164_phone
            or not self._active_chat_title
        ):
            return False
        current_title = await self._current_chat_header_title()
        if not current_title or current_title != self._active_chat_title:
            return False
        call_btn = await self._wait_any_visible_selector(
            self.selectors.chat_and_dial.get("voice_call_button", ()),
            timeout_ms=250,
        )
        if call_btn is None:
            return False
        self._clear_selector_warning("voice_call_button")
        await call_btn.click(timeout=3000)
        return True

    async def _close_new_chat_drawer(self) -> None:
        if self._page is None:
            return
        with contextlib.suppress(Exception):
            await self._page.keyboard.press("Escape")
            await asyncio.sleep(0.05)
            await self._page.keyboard.press("Escape")

    async def _try_fast_new_chat_dial(self, e164_phone: str) -> bool:
        """Open a contact in the already-loaded SPA via New chat search (~1-2s)."""
        if self._page is None:
            return False

        search_sels = list(self.selectors.chat_and_dial.get("new_chat_search_input", ()))
        new_chat_sels = list(self.selectors.chat_and_dial.get("new_chat_button", ()))
        header_sels = list(self.selectors.chat_and_dial.get("chat_header_title", ()))
        call_sels = list(self.selectors.chat_and_dial.get("voice_call_button", ()))
        if not search_sels or not new_chat_sels:
            return False

        prev_title = await self._current_chat_header_title()

        # Instant DOM check whether New chat search box is already open
        search_input = await self._wait_any_visible_selector(tuple(search_sels), timeout_ms=0)
        if search_input is None:
            new_chat_btn = await self._wait_any_visible_selector(
                tuple(new_chat_sels), timeout_ms=600
            )
            if new_chat_btn is None:
                return False
            await new_chat_btn.click(timeout=2000)
            search_input = await self._wait_any_visible_selector(
                tuple(search_sels), timeout_ms=1500
            )
            if search_input is None:
                await self._close_new_chat_drawer()
                return False

        await search_input.fill(e164_phone)

        selected_title = ""
        found_target = False
        no_results_since: float | None = None
        target_digits = _digits_only(e164_phone)
        deadline = asyncio.get_running_loop().time() + 2.0

        while asyncio.get_running_loop().time() < deadline:
            try:
                probe: dict[str, Any] = await self._page.evaluate(
                    """({targetDigits}) => {
                        for (const prev of document.querySelectorAll('[data-wp-dial-target]')) {
                            prev.removeAttribute('data-wp-dial-target');
                        }
                        const isVis = (el) => {
                            if (!el) return false;
                            const r = el.getBoundingClientRect();
                            return r.width > 0 && r.height > 0;
                        };
                        const inDrawer = (el) => {
                            const r = el.getBoundingClientRect();
                            return r.width > 0 && r.height > 0 && r.left < 460 && r.top > 100;
                        };
                        const items = [...document.querySelectorAll("div[role=listitem]")]
                            .filter(inDrawer);
                        const staticRe =
                            /^(new group|new contact|new community|new call|new broadcast)$/i;
                        const headerRe = new RegExp(
                            "^(contacts on whatsapp|not in your contacts|frequently contacted|" +
                            "search results|chats|messages|other contacts|contacts|#|#?[a-z])$",
                            "i",
                        );
                        const texts = items.map(el => (el.innerText || "").trim());
                        const hasStatic = texts.some(t =>
                            /^(new group|new contact|new community)/i.test(t)
                        );
                        if (hasStatic) {
                            return {status: "waiting"};
                        }

                        // Wait if WhatsApp is still searching outside local contacts
                        const progressNodes = document.querySelectorAll(
                            "div, span, [role='progressbar']"
                        );
                        const searching = [...progressNodes]
                            .some(el => {
                                if (!inDrawer(el)) return false;
                                if (el.getAttribute("role") === "progressbar") return true;
                                const txt = (el.textContent || "").trim();
                                return /^looking (outside|for)/i.test(txt) && txt.length < 80;
                            });
                        if (searching) {
                            return {status: "waiting"};
                        }

                        // Detect explicit "No results found" state to bail out early
                        const noRes = [...document.querySelectorAll("div, span")]
                            .some(el => {
                                if (!inDrawer(el)) return false;
                                const txt = (el.textContent || "").trim();
                                return /^no (results|contacts|chats)/i.test(txt) && txt.length < 80;
                            });
                        if (noRes && items.length === 0) {
                            return {status: "no_results"};
                        }

                        const candidates = [];
                        for (const el of items) {
                            const txt = (el.innerText || "").trim();
                            if (!txt) continue;
                            const firstLine = txt.split(/\\r?\\n/)[0].trim();
                            if (
                                !firstLine ||
                                staticRe.test(firstLine) ||
                                headerRe.test(firstLine)
                            ) {
                                continue;
                            }
                            const r = el.getBoundingClientRect();
                            const chatBtn = [...el.querySelectorAll("button, div[role='button']")]
                                .find(b => isVis(b) && /^chat$/i.test((b.innerText || "").trim()));
                            const hasContactUi = Boolean(
                                chatBtn ||
                                el.querySelector("img, [role='button'], span[title]")
                            );
                            if (!hasContactUi && r.height < 50) {
                                continue;
                            }
                            const digits = txt.replace(/\\D+/g, "");
                            const tail7 = targetDigits.length >= 7 ? targetDigits.slice(-7) : "";
                            const digitMatch = Boolean(
                                targetDigits && digits && (
                                    digits.includes(targetDigits) ||
                                    (tail7 && digits.includes(tail7))
                                )
                            );
                            candidates.push({
                                el: chatBtn || el,
                                title: firstLine,
                                digitMatch,
                            });
                        }

                        if (candidates.length === 0) {
                            return {status: noRes ? "no_results" : "waiting"};
                        }
                        if (candidates.length > 3) {
                            const exact = candidates.find(c => c.digitMatch);
                            if (!exact) return {status: "waiting"};
                            exact.el.setAttribute("data-wp-dial-target", "1");
                            return {status: "found", title: exact.title};
                        }
                        const chosen = candidates.find(c => c.digitMatch) || candidates[0];
                        chosen.el.setAttribute("data-wp-dial-target", "1");
                        return {status: "found", title: chosen.title};
                    }""",
                    {"targetDigits": target_digits},
                )
            except Exception:
                break

            status = str(probe.get("status", "waiting"))
            if status == "found":
                found_target = True
                selected_title = str(probe.get("title", "")).strip()
                break
            if status == "no_results":
                now_ts = asyncio.get_running_loop().time()
                if no_results_since is None:
                    no_results_since = now_ts
                elif now_ts - no_results_since >= 0.35:
                    logger.info(
                        "Fast New chat search returned no results for %s; falling back to URL dial",
                        e164_phone,
                    )
                    await self._close_new_chat_drawer()
                    return False
            else:
                no_results_since = None

            await asyncio.sleep(0.04)

        if not found_target:
            logger.info(
                "Fast New chat search found no direct match for %s; falling back to URL dial",
                e164_phone,
            )
            await self._close_new_chat_drawer()
            return False

        await self._page.locator("[data-wp-dial-target='1']").first.click(timeout=2000)

        # Single fast JS poll waiting for drawer close + header swap + Voice call button
        swap_deadline = asyncio.get_running_loop().time() + 2.5
        while asyncio.get_running_loop().time() < swap_deadline:
            state: dict[str, Any] = await self._page.evaluate(
                """({searchSels, headerSels, callSels}) => {
                    const isVis = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    };
                    const drawerOpen = searchSels.some(s => {
                        try { return isVis(document.querySelector(s)); } catch (_) { return false; }
                    });
                    let title = "";
                    for (const s of headerSels) {
                        try {
                            const el = document.querySelector(s);
                            if (isVis(el)) {
                                const t = (el.getAttribute("title") || el.innerText || "").trim();
                                if (t) { title = t; break; }
                            }
                        } catch (_) {}
                    }
                    let callSel = null;
                    for (const s of callSels) {
                        try {
                            if (isVis(document.querySelector(s))) { callSel = s; break; }
                        } catch (_) {}
                    }
                    return {drawerOpen, title, callSel};
                }""",
                {"searchSels": search_sels, "headerSels": header_sels, "callSels": call_sels},
            )
            cur_title = str(state.get("title", ""))
            call_sel = state.get("callSel")
            title_matches = bool(cur_title) and (
                cur_title == selected_title
                or (cur_title != prev_title)
                or _digits_only(cur_title) == target_digits
            )
            if not state.get("drawerOpen") and title_matches and call_sel:
                self._clear_selector_warning("voice_call_button")
                await self._page.locator(str(call_sel)).first.click(timeout=2500)
                self._active_chat_phone = e164_phone
                self._active_chat_title = cur_title
                return True
            await asyncio.sleep(0.04)

        await self._close_new_chat_drawer()
        return False

    async def _place_voice_call_via_url(self, e164_phone: str, *, t0: float) -> CallAttemptResult:
        assert self._page is not None
        url = self.selectors.send_url(e164_phone)
        await self._page.goto(url, wait_until="domcontentloaded", timeout=35_000)
        await self._install_observer(self._page)

        call_sels = list(self.selectors.chat_and_dial.get("voice_call_button", ()))
        nux_sels = list(self.selectors.app_state.get("nux_close_button", ()))
        call_guard_sels = list(
            self.selectors.call_controls.get("accept_call_button", ())
        ) + list(self.selectors.call_controls.get("active_call_markers", ()))

        deadline = asyncio.get_running_loop().time() + 30.0
        while asyncio.get_running_loop().time() < deadline:
            probe: dict[str, Any] = await self._page.evaluate(
                """({callSels, nuxSels, callGuardSels}) => {
                    const isVis = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    };
                    for (const sel of nuxSels) {
                        try {
                            const el = document.querySelector(sel);
                            if (isVis(el)) { el.click(); return {status: "dismissed"}; }
                        } catch (_) {}
                    }
                    const invalidRe =
                        /invalid|(?:isn['\u2019]t|is not|not)\s+(?:registered\s+)?on\s+whatsapp/i;
                    const clickDialogOk = (root) => {
                        const okBtn = [...root.querySelectorAll("button")].find(
                            b => isVis(b) && /^(ok|close)$/i.test(
                                (b.getAttribute("aria-label") || b.innerText || "").trim()
                            )
                        );
                        if (okBtn) okBtn.click();
                    };
                    const dlgNodes = document.querySelectorAll(
                        "div[role='dialog'], div[role='alertdialog'], " +
                        "div[data-animate-modal-popup='true']"
                    );
                    const dialogs = [...dlgNodes].filter(isVis);
                    for (const dlg of dialogs) {
                        const txt = (dlg.innerText || "").trim();
                        if (invalidRe.test(txt)) {
                            clickDialogOk(dlg);
                            return {status: "invalid"};
                        }
                    }
                    const overlay = document.querySelector("[data-wds-dialog-overlay='true']");
                    if (isVis(overlay)) {
                        const overlayTxt = (overlay.innerText || "").trim();
                        if (invalidRe.test(overlayTxt)) {
                            clickDialogOk(overlay);
                            return {status: "invalid"};
                        }
                        const callActive = callGuardSels.some(s => {
                            try {
                                return isVis(document.querySelector(s));
                            } catch (_) {
                                return false;
                            }
                        });
                        if (!callActive) {
                            const btns = [...overlay.querySelectorAll("button")];
                            const match = btns.find(b =>
                                isVis(b) && /^(close|continue|ok|not now|cancel)$/i.test(
                                    (b.getAttribute("aria-label") || b.innerText || "").trim()
                                )
                            ) || btns.find(b =>
                                b.getAttribute("tabindex") === "-1" &&
                                b.getAttribute("aria-hidden") === "true"
                            );
                            if (match) { match.click(); return {status: "dismissed"}; }
                            return {status: "overlay_escape"};
                        }
                    }
                    let unsupportedCallSel = false;
                    for (const sel of callSels) {
                        try {
                            if (isVis(document.querySelector(sel))) {
                                return {status: "call_ready", callSel: sel};
                            }
                        } catch (_) {
                            unsupportedCallSel = true;
                        }
                    }
                    return {status: "waiting", hasDialog: dialogs.length > 0, unsupportedCallSel};
                }""",
                {"callSels": call_sels, "nuxSels": nux_sels, "callGuardSels": call_guard_sels},
            )

            status = str(probe.get("status", "waiting"))
            if status == "invalid":
                return CallAttemptResult.NOT_ON_WHATSAPP
            if status == "overlay_escape":
                with contextlib.suppress(Exception):
                    await self._page.keyboard.press("Escape")
                await asyncio.sleep(0.05)
                continue
            if status == "dismissed":
                await asyncio.sleep(0.05)
                continue
            if status == "call_ready" and probe.get("callSel"):
                self._clear_selector_warning("voice_call_button")
                await self._page.locator(str(probe["callSel"])).first.click(timeout=3000)
                self._active_chat_phone = e164_phone
                self._active_chat_title = await self._current_chat_header_title()
                dt = asyncio.get_running_loop().time() - t0
                logger.info(
                    "Placed WhatsApp voice call to %s in %.2fs (url_fallback)",
                    e164_phone,
                    dt,
                )
                return CallAttemptResult.RINGING

            if probe.get("unsupportedCallSel"):
                call_btn = await self._first_visible(
                    self.selectors.chat_and_dial.get("voice_call_button", ()),
                    timeout_ms=200,
                )
                if call_btn is not None:
                    self._clear_selector_warning("voice_call_button")
                    await call_btn.click(timeout=3000)
                    self._active_chat_phone = e164_phone
                    self._active_chat_title = await self._current_chat_header_title()
                    dt = asyncio.get_running_loop().time() - t0
                    logger.info(
                        "Placed WhatsApp voice call to %s in %.2fs (url_fallback)",
                        e164_phone,
                        dt,
                    )
                    return CallAttemptResult.RINGING

            if probe.get("hasDialog"):
                invalid = await self._first_visible(
                    self.selectors.chat_and_dial.get("invalid_number_dialog", ()),
                    timeout_ms=150,
                )
                if invalid is not None:
                    ok_btn = await self._first_visible(
                        self.selectors.chat_and_dial.get("dialog_ok_button", ()),
                        timeout_ms=300,
                    )
                    if ok_btn is not None:
                        await ok_btn.click()
                    return CallAttemptResult.NOT_ON_WHATSAPP

            await asyncio.sleep(0.05)

        header_title = await self._current_chat_header_title()
        logger.warning(
            "Timed out waiting for voice_call_button for %s (open_chat_header=%r)",
            e164_phone,
            header_title,
        )
        self._record_selector_warning("voice_call_button")
        return CallAttemptResult.FAILED

    async def answer_incoming_call(self) -> bool:
        ok = await self._click_any(self.selectors.call_controls.get("accept_call_button", ()))
        logger.info("WhatsApp answer_incoming_call click -> %s", ok)
        return ok

    async def decline_incoming_call(self) -> bool:
        ok = await self._click_any(self.selectors.call_controls.get("decline_call_button", ()))
        logger.info("WhatsApp decline_incoming_call click -> %s", ok)
        return ok

    async def end_call(self) -> bool:
        ok = await self._click_any(self.selectors.call_controls.get("end_call_button", ()))
        logger.info("WhatsApp end_call click -> %s", ok)
        return ok

    async def set_muted(self, muted: bool) -> bool:
        # Click mute toggle if button label does not match desired state
        if self._page is None:
            return False
        btn = await self._first_visible(
            self.selectors.call_controls.get("mute_call_button", ()), timeout_ms=500
        )
        if btn is None:
            return False
        label = (await btn.get_attribute("aria-label") or "").lower()
        is_currently_muted = "unmute" in label
        if is_currently_muted != muted:
            await btn.click()
        return True

    async def request_phone_pairing_code(self, e164_phone: str) -> str:
        """Drive WhatsApp Web's 'Link with phone number' flow and return the 8-char code."""
        if not self._cdp_connected or self._page is None:
            raise RuntimeError("WhatsApp browser is not connected")

        async with self._nav_lock:
            base_url = self.selectors.urls.get("base", "https://web.whatsapp.com/")
            if "web.whatsapp.com" not in (self._page.url or ""):
                await self._page.goto(base_url, wait_until="domcontentloaded", timeout=20_000)

            link_btn = await self._first_visible(
                self.selectors.linking_phone_number.get("link_with_phone_button", ()),
                timeout_ms=8000,
            )
            if link_btn is not None:
                await link_btn.click()

            phone_input = await self._first_visible(
                self.selectors.linking_phone_number.get("phone_input", ()),
                timeout_ms=8000,
            )
            if phone_input is None:
                raise RuntimeError("Could not locate WhatsApp phone number input field")

            await phone_input.click()
            await phone_input.fill("")
            await phone_input.fill(e164_phone)

            next_btn = await self._first_visible(
                self.selectors.linking_phone_number.get("next_button", ()),
                timeout_ms=5000,
            )
            if next_btn is None:
                raise RuntimeError("Could not locate WhatsApp 'Next' button")
            await next_btn.click()

            container = await self._first_visible(
                self.selectors.linking_phone_number.get("pairing_code_container", ()),
                timeout_ms=15_000,
            )
            if container is None:
                raise RuntimeError("Timed out waiting for WhatsApp 8-character pairing code")

            data_code = await container.get_attribute("data-link-code")
            raw_text = data_code or (await container.inner_text())
            chars = re.sub(r"[^A-Za-z0-9]", "", raw_text).upper()
            if len(chars) < 8:
                raise RuntimeError(f"Unexpected pairing code output: {json.dumps(raw_text)}")
            return f"{chars[:4]}-{chars[4:8]}"

    async def get_qr_code_png(self) -> bytes | None:
        if not self._cdp_connected or self._page is None:
            return None
        if self._link_state == WhatsAppLinkState.LINKED:
            return None

        reload_btn = await self._first_visible(
            self.selectors.app_state.get("qr_reload_button", ()), timeout_ms=200
        )
        if reload_btn is not None:
            try:
                await reload_btn.click()
                await asyncio.sleep(0.5)
            except Exception:
                pass

        # Fast path: extract raw QR token from div[data-ref] and render PNG in Python
        # (avoids slow/flaky software-composited canvas screenshots under Xvfb)
        for sel in self.selectors.app_state.get("qr_container_data_ref", ()):
            try:
                ref_val = await self._page.locator(sel).first.get_attribute(
                    "data-ref", timeout=800
                )
                if ref_val:
                    rendered = _render_qr_png(ref_val)
                    if rendered is not None:
                        return rendered
            except Exception:
                continue

        canvas = await self._first_visible(
            self.selectors.app_state.get("qr_canvas", ()), timeout_ms=2500
        )
        if canvas is None:
            return None
        png: bytes = await canvas.screenshot(type="png")
        return png

    async def _wait_any_visible_selector(
        self,
        selectors: tuple[str, ...],
        *,
        timeout_ms: int = 1000,
        poll_interval_sec: float = 0.03,
    ) -> Any:
        """Poll all CSS selectors simultaneously in one fast JS pass (~2ms per check)."""
        if self._page is None or not selectors:
            return None
        sels = list(selectors)
        deadline = asyncio.get_running_loop().time() + max(0.0, timeout_ms / 1000.0)
        while True:
            try:
                res: dict[str, Any] = await self._page.evaluate(
                    """(selectors) => {
                        let unsupported = false;
                        for (const sel of selectors) {
                            try {
                                const el = document.querySelector(sel);
                                if (!el) continue;
                                const r = el.getBoundingClientRect();
                                if (r.width > 0 && r.height > 0) {
                                    return {matched: sel, unsupported: false};
                                }
                            } catch (_) {
                                unsupported = true;
                            }
                        }
                        return {matched: null, unsupported};
                    }""",
                    sels,
                )
            except Exception:
                return None

            matched = res.get("matched")
            if matched:
                return self._page.locator(str(matched)).first
            if res.get("unsupported"):
                return await self._first_visible(selectors, timeout_ms=max(100, timeout_ms))
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(poll_interval_sec)

    async def _first_visible(self, selectors: tuple[str, ...], *, timeout_ms: int = 1000) -> Any:
        if self._page is None or not selectors:
            return None
        per_selector = max(100, timeout_ms // max(1, len(selectors)))
        for sel in selectors:
            try:
                locator = self._page.locator(sel).first
                if await locator.is_visible(timeout=per_selector):
                    return locator
            except Exception:
                continue
        return None

    async def _click_any(self, selectors: tuple[str, ...]) -> bool:
        target = await self._first_visible(selectors, timeout_ms=1500)
        if target is None:
            return False
        try:
            await target.click(timeout=3000)
            return True
        except Exception as exc:
            logger.warning("Normal click failed (%s); retrying with force=True", exc)
            try:
                await target.click(force=True, timeout=2000)
                return True
            except Exception as force_exc:
                logger.warning("Force click also failed: %s", force_exc)
                return False

    def _record_selector_warning(self, name: str) -> None:
        msg = f"Selector group '{name}' did not match live WhatsApp Web DOM"
        if msg not in self._selector_warnings:
            self._selector_warnings.append(msg)
            logger.warning(msg)

    def _clear_selector_warning(self, name: str) -> None:
        prefix = f"Selector group '{name}'"
        self._selector_warnings = [w for w in self._selector_warnings if not w.startswith(prefix)]

    async def _set_link_state(self, state: WhatsAppLinkState) -> None:
        if state != self._link_state:
            self._link_state = state
            await self._emit(WhatsAppLinkStateChangedEvent(state=state))

    async def _emit(self, event: WhatsAppEvent) -> None:
        if self._callback is not None:
            try:
                await self._callback(event)
            except Exception:
                logger.exception("Error dispatching WhatsApp event %r", event)


def _digits_only(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def _render_qr_png(data: str) -> bytes | None:
    try:
        import qrcode
    except ImportError:
        return None
    img = qrcode.make(data)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
