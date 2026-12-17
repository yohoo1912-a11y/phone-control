"""
phone.py: keep an iPhone drivable from Windows, with no admin rights.

  PC ──Tailscale──► phone:49152  RemotePairing → userspace CoreDevice tunnel (pymobiledevice3)
                                  ├─ mount the Developer Disk Image if a reboot dropped it
                                  └─ start the XCUITest runner (testmanagerd), test testHttpServer
  PC ──tunnel──► phone:22087  the runner's HTTP API (tap, swipe, type, screenshot, tree …),
                             via a 127.0.0.1 relay inside this process

Everything runs in the server's asyncio loop. The tunnel lives as long as this
process; the runner lives as long as its XCTest session (the task below).
"""
from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
import io
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx
from PIL import Image as PILImage

from pymobiledevice3.exceptions import AlreadyMountedError, DeveloperModeIsNotEnabledError
from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
from pymobiledevice3.services.dvt.testmanaged.xcuitest import NSURL, TestConfig, XCUITestService
from pymobiledevice3.services.installation_proxy import InstallationProxyService
from pymobiledevice3.services.mobile_image_mounter import auto_mount

log = logging.getLogger("phone")

RUNNER_PORT = 22087
PAIRING_PORT = 49152      # RemotePairing's usual port; the real one is discovered if it moved
LOCKDOWN_PORT = 62078     # Wi-Fi sync (lockdown), never the pairing service
TEST_TO_RUN = "maestro_driver_iosUITests/testHttpServer"
TEST_BUNDLE_REL = "Frameworks/maestro-driver-iosUITests.framework"
TESTMANAGERD = "com.apple.dt.testmanagerd.remote"
RUNNER_START_TIMEOUT = 75.0


class PhoneError(RuntimeError):
    """An error whose message tells the person (or Claude) what to do."""


@dataclass
class PhoneConfig:
    udid: str
    address: str                      # the phone's Tailscale IPv4
    runner_token: str = ""            # the runner refuses requests without it
    runner_bundle: Optional[str] = None  # found automatically when unset


@dataclass
class Element:
    n: int
    kind: str
    text: str
    cx: int
    cy: int
    w: int
    h: int
    flags: list[str] = field(default_factory=list)


# XCUIElement.ElementType raw values → short names.
_TYPES = (
    "Any Other Application Group Window Sheet Drawer Alert Dialog Button RadioButton RadioGroup "
    "CheckBox DisclosureTriangle PopUpButton ComboBox MenuButton ToolbarButton Popover Keyboard Key "
    "NavigationBar TabBar TabGroup Toolbar StatusBar Table TableRow TableColumn Outline OutlineRow "
    "Browser CollectionView Slider PageIndicator ProgressIndicator ActivityIndicator SegmentedControl "
    "Picker PickerWheel Switch Toggle Link Image Icon SearchField ScrollView ScrollBar Text TextField "
    "SecureTextField DatePicker TextView Menu MenuItem MenuBar MenuBarItem Map WebView IncrementArrow "
    "DecrementArrow Timeline RatingIndicator ValueIndicator SplitGroup Splitter RelevanceIndicator "
    "ColorWell HelpTag Matte DockItem Ruler RulerMarker Grid LevelIndicator Cell LayoutArea LayoutItem "
    "Handle Stepper Tab TouchBar StatusItem"
).split()
_INTERACTIVE = {
    "Button", "Link", "Cell", "TextField", "SecureTextField", "SearchField", "TextView", "Switch",
    "Toggle", "Slider", "Key", "Tab", "Icon", "MenuItem", "SegmentedControl", "PickerWheel",
    "Stepper", "CheckBox", "RadioButton", "PageIndicator", "DatePicker",
}
_CONTAINERS = {"Other", "Group", "Window", "Application", "ScrollView", "Table", "CollectionView",
               "LayoutArea", "LayoutItem", "Any"}


_PORT_FILE = Path(__file__).with_name("logs") / "pairing-port.txt"


def _load_pair_port() -> int:
    try:
        return int(_PORT_FILE.read_text().strip())
    except Exception:
        return PAIRING_PORT


def _save_pair_port(port: int) -> None:
    with contextlib.suppress(Exception):
        _PORT_FILE.parent.mkdir(exist_ok=True)
        _PORT_FILE.write_text(str(port))


class Phone:
    def __init__(self, cfg: PhoneConfig) -> None:
        self.cfg = cfg
        # The runner is reached through the Apple tunnel, not the phone's Tailscale IP: iOS's
        # Tailscale app doesn't hand inbound connections to other apps. A loopback relay
        # (started once the tunnel is up) pipes each connection to the runner's port.
        self.base = ""
        self.relay: Optional[asyncio.base_events.Server] = None
        if len(cfg.runner_token) < 32:
            raise ValueError("runner_token missing or too short in config.json (re-run setup.ps1)")
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=4.0),
                                      headers={"X-Runner-Token": cfg.runner_token})
        self.lock = asyncio.Lock()          # one start-up / one action at a time
        self.tunnel: Optional[UserspaceRsdTunnel] = None
        self.rsd = None
        self.session: Optional[asyncio.Task] = None
        self.runner_bundle = cfg.runner_bundle
        self.size: Optional[tuple[int, int]] = None   # screen in points
        self.elements: dict[int, Element] = {}
        self.apps: dict[str, str] = {}               # bundle id → display name
        self.last_ok = 0.0
        self.last_used = 0.0                         # last tool call (monotonic)
        self.pair_port = _load_pair_port()           # iOS picks this port; it can change
        self.last_error: Optional[str] = None

    # ── health ────────────────────────────────────────────────────────────
    async def runner_alive(self) -> bool:
        if self.rsd is None or not self.base:
            return False
        try:
            r = await self.http.get(f"{self.base}/deviceInfo", timeout=4.0)
            if r.status_code == 200:
                d = r.json()
                self.size = (int(d["widthPoints"]), int(d["heightPoints"]))
                self.last_ok = time.monotonic()
                return True
        except Exception:
            pass
        return False

    async def _port_open(self, port: int, timeout: float = 4.0) -> bool:
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(self.cfg.address, port), timeout)
            w.close()
            return True
        except Exception:
            return False

    async def pairing_port_open(self) -> bool:
        if await self._port_open(self.pair_port):
            return True
        return bool(await self._find_pairing_ports())

    async def _find_pairing_ports(self) -> list[int]:
        """iOS gives the RemotePairing service a new port now and then (49152 is only the
        usual one). Find it: Bonjour first (same Wi-Fi, instant), else scan the phone's
        dynamic port range over Tailscale (~15 s). Returns open candidate ports."""
        try:
            from pymobiledevice3.bonjour import browse_remotepairing
            found = []
            for inst in await asyncio.wait_for(browse_remotepairing(timeout=3), 6):
                if inst.port not in found and await self._port_open(inst.port, 2.0):
                    found.append(inst.port)
            if found:
                log.info("pairing port from bonjour: %s", found)
                return found
        except Exception as e:
            log.info("bonjour lookup failed: %s", e)
        log.info("scanning %s for the pairing port", self.cfg.address)
        sem = asyncio.Semaphore(1500)

        async def probe(p: int) -> Optional[int]:
            async with sem:
                return p if await self._port_open(p, 1.0) else None

        ports = [p for p in range(49152, 65536) if p != LOCKDOWN_PORT]
        found = [p for p in await asyncio.gather(*(probe(p) for p in ports)) if p]
        log.info("open ports found by scan: %s", found)
        return found

    async def status(self) -> dict[str, Any]:
        runner = await self.runner_alive()
        return {
            "runner": "up" if runner else "down",
            "tunnel": "up" if self.rsd is not None else "down",
            "phone_reachable_on_wifi": await self.pairing_port_open() if not runner else None,
            "screen_points": self.size,
            "runner_bundle": self.runner_bundle,
            "last_error": self.last_error,
        }

    # ── bring-up ──────────────────────────────────────────────────────────
    async def ensure_ready(self) -> None:
        """Make the runner answer, building whatever is missing. Cheap when already up."""
        self.last_used = time.monotonic()
        if time.monotonic() - self.last_ok < 10 and self.session and not self.session.done():
            return
        async with self.lock:
            if await self.runner_alive():
                return
            try:
                await self._bring_up()
                self.last_error = None
            except PhoneError as e:
                self.last_error = str(e)
                raise
            except Exception as e:  # unexpected: keep the message, drop the tunnel so next try is clean
                self.last_error = f"{type(e).__name__}: {e}"
                log.exception("bring-up failed")
                await self._drop_tunnel()
                raise PhoneError(f"Could not start the phone session ({self.last_error}). "
                                 "Make sure the phone is unlocked, on Wi-Fi, with Tailscale connected, then retry.") from e

    async def _bring_up(self) -> None:
        await self._ensure_tunnel()
        await self._ensure_ddi()
        await self._ensure_bundle()
        await self._start_runner()

    async def _ensure_tunnel(self) -> None:
        if self.rsd is not None:
            try:  # cheap liveness check through the tunnel
                await asyncio.wait_for(self.rsd.get_value(key="ProductVersion"), 8)
                return
            except Exception:
                log.info("tunnel went stale; rebuilding")
                await self._drop_tunnel()
        candidates = [self.pair_port] if await self._port_open(self.pair_port) else await self._find_pairing_ports()
        if not candidates:
            raise PhoneError(
                "The phone isn't answering on Wi-Fi. A new session needs the phone on Wi-Fi with the "
                "Tailscale VPN connected (cellular can't start one). Check both, then retry.")
        last: Optional[Exception] = None
        for port in candidates[:6]:
            log.info("opening userspace tunnel to %s:%d", self.cfg.address, port)
            tunnel = UserspaceRsdTunnel(serial=self.cfg.udid, remotepairing_address=(self.cfg.address, port))
            try:
                self.rsd = await asyncio.wait_for(tunnel.aopen(), 45)
                if port != self.pair_port:
                    self.pair_port = port
                    _save_pair_port(port)
                break
            except Exception as e:
                last = e
                log.info("port %d is not the pairing service (%s)", port, type(e).__name__)
                with contextlib.suppress(Exception):
                    await tunnel.aclose()
        else:
            raise PhoneError(
                f"Tunnel to the phone failed ({type(last).__name__}: {last}). If the phone was just restarted, "
                "unlock it once. If this keeps happening, re-pair it over USB (see windows/README.md).") from last
        self.tunnel = tunnel
        log.info("tunnel up (iOS %s)", self.rsd.product_version)
        await self._start_relay()

    async def _start_relay(self) -> None:
        if self.relay is None:
            self.relay = await asyncio.start_server(self._relay_conn, "127.0.0.1", 0)
            port = self.relay.sockets[0].getsockname()[1]
            self.base = f"http://127.0.0.1:{port}"
            log.info("runner relay on %s", self.base)

    async def _relay_conn(self, creader: asyncio.StreamReader, cwriter: asyncio.StreamWriter) -> None:
        rsd = self.rsd
        if rsd is None:
            cwriter.close()
            return
        try:
            dreader, dwriter = await asyncio.wait_for(
                rsd.open_connection(rsd.service.address[0], RUNNER_PORT), 8)
        except Exception:
            cwriter.close()
            return

        async def pump(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            try:
                while data := await r.read(65536):
                    w.write(data)
                    await w.drain()
            except Exception:
                pass
            finally:
                with contextlib.suppress(Exception):
                    w.close()

        await asyncio.gather(pump(creader, dwriter), pump(dreader, cwriter))

    async def _ensure_ddi(self) -> None:
        if self._has_testmanagerd():
            return
        log.info("developer disk image not mounted; mounting (phone must be unlocked)")
        try:
            await auto_mount(self.rsd)
        except AlreadyMountedError:
            pass
        except DeveloperModeIsNotEnabledError as e:
            raise PhoneError("Developer Mode is off. On the phone: Settings › Privacy & Security › "
                             "Developer Mode → On, restart, and confirm.") from e
        except Exception as e:
            raise PhoneError(f"Couldn't mount the developer disk image ({type(e).__name__}: {e}). "
                             "Unlock the phone and retry; this PC also needs internet for it.") from e
        # The service list only refreshes on a new handshake.
        await self._drop_tunnel()
        await self._ensure_tunnel()
        if not self._has_testmanagerd():
            raise PhoneError("The developer disk image still isn't mounted. Unlock the phone and retry.")

    def _has_testmanagerd(self) -> bool:
        try:
            self.rsd.get_service_port(TESTMANAGERD)
            return True
        except Exception:
            return False

    async def _ensure_bundle(self) -> None:
        if self.runner_bundle:
            return
        apps = await InstallationProxyService(lockdown=self.rsd).get_apps(application_type="User")
        found = [b for b in apps if b.endswith(".xctrunner") or "maestro-driver-iosUITests" in b]
        if not found:
            raise PhoneError("The runner app isn't installed on the phone. Install runner.ipa with Impactor "
                             "(see windows/README.md), trust it in Settings › General › VPN & Device "
                             "Management, then retry.")
        self.runner_bundle = sorted(found, key=len)[0]
        log.info("runner bundle: %s", self.runner_bundle)

    async def _start_runner(self) -> None:
        if self.session and not self.session.done():
            self.session.cancel()
            with contextlib.suppress(BaseException):
                await self.session
        cfg = await TestConfig.create_for(self.rsd, self.runner_bundle)
        cfg.tests_to_run = [TEST_TO_RUN]
        # Impactor only signs .app/.appex/.framework/.dylib, so the build ships the
        # test bundle as Frameworks/<name>.framework instead of PlugIns/<name>.xctest.
        app_path = cfg.runner_app_info["Path"]
        test_bundle_url = f"file://{app_path}/{TEST_BUNDLE_REL}"
        plain = cfg.to_xctestconfiguration

        def to_xctestconfiguration(*a, **kw):
            x = plain(*a, **kw)
            x._config["testBundleURL"] = NSURL(None, test_bundle_url)
            return x

        cfg.to_xctestconfiguration = to_xctestconfiguration
        cfg.runner_app_env = {"RUNNER_TOKEN": self.cfg.runner_token, "HOST_NAME": "windows", "HOST_PLATFORM": "win32",
                              "HOST_ARMED_ISO": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                              "XCTestBundlePath": f"{app_path}/{TEST_BUNDLE_REL}"}
        svc = XCUITestService(self.rsd)
        self.session = asyncio.create_task(svc.run(cfg), name="xctest-session")
        self.session.add_done_callback(self._session_ended)
        deadline = time.monotonic() + RUNNER_START_TIMEOUT
        while time.monotonic() < deadline:
            await asyncio.sleep(1.5)
            if await self.runner_alive():
                log.info("runner up at %s", self.base)
                return
            if self.session.done():
                err = self.session.exception() if not self.session.cancelled() else None
                raise PhoneError(self._explain_session_failure(err))
        self.session.cancel()
        raise PhoneError("The runner didn't start in time. Unlock the phone; if it asks for your passcode "
                         "to enable UI Automation, enter it. Then retry.")

    @staticmethod
    def _explain_session_failure(err: Optional[BaseException]) -> str:
        text = f"{type(err).__name__}: {err}" if err else "session ended"
        low = text.lower()
        if "locked" in low or "passcode" in low or "timed out" in low:
            return "The phone is locked. Unlock it (and enter your passcode if it asks to enable UI Automation), then retry."
        if "trust" in low or "profile" in low or "not verified" in low or "0xe8008" in low:
            return ("iOS won't launch the runner yet: trust your Apple ID's developer profile in Settings › "
                    "General › VPN & Device Management, or re-install it with Impactor if it expired (free "
                    "Apple IDs: every 7 days).")
        return f"The runner session ended before it answered ({text}). Unlock the phone and retry."

    def _session_ended(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        err = task.exception()
        log.info("xctest session ended: %s", err or "normally")
        self.last_ok = 0.0

    async def _drop_tunnel(self) -> None:
        if self.session and not self.session.done():
            self.session.cancel()
        if self.tunnel is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.tunnel.aclose(), 5)
        self.tunnel = None
        self.rsd = None

    async def stop_if_idle(self, idle_seconds: float) -> bool:
        """End the XCTest session after idle_seconds without a tool call, so iOS removes its
        "Automation Running" banner. The next tool call starts it again (~10 s)."""
        if not (self.session and not self.session.done()):
            return False
        if time.monotonic() - self.last_used < idle_seconds:
            return False
        async with self.lock:
            if not (self.session and not self.session.done()) or \
                    time.monotonic() - self.last_used < idle_seconds:
                return False
            self.session.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(self.session, 5)
            self.last_ok = 0.0
            log.info("idle for %ds: runner session stopped", idle_seconds)
            return True

    async def close(self) -> None:
        await self._drop_tunnel()
        if self.relay is not None:
            self.relay.close()
        await self.http.aclose()

    # ── runner calls ──────────────────────────────────────────────────────
    async def _post(self, route: str, body: dict[str, Any], timeout: float = 30.0) -> httpx.Response:
        await self.ensure_ready()
        try:
            r = await self.http.post(f"{self.base}/{route}", json=body, timeout=timeout)
        except httpx.TransportError:
            self.last_ok = 0.0
            await self.ensure_ready()
            r = await self.http.post(f"{self.base}/{route}", json=body, timeout=timeout)
        if r.status_code >= 400:
            raise PhoneError(f"{route} failed: {r.text[:300]}")
        return r

    async def tap(self, x: float, y: float, hold: Optional[float] = None) -> None:
        body: dict[str, Any] = {"x": float(x), "y": float(y)}
        if hold:
            body["duration"] = float(hold)
        await self._post("touch", body)

    async def swipe(self, x1: float, y1: float, x2: float, y2: float, duration: float) -> None:
        await self._post("swipe", {"startX": x1, "startY": y1, "endX": x2, "endY": y2,
                                   "duration": duration, "appIds": []})

    async def drag(self, x1: float, y1: float, x2: float, y2: float, hold: float, duration: float) -> None:
        await self._post("drag", {"startX": x1, "startY": y1, "endX": x2, "endY": y2,
                                  "holdDuration": hold, "dragDuration": duration})

    async def type_text(self, text: str) -> None:
        await self._post("inputText", {"text": text, "appIds": []}, timeout=60)

    async def erase(self, count: int) -> None:
        await self._post("eraseText", {"charactersToErase": int(count), "appIds": []})

    async def press_button(self, button: str) -> None:
        await self._post("pressButton", {"button": button})

    async def press_key(self, key: str) -> None:
        await self._post("pressKey", {"key": key})

    async def launch(self, bundle_id: str) -> None:
        await self._post("launchApp", {"bundleId": bundle_id})

    async def terminate(self, bundle_id: str) -> None:
        await self._post("terminateApp", {"appId": bundle_id})

    async def open_url(self, url: str) -> None:
        await self._post("openURL", {"url": url})

    async def screenshot_jpeg(self, quality: int = 70) -> bytes:
        """Screenshot scaled to the screen's size in points, so image pixels = tap coordinates."""
        await self.ensure_ready()
        r = await self.http.get(f"{self.base}/screenshot", params={"compressed": "true"}, timeout=30)
        if r.status_code != 200:
            raise PhoneError(f"screenshot failed: {r.text[:200]}")
        img = PILImage.open(io.BytesIO(r.content)).convert("RGB")
        if self.size:
            w, h = self.size
            if img.width > img.height and w < h:  # landscape
                w, h = h, w
            img = img.resize((w, h), PILImage.LANCZOS)
        out = io.BytesIO()
        img.save(out, "JPEG", quality=quality, optimize=True)
        return out.getvalue()

    async def tree(self) -> dict[str, Any]:
        r = await self._post("viewHierarchy", {"appIds": [], "excludeKeyboardElements": False}, timeout=45)
        return r.json()

    # ── screen as text ────────────────────────────────────────────────────
    async def screen_text(self, max_items: int = 150) -> str:
        data = await self.tree()
        root = data.get("axElement", data)
        sw, sh = self.size or (10_000, 10_000)
        items: list[Element] = []
        seen: set[tuple] = set()
        app_name = ""

        def walk(node: dict[str, Any]) -> None:
            nonlocal app_name
            kind = _TYPES[node.get("elementType", 0)] if 0 <= node.get("elementType", 0) < len(_TYPES) else "Other"
            label = (node.get("label") or "").strip()
            value = (node.get("value") or "").strip() if isinstance(node.get("value"), str) else ""
            title = (node.get("title") or "").strip()
            ident = (node.get("identifier") or "").strip()
            placeholder = (node.get("placeholderValue") or "").strip()
            f = node.get("frame") or {}
            x, y, w, h = f.get("X", 0), f.get("Y", 0), f.get("Width", 0), f.get("Height", 0)
            if kind == "Application" and label and not app_name:
                app_name = label
            text = label or title or value or placeholder
            on_screen = w > 1 and h > 1 and x + w > 0 and y + h > 0 and x < sw and y < sh
            useful = (kind in _INTERACTIVE) or (text and kind not in _CONTAINERS) or (text and kind == "Other" and w * h < sw * sh * 0.5)
            if on_screen and useful:
                cx, cy = int(max(0, x) + min(w, sw - max(0, x)) / 2), int(max(0, y) + min(h, sh - max(0, y)) / 2)
                key = (kind, text, cx, cy)
                if key not in seen:
                    seen.add(key)
                    flags = []
                    if value and value != text:
                        flags.append(f'value="{value[:80]}"')
                    if placeholder and placeholder != text:
                        flags.append(f'placeholder="{placeholder[:40]}"')
                    if not text and ident:
                        flags.append(f"id={ident[:40]}")
                    if node.get("hasFocus"):
                        flags.append("focused")
                    if node.get("selected"):
                        flags.append("selected")
                    if node.get("enabled") is False:
                        flags.append("disabled")
                    items.append(Element(len(items) + 1, kind, text[:120], cx, cy, int(w), int(h), flags))
            for c in node.get("children") or []:
                walk(c)

        walk(root)
        self.elements = {e.n: e for e in items}
        shown = items[:max_items]
        head = f"App: {app_name or 'unknown'} | screen {sw}x{sh} points | {len(items)} elements"
        lines = [head]
        for e in shown:
            t = f' "{e.text}"' if e.text else ""
            extra = (" " + " ".join(e.flags)) if e.flags else ""
            lines.append(f"#{e.n} {e.kind}{t} @{e.cx},{e.cy} [{e.w}x{e.h}]{extra}")
        if len(items) > len(shown):
            lines.append(f"… {len(items) - len(shown)} more not shown (scroll or raise max_items)")
        if not items:
            lines.append("(no readable elements: try screenshot)")
        return "\n".join(lines)

    # ── apps ──────────────────────────────────────────────────────────────
    async def list_apps(self, refresh: bool = False) -> dict[str, str]:
        if self.apps and not refresh:
            return self.apps
        await self.ensure_ready()
        raw = await InstallationProxyService(lockdown=self.rsd).get_apps(application_type="Any")
        apps = {}
        for bid, info in raw.items():
            if bid.endswith(".xctrunner"):
                continue
            hidden = "hidden" in [str(t).lower() for t in info.get("SBAppTags", [])]
            name = info.get("CFBundleDisplayName") or info.get("CFBundleName") or bid
            if not hidden:
                apps[bid] = str(name)
        self.apps = apps
        return apps

    async def resolve_app(self, name_or_id: str) -> str:
        q = name_or_id.strip()
        apps = await self.list_apps()
        if q in apps:
            return q
        low = q.lower()
        exact = [b for b, n in apps.items() if n.lower() == low]
        if exact:
            return exact[0]
        part = [b for b, n in apps.items() if low in n.lower()]
        if len(part) == 1:
            return part[0]
        if part:
            raise PhoneError(f'"{q}" matches several apps: ' + ", ".join(f"{apps[b]} ({b})" for b in part[:8]))
        if "." in q:
            return q  # trust a bundle id we don't know about
        raise PhoneError(f'No installed app called "{q}". Use list_apps to see names.')
