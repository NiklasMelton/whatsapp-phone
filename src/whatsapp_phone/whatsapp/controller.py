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
import urllib.error
import urllib.request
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
  window.__wpSelectors = selectors;
  if (window.__wpObserverVersion === 4) {
    return;
  }
  if (window.__wpObserver && typeof window.__wpObserver.disconnect === 'function') {
    window.__wpObserver.disconnect();
  }
  window.__wpObserverVersion = 4;
  window.__wpObserverInstalled = true;

  let lastIncomingKey = null;
  let lastIncomingIsVideo = false;
  let lastCallActive = false;
  let endedTimer = null;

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

  const cancelEndedTimer = () => {
    if (endedTimer !== null) {
      clearTimeout(endedTimer);
      endedTimer = null;
    }
  };

  const detectIncomingVideo = (cur, incomingEl) => {
    if (queryFirst(cur.incoming_video_call_markers)) {
      return true;
    }
    const container =
      queryFirst([
        "[data-testid='voip-container-lobby']",
        "[data-testid='voip-container-incoming-video-call']",
        "[data-testid='voip-container-audio-call']",
      ]) ||
      (incomingEl &&
        typeof incomingEl.closest === 'function' &&
        incomingEl.closest(
          "[role='dialog'], [data-testid^='voip-container'], [data-testid='incoming-call-banner']"
        )) ||
      incomingEl;
    if (!container) return false;
    const ariaLabel = (container.getAttribute && container.getAttribute('aria-label')) || '';
    const text = container.innerText || '';
    return /video\s+call/i.test(`${ariaLabel} ${text}`);
  };

  const inspect = () => {
    const cur = window.__wpSelectors || {};
    const incoming = queryFirst(cur.incoming_call_banner);
    if (incoming) {
      cancelEndedTimer();
      const nameEl = queryFirst(cur.incoming_caller_name);
      const rawName = nameEl && nameEl.textContent ? nameEl.textContent.trim() : '';
      const caller = rawName || 'WhatsApp Caller';
      const isVideo = detectIncomingVideo(cur, incoming);
      if (lastIncomingKey !== caller || (isVideo && !lastIncomingIsVideo)) {
        lastIncomingKey = caller;
        lastIncomingIsVideo = isVideo;
        if (typeof window.__wpCallEvent === 'function') {
          window.__wpCallEvent({ type: 'incoming', caller_name: caller, is_video: isVideo });
        }
      }
      return;
    }

    const active = Boolean(queryFirst(cur.active_call_markers));
    if (active) {
      cancelEndedTimer();
      if (lastIncomingKey !== null) {
        lastIncomingKey = null;
        lastIncomingIsVideo = false;
        lastCallActive = true;
        return;
      }
      if (!lastCallActive) {
        lastCallActive = true;
        if (typeof window.__wpCallEvent === 'function') {
          window.__wpCallEvent({ type: 'active' });
        }
      }
      return;
    }

    // Debounce call-ended emission so brief React remounts (e.g. incoming video
    // call card transition or Accept -> active video call swap) do not drop the call.
    if (lastIncomingKey !== null || lastCallActive) {
      if (endedTimer === null) {
        const reason = lastIncomingKey !== null ? 'missed_or_cancelled' : 'call_closed';
        endedTimer = setTimeout(() => {
          endedTimer = null;
          const latest = window.__wpSelectors || {};
          if (
            queryFirst(latest.incoming_call_banner) ||
            queryFirst(latest.active_call_markers)
          ) {
            inspect();
            return;
          }
          lastIncomingKey = null;
          lastIncomingIsVideo = false;
          lastCallActive = false;
          if (typeof window.__wpCallEvent === 'function') {
            window.__wpCallEvent({ type: 'ended', reason });
          }
        }, 900);
      }
    }
  };

  const observer = new MutationObserver(() => inspect());
  window.__wpObserver = observer;
  observer.observe(document.documentElement || document.body, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ['aria-label', 'data-testid', 'hidden', 'style', 'class'],
  });
  inspect();
}
"""


def _cdp_http_request(url: str, *, method: str, timeout: float = 2.0) -> bytes:
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return bytes(resp.read())


def _unstick_cdp_pages_sync(cdp_url: str, *, replace_all: bool = False) -> int:
    """Replace stuck/uncommitted Chromium tabs with `about:blank` over DevTools HTTP."""
    base = cdp_url.rstrip("/")
    try:
        raw = _cdp_http_request(f"{base}/json/list", method="GET", timeout=2.0)
        targets = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return 0
    if not isinstance(targets, list):
        return 0

    page_targets = [
        t
        for t in targets
        if isinstance(t, dict) and t.get("type") == "page" and str(t.get("id") or "").strip()
    ]
    stuck_ids: list[str] = []
    has_blank = False
    for target in page_targets:
        tid = str(target.get("id") or "").strip()
        url = str(target.get("url") or "").strip()
        title = str(target.get("title") or "").strip()
        if url == "about:blank":
            has_blank = True
            continue
        if replace_all or title == "":
            stuck_ids.append(tid)

    if not stuck_ids:
        return 0

    if not has_blank:
        created_blank = False
        for method in ("PUT", "GET"):
            try:
                _cdp_http_request(f"{base}/json/new?about:blank", method=method, timeout=2.0)
                created_blank = True
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 405:
                    continue
                break
            except Exception:
                break
        if not created_blank and len(stuck_ids) >= len(page_targets):
            return 0

    closed = 0
    for tid in stuck_ids:
        for method in ("GET", "PUT"):
            try:
                _cdp_http_request(f"{base}/json/close/{tid}", method=method, timeout=2.0)
                closed += 1
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 405:
                    continue
                break
            except Exception:
                break
    return closed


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
        self._incoming_prep_task: asyncio.Task[None] | None = None
        self._post_answer_cleanup_task: asyncio.Task[None] | None = None
        self._nav_lock = asyncio.Lock()
        self._call_action_depth: int = 0
        self._last_dial_click_ts: float = 0.0
        self._last_auto_reload_ts: float = 0.0
        self._loading_since_ts: float | None = None
        self._cdp_timeout_streak: int = 0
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

    async def disconnect_account(self) -> bool:
        """Log out / unlink the currently linked WhatsApp Web account.

        First attempts a graceful UI logout so WhatsApp revokes the linked device on the
        phone immediately, then falls back to clearing browser origin storage/cookies and
        reloading WhatsApp Web so unlinking always succeeds even if Meta tweaks menu DOM.
        """
        if not self._cdp_connected or self._page is None:
            return False

        self._cancel_background_call_tasks()
        async with self._nav_lock:
            page = self._page
            if page is None:
                return False

            base_url = self.selectors.urls.get("base", "https://web.whatsapp.com/")
            logged_in_sels = self.selectors.app_state.get("logged_in_markers", ())
            qr_sels = self.selectors.app_state.get("qr_canvas", ())
            phone_link_sels = self.selectors.linking_phone_number.get(
                "link_with_phone_button", ()
            )
            menu_sels = self.selectors.app_state.get(
                "menu_button",
                (
                    "button[aria-label='Menu']",
                    "div[role='button'][aria-label='Menu']",
                    "span[data-icon='menu']",
                ),
            )
            logout_item_sels = self.selectors.app_state.get(
                "logout_menu_item",
                (
                    "div[role='button']:has-text('Log out')",
                    "li:has-text('Log out')",
                    "button:has-text('Log out')",
                ),
            )
            logout_confirm_sels = self.selectors.app_state.get(
                "logout_confirm_button",
                (
                    "div[role='dialog'] button:has-text('Log out')",
                    "div[data-animate-modal-popup='true'] button:has-text('Log out')",
                ),
            )

            self._active_chat_phone = None
            self._active_chat_title = None
            self._loading_since_ts = None

            ui_logged_out = False
            try:
                if await self._any_visible_fast(logged_in_sels):
                    menu_btn = await self._first_visible(menu_sels, timeout_ms=1500)
                    if menu_btn is not None:
                        await menu_btn.click(timeout=2000)
                        logout_item = await self._first_visible(logout_item_sels, timeout_ms=2000)
                        if logout_item is not None:
                            await logout_item.click(timeout=2000)
                            confirm_btn = await self._first_visible(
                                logout_confirm_sels, timeout_ms=2500
                            )
                            if confirm_btn is not None:
                                await confirm_btn.click(timeout=2000)
                                settle_deadline = asyncio.get_running_loop().time() + 4.0
                                while asyncio.get_running_loop().time() < settle_deadline:
                                    if not await self._any_visible_fast(logged_in_sels):
                                        ui_logged_out = True
                                        break
                                    await asyncio.sleep(0.2)
                        else:
                            with contextlib.suppress(Exception):
                                await page.keyboard.press("Escape")
            except Exception as exc:
                logger.warning("Graceful WhatsApp UI logout failed (%s); wiping session", exc)

            if not ui_logged_out:
                logger.info("Clearing WhatsApp Web origin storage and cookies to unlink session")
                await self._clear_whatsapp_origin_data(page, base_url)
                try:
                    await page.goto(base_url, wait_until="domcontentloaded", timeout=25_000)
                    await self._install_observer(page)
                except Exception as exc:
                    self._last_error = f"disconnect reload failed: {exc}"
                    logger.warning("Reload after WhatsApp disconnect failed: %s", exc)
                    await self._set_link_state(WhatsAppLinkState.LOADING)
                    return False

            self._last_error = None
            needs_link = await self._any_visible_fast(qr_sels) or (
                await self._first_visible(phone_link_sels, timeout_ms=400) is not None
            )
            await self._set_link_state(
                WhatsAppLinkState.NEEDS_LINK if needs_link else WhatsAppLinkState.LOADING
            )
            logger.info(
                "WhatsApp account disconnected (method=%s)",
                "ui_logout" if ui_logged_out else "storage_wipe",
            )
            return True

    async def _clear_whatsapp_origin_data(self, page: Any, base_url: str) -> None:
        """Clear cookies, IndexedDB, localStorage, and service workers for web.whatsapp.com."""
        origin = base_url.rstrip("/")
        context = getattr(page, "context", None)
        if context is not None:
            with contextlib.suppress(Exception):
                cdp = await context.new_cdp_session(page)
                try:
                    await cdp.send(
                        "Storage.clearDataForOrigin",
                        {"origin": origin, "storageTypes": "all"},
                    )
                finally:
                    with contextlib.suppress(Exception):
                        await cdp.detach()
            with contextlib.suppress(Exception):
                await context.clear_cookies()
        with contextlib.suppress(Exception):
            await page.evaluate(
                """async () => {
                    try { localStorage.clear(); } catch (_) {}
                    try { sessionStorage.clear(); } catch (_) {}
                    try {
                        if (navigator.serviceWorker) {
                            const regs = await navigator.serviceWorker.getRegistrations();
                            await Promise.all(regs.map(r => r.unregister()));
                        }
                    } catch (_) {}
                    try {
                        if (window.indexedDB && typeof indexedDB.databases === 'function') {
                            const dbs = await indexedDB.databases();
                            await Promise.all(
                                dbs
                                    .filter(d => d && d.name)
                                    .map(d => new Promise((res) => {
                                        const req = indexedDB.deleteDatabase(d.name);
                                        req.onsuccess = req.onerror = req.onblocked = () => res();
                                    }))
                            );
                        }
                    } catch (_) {}
                }"""
            )

    async def start(self) -> None:
        self._running = True
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    async def stop(self) -> None:
        self._running = False
        self._cancel_background_call_tasks()
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            await asyncio.gather(self._watchdog_task, return_exceptions=True)
            self._watchdog_task = None
        await self._disconnect_cdp()

    def _cancel_background_call_tasks(self) -> None:
        for attr in ("_incoming_prep_task", "_post_answer_cleanup_task"):
            task: asyncio.Task[None] | None = getattr(self, attr)
            if task is not None and not task.done():
                task.cancel()
            setattr(self, attr, None)

    def _schedule_incoming_call_prep(self, *, is_video: bool) -> None:
        """Pre-dismiss camera modals and turn camera off while the landline is ringing."""
        if not self._running or self._page is None:
            return
        if self._incoming_prep_task is not None and not self._incoming_prep_task.done():
            self._incoming_prep_task.cancel()
        self._incoming_prep_task = asyncio.create_task(
            self._prepare_incoming_call(is_video=is_video)
        )

    async def _prepare_incoming_call(self, *, is_video: bool) -> None:
        accept_sels = self.selectors.call_controls.get("accept_call_button", ())
        try:
            for delay in (0.0, 0.25):
                if delay > 0:
                    await asyncio.sleep(delay)
                if (
                    not self._running
                    or self._page is None
                    or self._call_action_depth > 0
                    or self._nav_lock.locked()
                ):
                    return
                if not await self._any_visible_fast(accept_sels):
                    return
                await self._dismiss_call_blocking_dialogs()
                if is_video and await self._ensure_camera_off():
                    await self._dismiss_call_blocking_dialogs()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("Incoming call pre-preparation skipped (%s)", exc)

    def _schedule_post_answer_cleanup(self) -> None:
        """Catch delayed 'Camera not found' modals after Accept without delaying answer return."""
        if not self._running or self._page is None:
            return
        if self._post_answer_cleanup_task is not None and not self._post_answer_cleanup_task.done():
            self._post_answer_cleanup_task.cancel()
        self._post_answer_cleanup_task = asyncio.create_task(self._run_post_answer_cleanup())

    async def _run_post_answer_cleanup(self) -> None:
        active_sels = self.selectors.call_controls.get("active_call_markers", ())
        try:
            for delay in (0.35, 0.9):
                await asyncio.sleep(delay)
                if (
                    not self._running
                    or self._page is None
                    or self._call_action_depth > 0
                    or self._nav_lock.locked()
                ):
                    return
                if not await self._any_visible_fast(active_sels):
                    return
                await self._dismiss_call_blocking_dialogs()
                await self._ensure_camera_off()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("Post-answer cleanup skipped (%s)", exc)

    async def _watchdog_loop(self) -> None:
        """Maintains CDP connection, clicks 'Use Here', and tracks link state."""
        while self._running:
            try:
                if not self._cdp_connected or self._page is None:
                    await self._connect_cdp()
                if (
                    self._page is not None
                    and not self._nav_lock.locked()
                    and self._call_action_depth == 0
                ):
                    await self._check_health_and_state()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("WhatsApp CDP watchdog error: %s", exc)
                if not self._nav_lock.locked() and self._call_action_depth == 0:
                    await self._disconnect_cdp()
            await asyncio.sleep(self.health_interval_sec)

    async def _try_unstick_cdp_pages(self, *, replace_all: bool = False) -> int:
        """Replace uncommitted/hung Chromium page targets blocking Playwright CDP attach.

        When Chromium starts navigating to a URL while offline (or in captive-portal AP mode),
        a tab can remain uncommitted (`frameTree.frame.url == ""`), causing Playwright's
        `connect_over_cdp` to time out indefinitely in `FrameSession._initialize()`.
        Opening a fresh `about:blank` tab and closing stuck tab(s) via Chromium's DevTools
        HTTP endpoints unblocks CDP without needing to restart Chromium or PipeWire.
        """
        return await asyncio.to_thread(
            _unstick_cdp_pages_sync,
            self.cdp_url,
            replace_all=replace_all,
        )

    async def _connect_cdp(self) -> None:
        from playwright.async_api import async_playwright

        if self._playwright is None:
            self._playwright = await async_playwright().start()

        connect_exc: Exception | None = None
        for attempt in range(2):
            try:
                self._browser = await self._playwright.chromium.connect_over_cdp(
                    self.cdp_url, timeout=10_000
                )
                connect_exc = None
                self._cdp_timeout_streak = 0
                break
            except Exception as exc:
                connect_exc = exc
                is_timeout = isinstance(exc, TimeoutError) or "timeout" in str(exc).lower()
                if is_timeout:
                    self._cdp_timeout_streak += 1
                    if attempt == 0:
                        unstuck = await self._try_unstick_cdp_pages(
                            replace_all=self._cdp_timeout_streak >= 2
                        )
                        if unstuck > 0:
                            logger.warning(
                                "Closed %d stuck Chromium tab(s) blocking CDP connect; retrying",
                                unstuck,
                            )
                            await asyncio.sleep(0.3)
                            continue
                break

        if connect_exc is not None:
            self._cdp_connected = False
            self._last_error = f"CDP connect failed: {connect_exc}"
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
            try:
                await page.goto(base_url, wait_until="domcontentloaded", timeout=20_000)
                await self._install_observer(page)
            except Exception as exc:
                self._last_auto_reload_ts = asyncio.get_running_loop().time()
                self._last_error = f"Initial WhatsApp load failed (retrying): {exc}"
                logger.warning(
                    "Initial navigation to %s failed (%s); keeping CDP connected to retry",
                    base_url,
                    exc,
                )
                await self._set_link_state(WhatsAppLinkState.LOADING)

    async def _disconnect_cdp(self) -> None:
        was_connected = self._cdp_connected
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
        if was_connected:
            await self._set_link_state(WhatsAppLinkState.DISCONNECTED)

    async def _bind_dom_observer(self, page: Any) -> None:
        async def _on_dom_event(_source: Any, payload: dict[str, Any]) -> None:
            event_type = payload.get("type")
            if event_type == "incoming":
                caller = str(payload.get("caller_name") or "WhatsApp Caller")
                is_video = bool(payload.get("is_video"))
                self._schedule_incoming_call_prep(is_video=is_video)
                await self._emit(WhatsAppIncomingCallEvent(caller_name=caller, is_video=is_video))
            elif event_type == "active":
                await self._emit(WhatsAppCallConnectedEvent())
            elif event_type == "ended":
                self._cancel_background_call_tasks()
                reason = str(payload.get("reason") or "ended")
                await self._emit(WhatsAppCallEndedEvent(reason=reason))

        # Already exposed on persistent page across reconnects
        with contextlib.suppress(Exception):
            await page.expose_binding("__wpCallEvent", _on_dom_event)

        def _on_frame_navigated(frame: Any) -> None:
            if frame == page.main_frame:
                asyncio.create_task(self._install_observer(page))

        page.on("framenavigated", _on_frame_navigated)
        await self._install_observer(page)

    async def _install_observer(self, page: Any) -> None:
        with contextlib.suppress(Exception):
            await page.evaluate(
                _OBSERVER_JS,
                {
                    "incoming_call_banner": list(
                        self.selectors.call_controls.get("incoming_call_banner", ())
                    ),
                    "incoming_video_call_markers": list(
                        self.selectors.call_controls.get("incoming_video_call_markers", ())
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
                """({loggedIn, nux, qr, phoneInput, pairingCode, loadingMarkers}) => {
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
                    const isLoggedIn = anyVis(loggedIn);
                    let callingDisabled = false;
                    if (isLoggedIn) {
                        try {
                            if (typeof window.require === "function") {
                                const gating = window.require("WAWebVoipGatingUtils");
                                if (
                                    gating &&
                                    typeof gating.isCallingEnabled === "function" &&
                                    gating.isCallingEnabled() === false
                                ) {
                                    callingDisabled = true;
                                }
                            }
                        } catch (_) {}
                    }
                    const bodyText = (document.body && document.body.innerText) || "";
                    const activeSync =
                        anyVis(loadingMarkers) ||
                        /messages are downloading|organizing messages|loading your chats/i.test(
                            bodyText
                        );
                    return {
                        useHere: hasUseHere,
                        nux: anyVis(nux),
                        loggedIn: isLoggedIn,
                        callingDisabled,
                        qr: anyVis(qr),
                        phoneLinking: anyVis(phoneInput) || anyVis(pairingCode),
                        activeSync,
                    };
                }""",
                {
                    "loggedIn": list(self.selectors.app_state.get("logged_in_markers", ())),
                    "nux": list(self.selectors.app_state.get("nux_close_button", ())),
                    "qr": list(self.selectors.app_state.get("qr_canvas", ())),
                    "phoneInput": list(self.selectors.linking_phone_number.get("phone_input", ())),
                    "pairingCode": list(
                        self.selectors.linking_phone_number.get("pairing_code_container", ())
                    ),
                    "loadingMarkers": list(self.selectors.app_state.get("loading_markers", ())),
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

        calling_disabled_msg = (
            "WhatsApp Web calling is not enabled on this WhatsApp account by Meta yet "
            "(enable_web_calling=false); outgoing calls and incoming rings will not work "
            "until Meta enables Web Calling for this account."
        )
        if probe.get("loggedIn"):
            self._loading_since_ts = None
            self._last_error = None
            if probe.get("callingDisabled"):
                if calling_disabled_msg not in self._selector_warnings:
                    self._selector_warnings.append(calling_disabled_msg)
                    logger.warning(calling_disabled_msg)
            elif calling_disabled_msg in self._selector_warnings:
                self._selector_warnings.remove(calling_disabled_msg)
            await self._dismiss_blocking_overlays()
            await self._set_link_state(WhatsAppLinkState.LINKED)
            return

        if calling_disabled_msg in self._selector_warnings:
            self._selector_warnings.remove(calling_disabled_msg)

        if (
            probe.get("qr")
            or probe.get("phoneLinking")
            or await self._first_visible(
                self.selectors.linking_phone_number.get("link_with_phone_button", ()),
                timeout_ms=250,
            )
        ):
            self._loading_since_ts = None
            self._last_error = None
            await self._set_link_state(WhatsAppLinkState.NEEDS_LINK)
            return

        reload_after_sec = 300.0 if probe.get("activeSync") else 60.0
        if self._loading_since_ts is None:
            self._loading_since_ts = now
        elif (
            now - self._loading_since_ts >= reload_after_sec
            and now - self._last_auto_reload_ts >= 60.0
        ):
            self._last_auto_reload_ts = now
            self._loading_since_ts = now
            logger.warning(
                "WhatsApp Web stuck in loading state for >%.0fs; auto-reloading",
                reload_after_sec,
            )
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
                    logger.warning("same_chat fast dial failed (%s); trying SPA direct", exc)

                # 2. Direct in-SPA path (~0.5-1.0s): open chat via WhatsApp Web store/Cmd
                #    without reloading the SPA or driving the New chat drawer.
                try:
                    spa_result = await self._try_spa_direct_dial(e164_phone, t0=t0)
                    if spa_result is not None:
                        return spa_result
                except Exception as exc:
                    logger.warning("spa_direct dial failed (%s); trying New chat", exc)

                # 3. Fast in-SPA drawer fallback (~1-2s): open via New chat search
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

                # 4. Authoritative fallback (~20s): full URL navigation
                #    Survives internal module & New Chat UI changes.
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

    def _call_guard_selectors(self) -> list[str]:
        cc = self.selectors.call_controls
        return [
            *cc.get("incoming_call_banner", ()),
            *cc.get("accept_call_button", ()),
            *cc.get("decline_call_button", ()),
            *cc.get("end_call_button", ()),
            *cc.get("active_call_markers", ()),
        ]

    async def _dismiss_nux_if_present(self) -> None:
        await self._dismiss_blocking_overlays()

    async def _dismiss_call_blocking_dialogs(self) -> bool:
        """Dismiss modal dialogs layered over call controls (e.g. 'Camera not found').

        Never dismisses a dialog that itself contains call controls.
        """
        if self._page is None:
            return False
        call_guard_sels = self._call_guard_selectors()
        try:
            res: dict[str, Any] = await self._page.evaluate(
                r"""({callGuardSels}) => {
                    const isVis = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    };
                    const modalSel =
                        "[role='dialog'][aria-modal='true'], " +
                        "[role='alertdialog'], " +
                        "[data-wds-dialog-overlay='true']";
                    const dialogs = [...document.querySelectorAll(modalSel)].filter(isVis);
                    const destructiveRe = /log\s*out|delete\s+chat|clear\s+chat/i;
                    const primaryRe = new RegExp(
                        "^(ok|close|got it|dismiss|not now|" +
                        "continue(?:\\s+without\\s+(?:camera|video))?)$",
                        "i",
                    );
                    const fallbackRe = /^cancel$/i;

                    for (const dlg of dialogs) {
                        const containsCallUi = callGuardSels.some(sel => {
                            try {
                                return isVis(dlg.querySelector(sel));
                            } catch (_) {
                                return false;
                            }
                        });
                        if (containsCallUi) continue;
                        const txt = (dlg.innerText || "").trim();
                        if (destructiveRe.test(txt)) continue;

                        const btns = [...dlg.querySelectorAll("button, [role='button']")];
                        const getLabel = (b) =>
                            (b.getAttribute("aria-label") || b.innerText || "").trim();
                        const match =
                            btns.find(b => isVis(b) && primaryRe.test(getLabel(b))) ||
                            btns.find(b => isVis(b) && fallbackRe.test(getLabel(b))) ||
                            btns.find(b =>
                                b.getAttribute("tabindex") === "-1" &&
                                b.getAttribute("aria-hidden") === "true"
                            );
                        if (match) {
                            match.click();
                            return {action: "clicked", text: txt.slice(0, 80)};
                        }
                        return {action: "escape", text: txt.slice(0, 80)};
                    }
                    return {action: "none", text: ""};
                }""",
                {"callGuardSels": call_guard_sels},
            )
        except Exception:
            return False

        action = str(res.get("action", "none"))
        snippet = str(res.get("text", "")).replace("\n", " ").strip()
        if action == "clicked":
            logger.info("Dismissed blocking WhatsApp dialog (%s)", snippet or "modal")
            return True
        if action == "escape":
            logger.info("Dismissing blocking WhatsApp dialog via Escape (%s)", snippet or "modal")
            with contextlib.suppress(Exception):
                await self._page.keyboard.press("Escape")
            return True
        return False

    async def _dismiss_blocking_overlays(self) -> None:
        """Fast (~3ms when clear) dismissal of non-call WhatsApp modal overlays & NUX popups."""
        if self._page is None:
            return
        nux_sels = list(self.selectors.app_state.get("nux_close_button", ()))
        try:
            nux_clicked: bool = await self._page.evaluate(
                """(nuxSels) => {
                    const isVis = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    };
                    for (const sel of nuxSels) {
                        try {
                            const el = document.querySelector(sel);
                            if (isVis(el)) {
                                el.click();
                                return true;
                            }
                        } catch (_) {}
                    }
                    return false;
                }""",
                nux_sels,
            )
        except Exception:
            nux_clicked = False

        if nux_clicked:
            logger.info("Dismissed blocking WhatsApp overlay (nux_clicked)")
            await asyncio.sleep(0.1)
            return

        if await self._dismiss_call_blocking_dialogs():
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
        self._last_dial_click_ts = asyncio.get_running_loop().time()
        return True

    async def _try_spa_direct_dial(
        self, e164_phone: str, *, t0: float
    ) -> CallAttemptResult | None:
        """Open any chat (saved or unsaved) directly via WhatsApp Web's SPA modules (~0.5-1s).

        Returns `CallAttemptResult.RINGING` or `CallAttemptResult.NOT_ON_WHATSAPP` on an
        authoritative outcome, or `None` to fall back cleanly to UI/URL dialing.
        """
        if self._page is None:
            return None
        target_digits = _digits_only(e164_phone)
        if not target_digits:
            return None

        header_sels = list(self.selectors.chat_and_dial.get("chat_header_title", ()))
        call_sels = list(self.selectors.chat_and_dial.get("voice_call_button", ()))
        if not call_sels:
            return None

        prev_title = await self._current_chat_header_title()

        try:
            open_res: dict[str, Any] = await asyncio.wait_for(
                self._page.evaluate(
                    """async ({digits}) => {
                        try {
                            if (typeof window.require !== "function") {
                                return {status: "unavailable"};
                            }
                            const widMod = window.require("WAWebWidFactory");
                            const findMod = window.require("WAWebFindChatAction");
                            const cmdMod = window.require("WAWebCmd");
                            const chatColMod = window.require("WAWebChatCollection");
                            if (
                                !widMod || typeof widMod.createWid !== "function" ||
                                !findMod || !cmdMod || !cmdMod.Cmd ||
                                typeof cmdMod.Cmd.openChatBottom !== "function"
                            ) {
                                return {status: "unavailable"};
                            }

                            let queryMod = null;
                            try {
                                queryMod = window.require("WAWebQueryExistsJob");
                            } catch (_) {}

                            const chatCol = chatColMod && chatColMod.ChatCollection;
                            const hasGetActive = Boolean(
                                chatCol && typeof chatCol.getActive === "function"
                            );
                            const prevActive = hasGetActive ? chatCol.getActive() : null;
                            const prevActiveId = prevActive && prevActive.id
                                ? String(prevActive.id)
                                : "";

                            const wid = widMod.createWid(digits + "@c.us");
                            let chat = null;
                            let via = "";
                            if (typeof findMod.findExistingChat === "function") {
                                try {
                                    const ex = await findMod.findExistingChat(wid);
                                    chat = ex && ex.chat ? ex.chat : ex;
                                    if (chat) via = "existing";
                                } catch (_) {}
                            }

                            if (!chat) {
                                if (
                                    queryMod &&
                                    typeof queryMod.queryPhoneExists === "function"
                                ) {
                                    const qr = await queryMod.queryPhoneExists("+" + digits);
                                    if (!qr || !qr.wid) {
                                        if (navigator.onLine === false) {
                                            return {status: "unavailable"};
                                        }
                                        return {status: "not_on_whatsapp"};
                                    }
                                    if (typeof findMod.findOrCreateLatestChat === "function") {
                                        const fc = await findMod.findOrCreateLatestChat(qr.wid);
                                        chat = fc && fc.chat ? fc.chat : fc;
                                        via = "query_create";
                                    }
                                } else if (
                                    typeof findMod.findOrCreateLatestChat === "function"
                                ) {
                                    const fc = await findMod.findOrCreateLatestChat(wid);
                                    chat = fc && fc.chat ? fc.chat : fc;
                                    via = "create";
                                }
                            }

                            if (!chat || !chat.id) {
                                return {status: "unavailable"};
                            }

                            const chatId = String(chat.id);
                            const chatName = String(
                                chat.formattedTitle || chat.name || ""
                            ).trim();
                            const seq = (window.__wpSpaOpenSeq || 0) + 1;
                            window.__wpSpaOpenSeq = seq;
                            window.__wpSpaOpenDoneSeq = 0;

                            if (prevActiveId && prevActiveId === chatId) {
                                window.__wpSpaOpenDoneSeq = seq;
                                return {
                                    status: "already_active",
                                    chatId,
                                    prevActiveId,
                                    chatName,
                                    hasGetActive,
                                    seq,
                                    via,
                                };
                            }

                            Promise.resolve(cmdMod.Cmd.openChatBottom({ chat }))
                                .catch(() => {})
                                .finally(() => {
                                    if (window.__wpSpaOpenSeq === seq) {
                                        window.__wpSpaOpenDoneSeq = seq;
                                    }
                                });

                            return {
                                status: "opening",
                                chatId,
                                prevActiveId,
                                chatName,
                                hasGetActive,
                                seq,
                                via,
                            };
                        } catch (err) {
                            return {status: "error", error: String(err)};
                        }
                    }""",
                    {"digits": target_digits},
                ),
                timeout=4.0,
            )
        except Exception as exc:
            logger.debug("spa_direct evaluate failed (%s)", exc)
            return None

        status = str(open_res.get("status", "unavailable"))
        if status == "not_on_whatsapp":
            dt = asyncio.get_running_loop().time() - t0
            logger.info(
                "WhatsApp number %s is not registered (spa_direct in %.2fs)",
                e164_phone,
                dt,
            )
            return CallAttemptResult.NOT_ON_WHATSAPP

        if status not in {"opening", "already_active"}:
            return None

        target_chat_id = str(open_res.get("chatId", ""))
        prev_active_id = str(open_res.get("prevActiveId", ""))
        chat_name = str(open_res.get("chatName", "")).strip()
        has_get_active = bool(open_res.get("hasGetActive"))
        open_seq = int(open_res.get("seq") or 0)
        already_active = status == "already_active" or (
            bool(prev_active_id) and prev_active_id == target_chat_id
        )

        # Poll until the target chat's #main header & Voice call button are rendered.
        # Guard against a 1-frame race where ChatCollection.getActive() updates before
        # React re-renders #main header by requiring either header change or openChatBottom
        # completion when switching away from a different chat.
        deadline = asyncio.get_running_loop().time() + 3.0
        while asyncio.get_running_loop().time() < deadline:
            state: dict[str, Any] = await self._page.evaluate(
                """({headerSels, callSels}) => {
                    const isVis = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    };
                    let activeId = "";
                    try {
                        const mod = window.require("WAWebChatCollection");
                        const col = mod && mod.ChatCollection;
                        const act = col && typeof col.getActive === "function"
                            ? col.getActive()
                            : null;
                        if (act && act.id) activeId = String(act.id);
                    } catch (_) {}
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
                    return {
                        activeId,
                        title,
                        callSel,
                        openDoneSeq: Number(window.__wpSpaOpenDoneSeq || 0),
                    };
                }""",
                {"headerSels": header_sels, "callSels": call_sels},
            )
            cur_title = str(state.get("title", "")).strip()
            call_sel = state.get("callSel")
            active_id = str(state.get("activeId", ""))
            open_done = int(state.get("openDoneSeq") or 0) >= open_seq

            active_ok = (active_id == target_chat_id) if has_get_active else True
            if already_active:
                header_ready = True
            else:
                header_changed = bool(cur_title) and (cur_title != prev_title)
                name_matches = bool(cur_title and chat_name) and (
                    cur_title.lower() == chat_name.lower()
                )
                header_ready = header_changed or (
                    open_done and (not prev_title or name_matches or active_ok)
                )

            if active_ok and header_ready and call_sel:
                self._clear_selector_warning("voice_call_button")
                await self._page.locator(str(call_sel)).first.click(timeout=2500)
                self._last_dial_click_ts = asyncio.get_running_loop().time()
                if cur_title:
                    self._active_chat_phone = e164_phone
                    self._active_chat_title = cur_title
                dt = asyncio.get_running_loop().time() - t0
                logger.info(
                    "Placed WhatsApp voice call to %s in %.2fs (spa_direct:%s)",
                    e164_phone,
                    dt,
                    open_res.get("via", "open"),
                )
                return CallAttemptResult.RINGING

            await asyncio.sleep(0.025)

        logger.info(
            "spa_direct chat open timed out waiting for Voice call button for %s; trying fallback",
            e164_phone,
        )
        return None

    async def _close_new_chat_drawer(self) -> None:
        if self._page is None:
            return
        with contextlib.suppress(Exception):
            await self._page.keyboard.press("Escape")
            await asyncio.sleep(0.05)
            await self._page.keyboard.press("Escape")

    async def _try_fast_new_chat_dial(self, e164_phone: str) -> bool:
        """Open a contact in the already-loaded SPA via New chat search (~0.5-3s)."""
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

        # Tag the active search input before filling because WhatsApp Web clears
        # aria-label and placeholder as soon as text is entered into the box.
        with contextlib.suppress(Exception):
            await self._page.evaluate(
                """(searchSels) => {
                    for (const prev of document.querySelectorAll('[data-wp-search-input]')) {
                        prev.removeAttribute('data-wp-search-input');
                    }
                    for (const s of searchSels || []) {
                        try {
                            const el = document.querySelector(s);
                            if (el) {
                                const r = el.getBoundingClientRect();
                                if (r.width > 0 && r.height > 0) {
                                    el.setAttribute('data-wp-search-input', '1');
                                    break;
                                }
                            }
                        } catch (_) {}
                    }
                }""",
                search_sels,
            )

        await search_input.fill(e164_phone)

        selected_title = ""
        match_kind = ""
        last_status = "waiting"
        found_target = False
        no_results_since: float | None = None
        ambiguous_since: float | None = None
        single_candidate_title: str | None = None
        single_candidate_since: float | None = None
        target_digits = _digits_only(e164_phone)
        start_ts = asyncio.get_running_loop().time()
        effective_deadline = start_ts + 2.2
        max_search_deadline = start_ts + 4.5

        while asyncio.get_running_loop().time() < effective_deadline:
            try:
                probe: dict[str, Any] = await self._page.evaluate(
                    """({targetDigits, searchSels}) => {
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

                        // Verify the search input actually contains our target digits so we
                        // never match a stale pre-fill contact list. Check tagged element
                        // first because WhatsApp clears aria-label once the input has text.
                        let inputDigits = "";
                        const readDigits = (el) => {
                            const raw = (
                                typeof el.value === "string"
                                    ? el.value
                                    : (el.textContent || "")
                            );
                            return raw.replace(/\\D+/g, "");
                        };
                        const probeSels = ["[data-wp-search-input='1']", ...(searchSels || [])];
                        for (const s of probeSels) {
                            try {
                                const inp = document.querySelector(s);
                                if (isVis(inp)) {
                                    inputDigits = readDigits(inp);
                                    if (inputDigits) break;
                                }
                            } catch (_) {}
                        }
                        if (!inputDigits) {
                            const fallbackInputs = document.querySelectorAll(
                                "input, [contenteditable='true']"
                            );
                            for (const inp of fallbackInputs) {
                                if (!isVis(inp)) continue;
                                const r = inp.getBoundingClientRect();
                                if (r.left < 460 && r.top < 150) {
                                    const d = readDigits(inp);
                                    if (d) {
                                        inputDigits = d;
                                        break;
                                    }
                                }
                            }
                        }
                        if (targetDigits && inputDigits !== targetDigits) {
                            return {status: "waiting"};
                        }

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
                            return {status: "searching"};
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
                                normTitle: firstLine.toLowerCase(),
                                digitMatch,
                            });
                        }

                        if (candidates.length === 0) {
                            return {status: noRes ? "no_results" : "waiting"};
                        }

                        // 1. Unambiguous digit match (e.g. unsaved number / "Not in your contacts")
                        const matched = candidates.filter(c => c.digitMatch);
                        if (matched.length > 0) {
                            const uniqueMatched = new Set(matched.map(c => c.normTitle));
                            if (uniqueMatched.size === 1) {
                                matched[0].el.setAttribute("data-wp-dial-target", "1");
                                return {status: "found", title: matched[0].title};
                            }
                            return {status: "ambiguous"};
                        }

                        // 2. Saved contact whose row displays name/about without phone digits:
                        // safe when full E.164 search narrows drawer to exactly one unique contact.
                        const uniqueTitles = new Set(candidates.map(c => c.normTitle));
                        if (uniqueTitles.size === 1) {
                            candidates[0].el.setAttribute("data-wp-dial-target", "1");
                            return {status: "single_candidate", title: candidates[0].title};
                        }
                        return {status: "ambiguous"};
                    }""",
                    {"targetDigits": target_digits, "searchSels": search_sels},
                )
            except Exception:
                break

            now_ts = asyncio.get_running_loop().time()
            status = str(probe.get("status", "waiting"))
            last_status = status
            if status == "found":
                found_target = True
                match_kind = "digits"
                selected_title = str(probe.get("title", "")).strip()
                break
            if status == "searching":
                # Active WhatsApp server lookup for unsaved number: allow up to 4.5s
                # instead of aborting into an 8-10s full SPA reload.
                effective_deadline = max(effective_deadline, max_search_deadline)
                no_results_since = None
                ambiguous_since = None
                single_candidate_title = None
                single_candidate_since = None
            elif status == "single_candidate":
                cand_title = str(probe.get("title", "")).strip()
                no_results_since = None
                ambiguous_since = None
                if cand_title and cand_title == single_candidate_title:
                    if (
                        single_candidate_since is not None
                        and now_ts - single_candidate_since >= 0.18
                    ):
                        found_target = True
                        match_kind = "single_candidate"
                        selected_title = cand_title
                        break
                else:
                    single_candidate_title = cand_title
                    single_candidate_since = now_ts
            elif status == "no_results":
                single_candidate_title = None
                single_candidate_since = None
                ambiguous_since = None
                if no_results_since is None:
                    no_results_since = now_ts
                elif now_ts - no_results_since >= 0.35:
                    logger.info(
                        "Fast New chat search returned no results for %s; falling back to URL dial",
                        e164_phone,
                    )
                    await self._close_new_chat_drawer()
                    return False
            elif status == "ambiguous":
                single_candidate_title = None
                single_candidate_since = None
                no_results_since = None
                if ambiguous_since is None:
                    ambiguous_since = now_ts
                elif now_ts - ambiguous_since >= 0.45:
                    logger.info(
                        "Fast New chat search returned multiple candidates for %s; "
                        "falling back to URL dial",
                        e164_phone,
                    )
                    await self._close_new_chat_drawer()
                    return False
            else:
                no_results_since = None
                ambiguous_since = None
                single_candidate_title = None
                single_candidate_since = None

            await asyncio.sleep(0.04)

        if not found_target:
            logger.info(
                "Fast New chat search found no direct match for %s (last_status=%s); "
                "falling back to URL dial",
                e164_phone,
                last_status,
            )
            await self._close_new_chat_drawer()
            return False

        await self._page.locator("[data-wp-dial-target='1']").first.click(timeout=2000)

        # Single fast JS poll waiting for drawer close + header swap + Voice call button
        tail7 = target_digits[-7:] if len(target_digits) >= 7 else ""
        swap_deadline = asyncio.get_running_loop().time() + 2.5
        while asyncio.get_running_loop().time() < swap_deadline:
            state: dict[str, Any] = await self._page.evaluate(
                """({searchSels, headerSels, callSels}) => {
                    const isVis = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    };
                    const drawerSels = ["[data-wp-search-input='1']", ...(searchSels || [])];
                    const drawerOpen = drawerSels.some(s => {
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
            cur_title = str(state.get("title", "")).strip()
            cur_digits = _digits_only(cur_title)
            call_sel = state.get("callSel")
            title_matches = bool(cur_title) and (
                (bool(selected_title) and cur_title.lower() == selected_title.lower())
                or (bool(cur_digits) and cur_digits == target_digits)
                or (bool(tail7) and cur_digits.endswith(tail7))
                or (match_kind == "digits" and cur_title != prev_title)
            )
            if not state.get("drawerOpen") and title_matches and call_sel:
                self._clear_selector_warning("voice_call_button")
                await self._page.locator(str(call_sel)).first.click(timeout=2500)
                self._last_dial_click_ts = asyncio.get_running_loop().time()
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
                    const invalidRe = new RegExp(
                        "invalid|(?:isn['\u2019]t|is not|not)"
                        + "\\\\s+(?:registered\\\\s+)?on\\\\s+whatsapp",
                        "i",
                    );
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
                self._last_dial_click_ts = asyncio.get_running_loop().time()
                header_title = await self._current_chat_header_title()
                if header_title:
                    self._active_chat_phone = e164_phone
                    self._active_chat_title = header_title
                else:
                    self._active_chat_phone = None
                    self._active_chat_title = None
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
                    self._last_dial_click_ts = asyncio.get_running_loop().time()
                    header_title = await self._current_chat_header_title()
                    if header_title:
                        self._active_chat_phone = e164_phone
                        self._active_chat_title = header_title
                    else:
                        self._active_chat_phone = None
                        self._active_chat_title = None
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

    async def _any_visible_fast(self, selectors: tuple[str, ...]) -> bool:
        """Instant single-pass DOM visibility check for a selector group."""
        if not selectors:
            return False
        target = await self._wait_any_visible_selector(selectors, timeout_ms=0)
        return target is not None

    async def _ensure_camera_off(self) -> bool:
        """Click the camera-off toggle if local video is currently enabled on a call."""
        camera_off_sels = self.selectors.call_controls.get("camera_off_button", ())
        if not camera_off_sels or self._page is None:
            return False
        btn = await self._wait_any_visible_selector(camera_off_sels, timeout_ms=0)
        if btn is None:
            return False
        try:
            await btn.click(timeout=600)
            logger.info("Turned off camera for WhatsApp video call")
            return True
        except Exception as exc:
            logger.debug("Camera-off click skipped (%s)", exc)
            return False

    async def _click_clean(
        self,
        selectors: tuple[str, ...],
        *,
        visible_timeout_ms: int = 300,
        click_timeout_ms: int = 900,
    ) -> bool:
        """Click the first visible selector without force=True so blocked modals are detected."""
        target = await self._wait_any_visible_selector(selectors, timeout_ms=visible_timeout_ms)
        if target is None:
            return False
        try:
            await target.click(timeout=click_timeout_ms)
            return True
        except Exception as exc:
            logger.warning("Clean call control click failed (%s)", exc)
            return False

    async def answer_incoming_call(self) -> bool:
        if self._page is None:
            return False

        self._cancel_background_call_tasks()
        self._call_action_depth += 1
        try:
            accept_sels = self.selectors.call_controls.get("accept_call_button", ())
            end_sels = self.selectors.call_controls.get("end_call_button", ())
            active_sels = self.selectors.call_controls.get("active_call_markers", ())

            deadline = asyncio.get_running_loop().time() + 4.5
            clicked_once = False

            while asyncio.get_running_loop().time() < deadline:
                if await self._dismiss_call_blocking_dialogs():
                    await asyncio.sleep(0.04)

                accept_btn = await self._wait_any_visible_selector(accept_sels, timeout_ms=0)
                end_vis = await self._any_visible_fast(end_sels)
                if end_vis:
                    await self._ensure_camera_off()
                    await self._dismiss_call_blocking_dialogs()
                    self._schedule_post_answer_cleanup()
                    logger.info("WhatsApp answer_incoming_call -> True (end_call_visible)")
                    return True

                if accept_btn is None:
                    if clicked_once or await self._any_visible_fast(active_sels):
                        await self._ensure_camera_off()
                        await self._dismiss_call_blocking_dialogs()
                        self._schedule_post_answer_cleanup()
                        logger.info("WhatsApp answer_incoming_call -> True (accept_cleared)")
                        return True
                    logger.info("WhatsApp answer_incoming_call -> False (no Accept button visible)")
                    return False

                # Guarantee incoming video calls answer with video off
                if (
                    await self._ensure_camera_off()
                    and await self._dismiss_call_blocking_dialogs()
                ):
                    await asyncio.sleep(0.04)

                try:
                    await accept_btn.click(timeout=350)
                    click_ok = True
                except Exception as exc:
                    logger.warning("Clean Accept button click failed (%s)", exc)
                    click_ok = False

                if click_ok:
                    clicked_once = True
                    settle_deadline = min(deadline, asyncio.get_running_loop().time() + 0.8)
                    while asyncio.get_running_loop().time() < settle_deadline:
                        if await self._dismiss_call_blocking_dialogs():
                            await asyncio.sleep(0.04)
                            break
                        accept_gone = not await self._any_visible_fast(accept_sels)
                        end_now = await self._any_visible_fast(end_sels)
                        if accept_gone or end_now:
                            await self._ensure_camera_off()
                            await self._dismiss_call_blocking_dialogs()
                            self._schedule_post_answer_cleanup()
                            logger.info("WhatsApp answer_incoming_call -> True")
                            return True
                        await asyncio.sleep(0.03)
                else:
                    await asyncio.sleep(0.04)

            if clicked_once and (
                not await self._any_visible_fast(accept_sels)
                or await self._any_visible_fast(end_sels)
            ):
                await self._ensure_camera_off()
                await self._dismiss_call_blocking_dialogs()
                self._schedule_post_answer_cleanup()
                logger.info("WhatsApp answer_incoming_call -> True (post_loop)")
                return True

            logger.warning("WhatsApp answer_incoming_call -> False (could not verify answer)")
            return False
        finally:
            self._call_action_depth = max(0, self._call_action_depth - 1)

    async def decline_incoming_call(self) -> bool:
        if self._page is None:
            return False

        self._cancel_background_call_tasks()
        self._call_action_depth += 1
        try:
            decline_sels = self.selectors.call_controls.get("decline_call_button", ())
            deadline = asyncio.get_running_loop().time() + 2.5
            clicked_once = False

            while asyncio.get_running_loop().time() < deadline:
                if await self._dismiss_call_blocking_dialogs():
                    await asyncio.sleep(0.08)
                if not await self._any_visible_fast(decline_sels):
                    logger.info("WhatsApp decline_incoming_call -> %s", clicked_once)
                    return clicked_once
                if await self._click_clean(
                    decline_sels, visible_timeout_ms=200, click_timeout_ms=900
                ):
                    clicked_once = True
                    settle_deadline = min(deadline, asyncio.get_running_loop().time() + 0.6)
                    while asyncio.get_running_loop().time() < settle_deadline:
                        if await self._dismiss_call_blocking_dialogs():
                            await asyncio.sleep(0.08)
                            break
                        if not await self._any_visible_fast(decline_sels):
                            logger.info("WhatsApp decline_incoming_call -> True")
                            return True
                        await asyncio.sleep(0.05)
                else:
                    await asyncio.sleep(0.08)

            ok = clicked_once and not await self._any_visible_fast(decline_sels)
            logger.info("WhatsApp decline_incoming_call -> %s", ok)
            return ok
        finally:
            self._call_action_depth = max(0, self._call_action_depth - 1)

    async def end_call(self) -> bool:
        if self._page is None:
            return False

        self._cancel_background_call_tasks()
        self._call_action_depth += 1
        try:
            end_sels = self.selectors.call_controls.get("end_call_button", ())
            decline_sels = self.selectors.call_controls.get("decline_call_button", ())
            now = asyncio.get_running_loop().time()
            # If user hung up right after Voice Call click, wait briefly for End Call
            recent_dial = self._last_dial_click_ts > 0.0 and (now - self._last_dial_click_ts) < 4.0
            deadline = now + 2.5
            attempted_click = False

            while asyncio.get_running_loop().time() < deadline:
                if await self._dismiss_call_blocking_dialogs():
                    await asyncio.sleep(0.08)

                if await self._any_visible_fast(end_sels):
                    attempted_click = True
                    if await self._click_clean(
                        end_sels, visible_timeout_ms=200, click_timeout_ms=1500
                    ):
                        logger.info("WhatsApp end_call click -> True")
                        return True
                    await asyncio.sleep(0.08)
                    continue

                if await self._any_visible_fast(decline_sels):
                    attempted_click = True
                    if await self._click_clean(
                        decline_sels, visible_timeout_ms=200, click_timeout_ms=1500
                    ):
                        logger.info("WhatsApp end_call fallback decline click -> True")
                        return True
                    await asyncio.sleep(0.08)
                    continue

                if attempted_click:
                    logger.info("WhatsApp end_call click -> True (call controls cleared)")
                    return True

                if recent_dial:
                    await asyncio.sleep(0.1)
                    continue

                logger.info("WhatsApp end_call click -> False")
                return False

            logger.info("WhatsApp end_call click -> False")
            return False
        finally:
            self._call_action_depth = max(0, self._call_action_depth - 1)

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
        if self._link_state == WhatsAppLinkState.LINKED:
            raise RuntimeError("WhatsApp is already linked")

        qr_back_sels = self.selectors.linking_phone_number.get(
            "link_with_qr_button",
            (
                "[data-testid='link_device_phone_number_qr_link']",
                "button:has-text('Log in with QR code')",
                "div[role='button']:has-text('Log in with QR code')",
                "span[role='button']:has-text('Log in with QR code')",
                "button:has-text('Link with QR code')",
                "div[role='button']:has-text('Link with QR code')",
            ),
        )
        link_phone_sels = self.selectors.linking_phone_number.get("link_with_phone_button", ())
        phone_input_sels = self.selectors.linking_phone_number.get("phone_input", ())

        async with self._nav_lock:
            try:
                base_url = self.selectors.urls.get("base", "https://web.whatsapp.com/")
                if "web.whatsapp.com" not in (self._page.url or ""):
                    await self._page.goto(base_url, wait_until="domcontentloaded", timeout=20_000)

                phone_input = await self._first_visible(phone_input_sels, timeout_ms=400)
                if phone_input is None:
                    link_btn = await self._first_visible(link_phone_sels, timeout_ms=3000)
                    if link_btn is None:
                        # Likely already on a previous 8-character code screen; return to QR first.
                        qr_back = await self._first_visible(qr_back_sels, timeout_ms=1000)
                        if qr_back is not None:
                            await qr_back.click()
                        else:
                            await self._page.goto(
                                base_url, wait_until="domcontentloaded", timeout=20_000
                            )
                        link_btn = await self._first_visible(link_phone_sels, timeout_ms=8000)
                    if link_btn is not None:
                        await link_btn.click()
                    phone_input = await self._first_visible(phone_input_sels, timeout_ms=8000)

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
                self._loading_since_ts = None
                self._last_error = None
                await self._set_link_state(WhatsAppLinkState.NEEDS_LINK)
                return f"{chars[:4]}-{chars[4:8]}"
            except Exception as exc:
                logger.warning("request_phone_pairing_code failed for %s: %s", e164_phone, exc)
                raise

    async def get_qr_code_png(self) -> bytes | None:
        if not self._cdp_connected or self._page is None:
            return None
        if self._link_state == WhatsAppLinkState.LINKED:
            return None
        if self._nav_lock.locked():
            return None

        qr_back_sels = self.selectors.linking_phone_number.get(
            "link_with_qr_button",
            (
                "[data-testid='link_device_phone_number_qr_link']",
                "button:has-text('Log in with QR code')",
                "div[role='button']:has-text('Log in with QR code')",
                "span[role='button']:has-text('Log in with QR code')",
                "button:has-text('Link with QR code')",
                "div[role='button']:has-text('Link with QR code')",
            ),
        )

        # If currently on the phone-number / 8-char code screen, switch back to QR screen
        if not await self._any_visible_fast(self.selectors.app_state.get("qr_canvas", ())):
            qr_back = await self._first_visible(qr_back_sels, timeout_ms=250)
            if qr_back is not None:
                with contextlib.suppress(Exception):
                    await qr_back.click()
                    await asyncio.sleep(0.8)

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
        """Wait up to ``timeout_ms`` for any Playwright selector (including :has-text) to appear.

        Note: Playwright's ``locator.is_visible(timeout=...)`` ignores its timeout argument,
        so we poll across all fallback selectors against a real shared deadline.
        """
        if self._page is None or not selectors:
            return None
        deadline = asyncio.get_running_loop().time() + max(0.0, timeout_ms / 1000.0)
        while True:
            for sel in selectors:
                try:
                    locator = self._page.locator(sel).first
                    if await locator.is_visible():
                        return locator
                except Exception:
                    continue
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(0.08)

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
