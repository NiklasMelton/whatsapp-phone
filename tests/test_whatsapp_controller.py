"""Unit tests for WhatsApp Web video-call modal dismissal and call controls."""

from __future__ import annotations

import asyncio
from typing import Any

from whatsapp_phone.whatsapp.controller import PlaywrightWhatsAppController


class _FakeLocator:
    def __init__(self, page: _FakeWhatsAppPage, selector: str) -> None:
        self._page = page
        self._selector = selector

    @property
    def first(self) -> _FakeLocator:
        return self

    async def click(self, *, timeout: int = 3000, force: bool = False) -> None:
        await self._page.handle_click(self._selector, force=force)


class _FakeKeyboard:
    def __init__(self, page: _FakeWhatsAppPage) -> None:
        self._page = page

    async def press(self, key: str) -> None:
        self._page.pressed_keys.append(key)
        if key == "Escape":
            self._page.camera_dialog_open = False


class _FakeWhatsAppPage:
    """Minimal fake Playwright Page modeling incoming video call + Camera not found dialog."""

    def __init__(
        self,
        *,
        visible: set[str] | None = None,
        camera_dialog_open: bool = False,
        popup_on_first_accept: bool = False,
        accept_stuck: bool = False,
    ) -> None:
        self.visible: set[str] = set(visible or ())
        self.camera_dialog_open = camera_dialog_open
        self.popup_on_first_accept = popup_on_first_accept
        self.accept_stuck = accept_stuck
        self.clicks: list[str] = []
        self.dialogs_dismissed: int = 0
        self.pressed_keys: list[str] = []
        self.keyboard = _FakeKeyboard(self)

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        # 1. _dismiss_call_blocking_dialogs()
        if isinstance(arg, dict) and "callGuardSels" in arg:
            if self.camera_dialog_open:
                self.camera_dialog_open = False
                self.dialogs_dismissed += 1
                return {"action": "clicked", "text": "Camera not found"}
            return {"action": "none", "text": ""}

        # 2. _wait_any_visible_selector()
        if isinstance(arg, list):
            for sel in arg:
                if sel in self.visible:
                    return {"matched": sel, "unsupported": False}
            return {"matched": None, "unsupported": False}

        return None

    async def handle_click(self, selector: str, *, force: bool = False) -> None:
        if self.camera_dialog_open and not force:
            raise RuntimeError(
                "<div role='dialog' aria-modal='true'> intercepts pointer events"
            )
        self.clicks.append(selector)
        if "camera-turn-off" in selector or "Turn camera off" in selector:
            self.visible.discard(selector)
            self.visible.discard("button[data-testid='camera-turn-off']")
            self.visible.discard("button[aria-label='Turn camera off']")
            return
        if (
            "Accept" in selector
            or "voip-accept-call-button" in selector
            or "aria-label='Join'" in selector
        ):
            if self.popup_on_first_accept:
                self.popup_on_first_accept = False
                self.camera_dialog_open = True
                return
            if not self.accept_stuck:
                self.visible.discard("button[aria-label='Accept']")
                self.visible.discard("button[aria-label='Decline']")
                self.visible.discard("[data-testid='voip-accept-call-button']")
                self.visible.discard("[data-testid='voip-reject-call-button']")
                self.visible.discard(
                    "[role='toolbar'][aria-label='Call controls'] button[aria-label='Join']"
                )
                self.visible.discard(
                    "[role='toolbar'][aria-label='Call controls'] button[aria-label='Ignore']"
                )
                self.visible.add("button[aria-label='End call']")
                self.visible.add("[data-testid='voip-end-call-button']")
                self.visible.add("[data-testid='voip-container-video-call']")
            return
        if (
            "Decline" in selector
            or "voip-reject-call-button" in selector
            or "aria-label='Ignore'" in selector
        ):
            self.visible.discard("button[aria-label='Accept']")
            self.visible.discard("button[aria-label='Decline']")
            self.visible.discard("[data-testid='voip-accept-call-button']")
            self.visible.discard("[data-testid='voip-reject-call-button']")
            self.visible.discard(
                "[role='toolbar'][aria-label='Call controls'] button[aria-label='Join']"
            )
            self.visible.discard(
                "[role='toolbar'][aria-label='Call controls'] button[aria-label='Ignore']"
            )
            return
        if "End call" in selector or "voip-end-call-button" in selector:
            self.visible.discard("button[aria-label='End call']")
            self.visible.discard("[data-testid='voip-end-call-button']")
            self.visible.discard("[data-testid='voip-container-video-call']")
            self.visible.discard("[data-testid='voip-container-connected-lonely']")
            return


def _make_controller(page: _FakeWhatsAppPage) -> PlaywrightWhatsAppController:
    ctrl = PlaywrightWhatsAppController()
    ctrl._page = page
    ctrl._cdp_connected = True
    return ctrl


def test_answer_video_call_dismisses_camera_not_found_dialog_and_answers() -> None:
    async def _run() -> None:
        page = _FakeWhatsAppPage(
            visible={"button[aria-label='Accept']", "button[aria-label='Decline']"},
            camera_dialog_open=True,
        )
        ctrl = _make_controller(page)

        ok = await ctrl.answer_incoming_call()
        assert ok is True
        assert page.dialogs_dismissed == 1
        assert page.clicks == ["button[aria-label='Accept']"]
        assert "button[aria-label='End call']" in page.visible

    asyncio.run(_run())


def test_answer_video_call_turns_camera_off_before_accepting() -> None:
    async def _run() -> None:
        page = _FakeWhatsAppPage(
            visible={
                "button[data-testid='camera-turn-off']",
                "button[aria-label='Accept']",
                "button[aria-label='Decline']",
            },
            camera_dialog_open=False,
        )
        ctrl = _make_controller(page)

        ok = await ctrl.answer_incoming_call()
        assert ok is True
        assert page.clicks == [
            "button[data-testid='camera-turn-off']",
            "button[aria-label='Accept']",
        ]
        assert "button[data-testid='camera-turn-off']" not in page.visible

    asyncio.run(_run())


def test_answer_video_call_retries_if_camera_dialog_appears_during_accept() -> None:
    async def _run() -> None:
        page = _FakeWhatsAppPage(
            visible={"button[aria-label='Accept']", "button[aria-label='Decline']"},
            camera_dialog_open=False,
            popup_on_first_accept=True,
        )
        ctrl = _make_controller(page)

        ok = await ctrl.answer_incoming_call()
        assert ok is True
        assert page.dialogs_dismissed == 1
        assert page.clicks == ["button[aria-label='Accept']", "button[aria-label='Accept']"]
        assert "button[aria-label='End call']" in page.visible

    asyncio.run(_run())


def test_answer_video_call_returns_false_when_accept_never_completes(monkeypatch: Any) -> None:
    async def _run() -> None:
        page = _FakeWhatsAppPage(
            visible={"button[aria-label='Accept']", "button[aria-label='Decline']"},
            accept_stuck=True,
        )
        ctrl = _make_controller(page)

        # Keep test fast by advancing fake monotonic clock quickly
        real_sleep = asyncio.sleep
        ticks = [0.0]

        class _FastLoop:
            def time(self) -> float:
                ticks[0] += 0.6
                return ticks[0]

        monkeypatch.setattr(asyncio, "get_running_loop", lambda: _FastLoop())
        monkeypatch.setattr(asyncio, "sleep", lambda _s: real_sleep(0))

        ok = await ctrl.answer_incoming_call()
        assert ok is False

    asyncio.run(_run())


def test_decline_and_end_call_dismiss_blocking_dialog_and_fallback_to_decline() -> None:
    async def _run() -> None:
        # 1. decline_incoming_call dismisses blocking Camera not found dialog first
        page1 = _FakeWhatsAppPage(
            visible={"button[aria-label='Accept']", "button[aria-label='Decline']"},
            camera_dialog_open=True,
        )
        ctrl1 = _make_controller(page1)
        assert await ctrl1.decline_incoming_call() is True
        assert page1.dialogs_dismissed == 1
        assert page1.clicks == ["button[aria-label='Decline']"]

        # 2. end_call falls back to Decline when call is still incoming-ringing
        page2 = _FakeWhatsAppPage(
            visible={"button[aria-label='Accept']", "button[aria-label='Decline']"},
            camera_dialog_open=True,
        )
        ctrl2 = _make_controller(page2)
        assert await ctrl2.end_call() is True
        assert page2.dialogs_dismissed == 1
        assert page2.clicks == ["button[aria-label='Decline']"]

        # 3. end_call clicks End call when active video call is connected
        page3 = _FakeWhatsAppPage(
            visible={
                "[data-testid='voip-container-video-call']",
                "button[aria-label='End call']",
            },
            camera_dialog_open=True,
        )
        ctrl3 = _make_controller(page3)
        assert await ctrl3.end_call() is True
        assert page3.dialogs_dismissed == 1
        assert page3.clicks == ["button[aria-label='End call']"]

    asyncio.run(_run())


def test_incoming_video_call_prep_clears_camera_modal_while_ringing() -> None:
    async def _run() -> None:
        page = _FakeWhatsAppPage(
            visible={
                "button[data-testid='camera-turn-off']",
                "button[aria-label='Accept']",
                "button[aria-label='Decline']",
            },
            camera_dialog_open=True,
        )
        ctrl = _make_controller(page)
        ctrl._running = True

        await ctrl._prepare_incoming_call(is_video=True)
        assert page.dialogs_dismissed == 1
        assert page.clicks == ["button[data-testid='camera-turn-off']"]
        assert "button[aria-label='Accept']" in page.visible

        # Subsequent answer needs zero modal dismissals or camera-off clicks
        ok = await ctrl.answer_incoming_call()
        assert ok is True
        assert page.dialogs_dismissed == 1
        assert page.clicks == [
            "button[data-testid='camera-turn-off']",
            "button[aria-label='Accept']",
        ]
        ctrl._cancel_background_call_tasks()

    asyncio.run(_run())


class _FakeNewChatLocator:
    def __init__(self, page: _FakeNewChatPage, selector: str) -> None:
        self._page = page
        self._selector = selector

    @property
    def first(self) -> _FakeNewChatLocator:
        return self

    async def fill(self, value: str) -> None:
        self._page.search_value = value

    async def click(self, *, timeout: int = 3000) -> None:
        self._page.clicks.append(self._selector)
        if self._selector == "[data-wp-dial-target='1']":
            self._page.drawer_open = False
            self._page.header_title = self._page.opened_header_title
            self._page.voice_call_visible = True


class _FakeNewChatPage:
    def __init__(
        self,
        *,
        probes: list[dict[str, Any]],
        opened_header_title: str = "Mom",
    ) -> None:
        self._probes = list(probes)
        self.opened_header_title = opened_header_title
        self.search_value = ""
        self.drawer_open = True
        self.header_title = "Old Chat"
        self.voice_call_visible = False
        self.clicks: list[str] = []
        self.pressed_keys: list[str] = []
        self.keyboard = _FakeKeyboard(self)  # type: ignore[arg-type]

    def locator(self, selector: str) -> _FakeNewChatLocator:
        return _FakeNewChatLocator(self, selector)

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        # 1. _current_chat_header_title() or _wait_any_visible_selector()
        if isinstance(arg, list):
            if any("header" in s for s in arg):
                return self.header_title
            if any("Search name" in s for s in arg):
                return {"matched": arg[0], "unsupported": False} if self.drawer_open else {
                    "matched": None,
                    "unsupported": False,
                }
            return {"matched": None, "unsupported": False}

        # 2. Search probe inside _try_fast_new_chat_dial()
        if isinstance(arg, dict) and "targetDigits" in arg:
            if len(self._probes) > 1:
                return self._probes.pop(0)
            return self._probes[0]

        # 3. Header swap / call-ready poll
        if isinstance(arg, dict) and "callSels" in arg:
            return {
                "drawerOpen": self.drawer_open,
                "title": self.header_title,
                "callSel": arg["callSels"][0] if self.voice_call_visible else None,
            }
        return None


def test_fast_new_chat_dial_matches_saved_contact_without_phone_digits(
    monkeypatch: Any,
) -> None:
    async def _run() -> None:
        page = _FakeNewChatPage(
            probes=[
                {"status": "single_candidate", "title": "Mom"},
                {"status": "single_candidate", "title": "Mom"},
            ],
            opened_header_title="Mom",
        )
        ctrl = PlaywrightWhatsAppController()
        ctrl._page = page
        ctrl._cdp_connected = True

        real_sleep = asyncio.sleep
        ticks = [0.0]

        class _StepLoop:
            def time(self) -> float:
                ticks[0] += 0.12
                return ticks[0]

        monkeypatch.setattr(asyncio, "get_running_loop", lambda: _StepLoop())
        monkeypatch.setattr(asyncio, "sleep", lambda _s: real_sleep(0))

        ok = await ctrl._try_fast_new_chat_dial("+353871112222")
        assert ok is True
        assert page.clicks[0] == "[data-wp-dial-target='1']"
        assert "Voice call" in page.clicks[1]
        assert ctrl._active_chat_phone == "+353871112222"
        assert ctrl._active_chat_title == "Mom"

    asyncio.run(_run())


def test_fast_new_chat_dial_waits_for_unsaved_server_search_beyond_base_deadline(
    monkeypatch: Any,
) -> None:
    async def _run() -> None:
        page = _FakeNewChatPage(
            probes=[
                {"status": "searching"},
                {"status": "searching"},
                {"status": "searching"},
                {"status": "found", "title": "+1 555 123 4567"},
            ],
            opened_header_title="~Alex",
        )
        ctrl = PlaywrightWhatsAppController()
        ctrl._page = page
        ctrl._cdp_connected = True

        real_sleep = asyncio.sleep
        ticks = [0.0]

        class _SlowSearchLoop:
            def time(self) -> float:
                # time() is called twice per iteration -> ~1.0s/iter so "found" arrives at ~3.5s
                # (> 2.2s base deadline, < 4.5s extended searching deadline).
                ticks[0] += 0.5
                return ticks[0]

        monkeypatch.setattr(asyncio, "get_running_loop", lambda: _SlowSearchLoop())
        monkeypatch.setattr(asyncio, "sleep", lambda _s: real_sleep(0))

        ok = await ctrl._try_fast_new_chat_dial("+15551234567")
        assert ok is True
        assert page.clicks[0] == "[data-wp-dial-target='1']"
        assert "Voice call" in page.clicks[1]
        assert ctrl._active_chat_title == "~Alex"

    asyncio.run(_run())


def test_fast_new_chat_dial_bails_early_on_ambiguous_candidates(monkeypatch: Any) -> None:
    async def _run() -> None:
        page = _FakeNewChatPage(
            probes=[{"status": "ambiguous"}],
        )
        ctrl = PlaywrightWhatsAppController()
        ctrl._page = page
        ctrl._cdp_connected = True

        real_sleep = asyncio.sleep
        ticks = [0.0]

        class _StepLoop:
            def time(self) -> float:
                ticks[0] += 0.25
                return ticks[0]

        monkeypatch.setattr(asyncio, "get_running_loop", lambda: _StepLoop())
        monkeypatch.setattr(asyncio, "sleep", lambda _s: real_sleep(0))

        ok = await ctrl._try_fast_new_chat_dial("+353871112222")
        assert ok is False
        assert page.clicks == []
        assert "Escape" in page.pressed_keys

    asyncio.run(_run())


def test_unstick_cdp_pages_replaces_uncommitted_tab_with_about_blank(
    monkeypatch: Any,
) -> None:
    import json

    from whatsapp_phone.whatsapp import controller as ctrl_mod

    calls: list[tuple[str, str]] = []
    targets = [
        {"id": "STUCK1", "type": "page", "url": "https://web.whatsapp.com/", "title": ""},
        {
            "id": "UI1",
            "type": "browser_ui",
            "url": "chrome://omnibox-popup.top-chrome/",
            "title": "",
        },
        {
            "id": "SW1",
            "type": "service_worker",
            "url": "https://web.whatsapp.com/sw.js",
            "title": "",
        },
    ]

    def _fake_http(url: str, *, method: str, timeout: float = 2.0) -> bytes:
        calls.append((method, url))
        if url.endswith("/json/list"):
            return json.dumps(targets).encode("utf-8")
        return b"{}"

    monkeypatch.setattr(ctrl_mod, "_cdp_http_request", _fake_http)

    closed = ctrl_mod._unstick_cdp_pages_sync("http://127.0.0.1:9222")
    assert closed == 1
    assert calls == [
        ("GET", "http://127.0.0.1:9222/json/list"),
        ("PUT", "http://127.0.0.1:9222/json/new?about:blank"),
        ("GET", "http://127.0.0.1:9222/json/close/STUCK1"),
    ]


def test_unstick_cdp_pages_ignores_healthy_and_about_blank_tabs(
    monkeypatch: Any,
) -> None:
    import json

    from whatsapp_phone.whatsapp import controller as ctrl_mod

    calls: list[tuple[str, str]] = []
    targets = [
        {"id": "BLANK1", "type": "page", "url": "about:blank", "title": ""},
        {"id": "OK1", "type": "page", "url": "https://web.whatsapp.com/", "title": "WhatsApp Web"},
    ]

    def _fake_http(url: str, *, method: str, timeout: float = 2.0) -> bytes:
        calls.append((method, url))
        return json.dumps(targets).encode("utf-8")

    monkeypatch.setattr(ctrl_mod, "_cdp_http_request", _fake_http)

    assert ctrl_mod._unstick_cdp_pages_sync("http://127.0.0.1:9222", replace_all=False) == 0
    assert calls == [("GET", "http://127.0.0.1:9222/json/list")]

    # With replace_all=True (after repeated CDP connect timeouts), only non-blank page is closed
    # and no extra about:blank is created since BLANK1 already exists.
    calls.clear()
    assert ctrl_mod._unstick_cdp_pages_sync("http://127.0.0.1:9222", replace_all=True) == 1
    assert calls == [
        ("GET", "http://127.0.0.1:9222/json/list"),
        ("GET", "http://127.0.0.1:9222/json/close/OK1"),
    ]


def test_connect_cdp_unsticks_stuck_tab_and_keeps_cdp_on_offline_goto_failure(
    monkeypatch: Any,
) -> None:
    from whatsapp_phone.whatsapp.interface import WhatsAppLinkState

    async def _run() -> None:
        class _FakePage:
            url = "about:blank"

            async def expose_binding(self, _name: str, _fn: Any) -> None:
                return None

            def on(self, _evt: str, _fn: Any) -> None:
                return None

            async def evaluate(self, _js: str, _arg: Any = None) -> None:
                return None

            async def goto(self, _url: str, **_kwargs: Any) -> None:
                raise RuntimeError("net::ERR_INTERNET_DISCONNECTED")

        class _FakeContext:
            pages = [_FakePage()]

        class _FakeBrowser:
            contexts = [_FakeContext()]

        attempts = {"connect": 0, "unstick": 0}

        class _FakeChromium:
            async def connect_over_cdp(self, _url: str, timeout: int = 10_000) -> _FakeBrowser:
                attempts["connect"] += 1
                if attempts["connect"] == 1:
                    raise TimeoutError("BrowserType.connect_over_cdp: Timeout 10000ms exceeded.")
                return _FakeBrowser()

        class _FakePlaywright:
            chromium = _FakeChromium()

        ctrl = PlaywrightWhatsAppController()
        ctrl._playwright = _FakePlaywright()

        async def _fake_unstick(*, replace_all: bool = False) -> int:
            attempts["unstick"] += 1
            return 1

        monkeypatch.setattr(ctrl, "_try_unstick_cdp_pages", _fake_unstick)

        await ctrl._connect_cdp()
        assert attempts["connect"] == 2
        assert attempts["unstick"] == 1
        assert ctrl._cdp_connected is True
        assert ctrl._cdp_timeout_streak == 0
        assert ctrl._link_state == WhatsAppLinkState.LOADING

    asyncio.run(_run())


def test_browser_service_starts_on_about_blank_and_daemon_reads_journal() -> None:
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    browser_unit = (repo / "install" / "systemd" / "whatsapp-phone-browser.service").read_text(
        encoding="utf-8"
    )
    assert "about:blank" in browser_unit
    assert "https://web.whatsapp.com/" not in browser_unit

    daemon_unit = (repo / "install" / "systemd" / "whatsapp-phone.service").read_text(
        encoding="utf-8"
    )
    assert "systemd-journal" in daemon_unit


def test_disconnect_account_graceful_ui_logout() -> None:
    from whatsapp_phone.whatsapp.interface import WhatsAppLinkState

    async def _run() -> None:
        class _LogoutLocator:
            def __init__(self, page: Any, sel: str) -> None:
                self._page = page
                self._sel = sel

            @property
            def first(self) -> _LogoutLocator:
                return self

            async def is_visible(self) -> bool:
                return self._sel in self._page.visible

            async def click(self, *, timeout: int = 2000) -> None:
                self._page.clicks.append(self._sel)
                if self._sel == "button[aria-label='Menu']":
                    self._page.visible.add("div[role='button']:has-text('Log out')")
                elif self._sel == "div[role='button']:has-text('Log out')":
                    self._page.visible.add("div[role='dialog'] button:has-text('Log out')")
                elif self._sel == "div[role='dialog'] button:has-text('Log out')":
                    self._page.visible.discard("#pane-side")
                    self._page.visible.add("canvas[aria-label*='Scan']")

        class _LogoutPage:
            def __init__(self) -> None:
                self.visible: set[str] = {"#pane-side", "button[aria-label='Menu']"}
                self.clicks: list[str] = []
                self.goto_calls: list[str] = []
                self.keyboard = _FakeKeyboard(self)  # type: ignore[arg-type]
                self.pressed_keys: list[str] = []

            def locator(self, sel: str) -> _LogoutLocator:
                return _LogoutLocator(self, sel)

            async def evaluate(self, _script: str, arg: Any = None) -> Any:
                if isinstance(arg, list):
                    for sel in arg:
                        if sel in self.visible:
                            return {"matched": sel, "unsupported": False}
                    return {"matched": None, "unsupported": False}
                return None

            async def goto(self, url: str, **_kwargs: Any) -> None:
                self.goto_calls.append(url)

        page = _LogoutPage()
        ctrl = PlaywrightWhatsAppController()
        ctrl._page = page
        ctrl._cdp_connected = True
        ctrl._link_state = WhatsAppLinkState.LINKED
        ctrl._active_chat_phone = "+353871234567"

        ok = await ctrl.disconnect_account()
        assert ok is True
        assert page.clicks == [
            "button[aria-label='Menu']",
            "div[role='button']:has-text('Log out')",
            "div[role='dialog'] button:has-text('Log out')",
        ]
        assert page.goto_calls == []
        assert ctrl._active_chat_phone is None
        assert ctrl._link_state == WhatsAppLinkState.NEEDS_LINK

    asyncio.run(_run())


def test_disconnect_account_falls_back_to_storage_wipe_and_reload(
    monkeypatch: Any,
) -> None:
    from whatsapp_phone.whatsapp.interface import WhatsAppLinkState

    async def _run() -> None:
        cdp_calls: list[tuple[str, dict[str, Any]]] = []
        cookies_cleared = {"count": 0}
        cdp_detached = {"count": 0}

        class _FakeCdp:
            async def send(self, method: str, params: dict[str, Any]) -> None:
                cdp_calls.append((method, params))

            async def detach(self) -> None:
                cdp_detached["count"] += 1

        class _FakeContext:
            async def new_cdp_session(self, _page: Any) -> _FakeCdp:
                return _FakeCdp()

            async def clear_cookies(self) -> None:
                cookies_cleared["count"] += 1

        class _MissingLocator:
            @property
            def first(self) -> _MissingLocator:
                return self

            async def is_visible(self) -> bool:
                return False

        class _FallbackPage:
            def __init__(self) -> None:
                self.context = _FakeContext()
                self.goto_calls: list[str] = []
                self.reloaded = False

            def locator(self, _sel: str) -> _MissingLocator:
                return _MissingLocator()

            async def evaluate(self, _script: str, arg: Any = None) -> Any:
                if isinstance(arg, list):
                    if self.reloaded and "canvas[aria-label*='Scan']" in arg:
                        return {"matched": "canvas[aria-label*='Scan']", "unsupported": False}
                    if not self.reloaded and "#pane-side" in arg:
                        return {"matched": "#pane-side", "unsupported": False}
                    return {"matched": None, "unsupported": False}
                return None

            async def goto(self, url: str, **_kwargs: Any) -> None:
                self.goto_calls.append(url)
                self.reloaded = True

        real_sleep = asyncio.sleep
        ticks = [0.0]

        class _FastLoop:
            def time(self) -> float:
                ticks[0] += 0.6
                return ticks[0]

        monkeypatch.setattr(asyncio, "get_running_loop", lambda: _FastLoop())
        monkeypatch.setattr(asyncio, "sleep", lambda _s: real_sleep(0))

        page = _FallbackPage()
        ctrl = PlaywrightWhatsAppController()
        ctrl._page = page
        ctrl._cdp_connected = True
        ctrl._link_state = WhatsAppLinkState.LINKED

        ok = await ctrl.disconnect_account()
        assert ok is True
        assert cdp_calls == [
            (
                "Storage.clearDataForOrigin",
                {"origin": "https://web.whatsapp.com", "storageTypes": "all"},
            )
        ]
        assert cdp_detached["count"] == 1
        assert cookies_cleared["count"] == 1
        assert page.goto_calls == ["https://web.whatsapp.com/"]
        assert ctrl._link_state == WhatsAppLinkState.NEEDS_LINK

        # Disconnected browser returns False safely
        ctrl._cdp_connected = False
        assert await ctrl.disconnect_account() is False

    asyncio.run(_run())


def test_health_check_keeps_needs_link_during_phone_pairing_and_flags_disabled_web_calling() -> (
    None
):
    from whatsapp_phone.whatsapp.interface import WhatsAppLinkState

    async def _run() -> None:
        class _ProbePage:
            def __init__(self, probe_result: dict[str, bool]) -> None:
                self.probe_result = probe_result
                self.goto_calls: list[str] = []

            async def evaluate(self, script: str, arg: Any = None) -> Any:
                if "isErrorPage" in script:
                    return {"href": "https://web.whatsapp.com/", "isErrorPage": False}
                if isinstance(arg, dict) and "phoneInput" in arg:
                    return self.probe_result
                if isinstance(arg, dict) and "callGuardSels" in arg:
                    return {"action": "none", "text": ""}
                if isinstance(arg, list):
                    return {"matched": None, "unsupported": False}
                return None

            async def goto(self, url: str, **_kwargs: Any) -> None:
                self.goto_calls.append(url)

        # 1. Phone-number / pairing-code screen stays NEEDS_LINK (never flips to LOADING / reloads)
        page = _ProbePage(
            {
                "useHere": False,
                "nux": False,
                "loggedIn": False,
                "callingDisabled": False,
                "qr": False,
                "phoneLinking": True,
                "activeSync": False,
            }
        )
        ctrl = PlaywrightWhatsAppController()
        ctrl._page = page
        ctrl._cdp_connected = True
        ctrl._loading_since_ts = 1.0

        await ctrl._check_health_and_state()
        assert ctrl._link_state == WhatsAppLinkState.NEEDS_LINK
        assert ctrl._loading_since_ts is None
        assert page.goto_calls == []

        # 2. Logged-in account with Meta Web Calling disabled surfaces a clear UI warning
        page.probe_result = {
            "useHere": False,
            "nux": False,
            "loggedIn": True,
            "callingDisabled": True,
            "qr": False,
            "phoneLinking": False,
            "activeSync": False,
        }
        await ctrl._check_health_and_state()
        assert ctrl._link_state == WhatsAppLinkState.LINKED
        assert any("enable_web_calling=false" in w for w in ctrl.status().selector_warnings)

        # 3. Warning clears automatically once Web Calling is enabled
        page.probe_result["callingDisabled"] = False
        await ctrl._check_health_and_state()
        assert not any("enable_web_calling=false" in w for w in ctrl.status().selector_warnings)

    asyncio.run(_run())


def test_incoming_group_call_answer_decline_and_end_via_testid_and_aria_fallbacks() -> None:
    async def _run() -> None:
        # 1. Primary path: incoming group call matched via stable data-testid attributes
        page_testid = _FakeWhatsAppPage(
            visible={
                "[data-testid='voip-accept-call-button']",
                "[data-testid='voip-reject-call-button']",
            }
        )
        ctrl_testid = _make_controller(page_testid)
        assert await ctrl_testid.answer_incoming_call() is True
        assert page_testid.clicks == ["[data-testid='voip-accept-call-button']"]
        assert await ctrl_testid.end_call() is True
        assert page_testid.clicks[-1] == "[data-testid='voip-end-call-button']"

        # 2. Fallback path: incoming group call matched via Call controls Join/Ignore aria-labels
        join_sel = "[role='toolbar'][aria-label='Call controls'] button[aria-label='Join']"
        ignore_sel = "[role='toolbar'][aria-label='Call controls'] button[aria-label='Ignore']"
        page_join = _FakeWhatsAppPage(visible={join_sel, ignore_sel})
        ctrl_join = _make_controller(page_join)
        assert await ctrl_join.answer_incoming_call() is True
        assert page_join.clicks == [join_sel]

        # 3. Decline incoming group call via Ignore fallback and via voip-reject-call-button
        page_ignore = _FakeWhatsAppPage(visible={join_sel, ignore_sel})
        ctrl_ignore = _make_controller(page_ignore)
        assert await ctrl_ignore.decline_incoming_call() is True
        assert page_ignore.clicks == [ignore_sel]

        page_reject = _FakeWhatsAppPage(
            visible={
                "[data-testid='voip-accept-call-button']",
                "[data-testid='voip-reject-call-button']",
            }
        )
        ctrl_reject = _make_controller(page_reject)
        assert await ctrl_reject.decline_incoming_call() is True
        assert page_reject.clicks == ["[data-testid='voip-reject-call-button']"]

    asyncio.run(_run())


class _FakeSpaDirectPage:
    def __init__(
        self,
        *,
        open_result: dict[str, Any],
        poll_states: list[dict[str, Any]],
        prev_header: str = "Old Chat",
    ) -> None:
        self._open_result = dict(open_result)
        self._poll_states = list(poll_states)
        self.prev_header = prev_header
        self.clicks: list[str] = []
        self.poll_count = 0

    def locator(self, selector: str) -> _FakeNewChatLocator:
        return _FakeNewChatLocator(self, selector)  # type: ignore[arg-type]

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        # _dismiss_blocking_overlays / _dismiss_call_blocking_dialogs
        if isinstance(arg, dict) and "callGuardSels" in arg:
            return {"action": "none", "text": ""}
        if isinstance(arg, list):
            if any("header" in s for s in arg):
                return self.prev_header
            return False
        # _try_spa_direct_dial open call
        if isinstance(arg, dict) and "digits" in arg:
            return self._open_result
        # _try_spa_direct_dial poll call
        if isinstance(arg, dict) and "callSels" in arg:
            self.poll_count += 1
            if len(self._poll_states) > 1:
                return self._poll_states.pop(0)
            return self._poll_states[0]
        return None


def test_spa_direct_dial_waits_for_header_swap_and_clicks_voice_call() -> None:
    from whatsapp_phone.whatsapp.interface import CallAttemptResult, WhatsAppLinkState

    async def _run() -> None:
        call_sel = "#main header button[aria-label='Voice call']"
        page = _FakeSpaDirectPage(
            prev_header="Nik",
            open_result={
                "status": "opening",
                "chatId": "36039120973829@lid",
                "prevActiveId": "147249346670811@lid",
                "chatName": "Sister",
                "hasGetActive": True,
                "seq": 1,
                "via": "existing",
            },
            poll_states=[
                # 1-frame stale header race: activeId updated before React swapped header
                {
                    "activeId": "36039120973829@lid",
                    "title": "Nik",
                    "callSel": call_sel,
                    "openDoneSeq": 0,
                },
                # React swapped header -> safe to click Voice call
                {
                    "activeId": "36039120973829@lid",
                    "title": "Sister",
                    "callSel": call_sel,
                    "openDoneSeq": 0,
                },
            ],
        )
        ctrl = PlaywrightWhatsAppController()
        ctrl._page = page
        ctrl._cdp_connected = True
        ctrl._link_state = WhatsAppLinkState.LINKED

        res = await ctrl.place_voice_call("+353834404454")
        assert res == CallAttemptResult.RINGING
        assert page.poll_count == 2
        assert page.clicks == [call_sel]
        assert ctrl._active_chat_phone == "+353834404454"
        assert ctrl._active_chat_title == "Sister"

    asyncio.run(_run())


def test_spa_direct_dial_returns_not_on_whatsapp_fast() -> None:
    from whatsapp_phone.whatsapp.interface import CallAttemptResult, WhatsAppLinkState

    async def _run() -> None:
        page = _FakeSpaDirectPage(
            open_result={"status": "not_on_whatsapp"},
            poll_states=[],
        )
        ctrl = PlaywrightWhatsAppController()
        ctrl._page = page
        ctrl._cdp_connected = True
        ctrl._link_state = WhatsAppLinkState.LINKED

        res = await ctrl.place_voice_call("+15550100199")
        assert res == CallAttemptResult.NOT_ON_WHATSAPP
        assert page.clicks == []

    asyncio.run(_run())


def test_spa_direct_dial_falls_back_cleanly_when_unavailable() -> None:
    async def _run() -> None:
        page = _FakeSpaDirectPage(
            open_result={"status": "unavailable"},
            poll_states=[],
        )
        ctrl = PlaywrightWhatsAppController()
        ctrl._page = page
        ctrl._cdp_connected = True

        res = await ctrl._try_spa_direct_dial("+18166950982", t0=0.0)
        assert res is None
        assert page.clicks == []

    asyncio.run(_run())
