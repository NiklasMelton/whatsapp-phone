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
        if "Accept" in selector:
            if self.popup_on_first_accept:
                self.popup_on_first_accept = False
                self.camera_dialog_open = True
                return
            if not self.accept_stuck:
                self.visible.discard("button[aria-label='Accept']")
                self.visible.discard("button[aria-label='Decline']")
                self.visible.add("button[aria-label='End call']")
                self.visible.add("[data-testid='voip-container-video-call']")
            return
        if "Decline" in selector:
            self.visible.discard("button[aria-label='Accept']")
            self.visible.discard("button[aria-label='Decline']")
            return
        if "End call" in selector:
            self.visible.discard("button[aria-label='End call']")
            self.visible.discard("[data-testid='voip-container-video-call']")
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
