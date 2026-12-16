"""
server.py: MCP server that exposes an iPhone as primitive tools.

No model runs here. Claude (in the Claude app, via a custom connector) is the
brain: it reads the screen with get_screen / screenshot and acts with tap,
swipe, type_text … or several at once with batch.

Listens on 127.0.0.1 only. Tailscale Funnel publishes it over HTTPS; the
connector URL carries a long random secret in its path, so only someone who
has the URL can reach the tools.

  python server.py            run (reads config.json next to this file)
"""
from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import sys
import os
from contextlib import asynccontextmanager
from pathlib import Path

# Under pythonw.exe (the hidden autostart) there is no console: stdout/stderr
# are None and uvicorn's logging setup crashes on them.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")
from typing import Any, Literal, Optional

import uvicorn
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from phone import Phone, PhoneConfig, PhoneError

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "config.json").read_text(encoding="utf-8-sig"))  # PowerShell 5.1 writes a BOM

LOG_DIR = HERE / "logs"
LOG_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.handlers.RotatingFileHandler(LOG_DIR / "server.log", maxBytes=2_000_000, backupCount=3,
                                                   encoding="utf-8"),
              logging.StreamHandler(sys.stderr)],
)
log = logging.getLogger("server")

phone = Phone(PhoneConfig(udid=CONFIG["udid"], address=CONFIG["phone_address"],
                          runner_token=CONFIG.get("runner_token", ""),
                          runner_bundle=CONFIG.get("runner_bundle") or None))

INSTRUCTIONS = """\
You control a real iPhone. Coordinates are in screen points (origin top-left); screenshots are
scaled so image pixels equal points.
Loop: look (get_screen; use screenshot when the text tree is empty or you need visuals) → act →
look again. Prefer tap(element=N) with N from the latest get_screen. Use batch to chain several
actions you are sure of (for example tap a field, type, press return) and get the screen back
in the same call. Open apps with open_app (name or bundle id) and links/deep links with open_url.
If a tool says the phone is locked, unreachable or needs a passcode, tell the user exactly that
and stop; never try to guess or enter a passcode. Ask the user before sending messages, buying,
deleting, or changing account settings.
"""

mcp = MCPServer(name="iphone", title="iPhone", instructions=INSTRUCTIONS)

Direction = Literal["up", "down", "left", "right"]


# ── action core (shared by the single tools and batch) ─────────────────────
async def _xy(x: Optional[float], y: Optional[float], element: Optional[int]) -> tuple[float, float, str]:
    if element is not None:
        e = phone.elements.get(int(element))
        if not e:
            raise PhoneError(f"No element #{element} in the last get_screen. Call get_screen again.")
        return e.cx, e.cy, f'#{e.n} {e.kind} "{e.text}"'
    if x is None or y is None:
        raise PhoneError("Give element=N, or both x and y.")
    return float(x), float(y), f"({x:.0f},{y:.0f})"


def _swipe_vector(direction: str, x: Optional[float], y: Optional[float], distance: Optional[float]):
    w, h = phone.size or (390, 844)
    cx = w / 2 if x is None else x
    cy = h / 2 if y is None else y
    d = distance or (h * 0.45 if direction in ("up", "down") else w * 0.6)
    dx, dy = {"up": (0, -d), "down": (0, d), "left": (-d, 0), "right": (d, 0)}[direction]
    clamp = lambda v, hi: max(2, min(hi - 2, v))
    return cx, cy, clamp(cx + dx, w), clamp(cy + dy, h)


async def run_action(a: dict[str, Any]) -> str:
    kind = a.get("action")
    if kind == "tap":
        x, y, what = await _xy(a.get("x"), a.get("y"), a.get("element"))
        await phone.tap(x, y, a.get("hold_seconds"))
        return f"tapped {what}" + (f" (held {a['hold_seconds']}s)" if a.get("hold_seconds") else "")
    if kind == "swipe":
        if a.get("direction"):
            x1, y1, x2, y2 = _swipe_vector(a["direction"], a.get("x"), a.get("y"), a.get("distance"))
        else:
            x1, y1, x2, y2 = (float(a[k]) for k in ("start_x", "start_y", "end_x", "end_y"))
        await phone.swipe(x1, y1, x2, y2, float(a.get("duration") or 0.3))
        return f"swiped ({x1:.0f},{y1:.0f})→({x2:.0f},{y2:.0f})"
    if kind == "drag":
        await phone.drag(float(a["start_x"]), float(a["start_y"]), float(a["end_x"]), float(a["end_y"]),
                         float(a.get("hold_seconds") or 0.6), float(a.get("duration") or 0.6))
        return "dragged"
    if kind == "type":
        if a.get("clear_chars"):
            await phone.erase(int(a["clear_chars"]))
        if a.get("text"):
            await phone.type_text(str(a["text"]))
        if a.get("submit"):
            await phone.press_key("return")
        return f"typed {len(a.get('text') or '')} chars" + (" + return" if a.get("submit") else "")
    if kind == "press":
        k = a["key"]
        if k in ("home", "lock"):
            await phone.press_button(k)
        else:
            await phone.press_key(k)
        return f"pressed {k}"
    if kind == "open_app":
        bid = await phone.resolve_app(a["app"])
        await phone.launch(bid)
        return f"opened {phone.apps.get(bid, bid)} ({bid})"
    if kind == "close_app":
        bid = await phone.resolve_app(a["app"])
        await phone.terminate(bid)
        return f"closed {bid}"
    if kind == "open_url":
        await phone.open_url(a["url"])
        return f"opened {a['url']}"
    if kind == "wait":
        s = max(0.0, min(float(a.get("seconds", 1)), 15.0))
        await asyncio.sleep(s)
        return f"waited {s}s"
    raise PhoneError(f"unknown action {kind!r}")


async def _after(then: str) -> list[Any]:
    if then == "screen":
        await asyncio.sleep(0.6)
        return [await phone.screen_text()]
    if then == "screenshot":
        await asyncio.sleep(0.6)
        return [Image(data=await phone.screenshot_jpeg(), format="jpeg")]
    return []


async def _single(action: dict[str, Any], then: str) -> list[Any] | str:
    msg = await run_action(action)
    rest = await _after(then)
    return [msg, *rest] if rest else msg


Then = Literal["none", "screen", "screenshot"]


# ── tools ──────────────────────────────────────────────────────────────────
@mcp.tool()
async def phone_status() -> str:
    """Connection state: is the runner up, is the phone reachable, screen size, last error.
    Starts the phone session if it isn't running yet."""
    try:
        await phone.ensure_ready()
    except PhoneError as e:
        return json.dumps({**await phone.status(), "problem": str(e)}, indent=1)
    return json.dumps(await phone.status(), indent=1)


@mcp.tool()
async def get_screen(max_items: int = 150) -> str:
    """What's on screen now, as text: the foreground app, then one line per visible element:
    `#N Type "label" @x,y [wxh] flags`. @x,y is the element's center in points: pass N to
    tap(element=N). Cheaper and more exact than a screenshot; use screenshot for images, maps,
    games or when this list looks empty."""
    return await phone.screen_text(max_items=max_items)


@mcp.tool()
async def screenshot(quality: int = 60) -> Image:
    """JPEG of the screen, scaled so 1 image pixel = 1 point (same coordinates as tap)."""
    return Image(data=await phone.screenshot_jpeg(quality=max(20, min(quality, 90))), format="jpeg")


@mcp.tool()
async def tap(x: Optional[float] = None, y: Optional[float] = None, element: Optional[int] = None,
              hold_seconds: Optional[float] = None, then: Then = "none") -> Any:
    """Tap a point, or an element number from the last get_screen. hold_seconds > 0 makes it a
    long press. then="screen"/"screenshot" returns the screen after the tap."""
    return await _single({"action": "tap", "x": x, "y": y, "element": element, "hold_seconds": hold_seconds}, then)


@mcp.tool()
async def swipe(direction: Optional[Direction] = None, x: Optional[float] = None, y: Optional[float] = None,
                distance: Optional[float] = None, start_x: Optional[float] = None, start_y: Optional[float] = None,
                end_x: Optional[float] = None, end_y: Optional[float] = None, duration: float = 0.3,
                then: Then = "none") -> Any:
    """Swipe. Either direction (the way the FINGER moves: "up" scrolls content down / reveals
    more below; starts at screen center or at x,y) or explicit start_/end_ points. Swipe up
    from the very bottom edge (y = screen height - 5) to go home; down from the top-right
    corner for Control Center."""
    return await _single({"action": "swipe", "direction": direction, "x": x, "y": y, "distance": distance,
                          "start_x": start_x, "start_y": start_y, "end_x": end_x, "end_y": end_y,
                          "duration": duration}, then)


@mcp.tool()
async def type_text(text: str = "", submit: bool = False, clear_chars: int = 0, then: Then = "none") -> Any:
    """Type into the focused field (tap the field first). clear_chars deletes that many
    characters first; submit presses return after typing."""
    return await _single({"action": "type", "text": text, "submit": submit, "clear_chars": clear_chars}, then)


@mcp.tool()
async def press(key: Literal["home", "lock", "return", "delete", "tab", "space", "escape"],
                then: Then = "none") -> Any:
    """Press the home button (go to home screen), the lock button, or a keyboard key."""
    return await _single({"action": "press", "key": key}, then)


@mcp.tool()
async def open_app(app: str, then: Then = "screen") -> Any:
    """Open (or bring to front) an app by its name as shown on the home screen ("Settings",
    "WhatsApp") or bundle id ("com.apple.Preferences")."""
    return await _single({"action": "open_app", "app": app}, then)


@mcp.tool()
async def open_url(url: str, then: Then = "screen") -> Any:
    """Open a web URL in Safari, or a deep link / universal link in the app that handles it
    (e.g. "maps://?q=coffee", "https://wa.me/15551234567", "prefs:root=WIFI")."""
    return await _single({"action": "open_url", "url": url}, then)


@mcp.tool()
async def list_apps(refresh: bool = False) -> str:
    """Installed apps: display name and bundle id, one per line."""
    apps = await phone.list_apps(refresh=refresh)
    return "\n".join(f"{n} | {b}" for b, n in sorted(apps.items(), key=lambda kv: kv[1].lower()))


@mcp.tool()
async def batch(actions: list[dict[str, Any]], then: Then = "screen", stop_on_error: bool = True) -> Any:
    """Run several actions in order in ONE call, then return the screen (then="screen", the
    default), a screenshot, or nothing. Each action is an object with "action" and its fields:
      {"action":"tap","element":5} | {"action":"tap","x":200,"y":400,"hold_seconds":1}
      {"action":"swipe","direction":"up"} | {"action":"swipe","start_x":..,"start_y":..,"end_x":..,"end_y":..}
      {"action":"type","text":"hello","submit":true,"clear_chars":0}
      {"action":"press","key":"home|lock|return|delete|tab|space|escape"}
      {"action":"open_app","app":"Settings"} | {"action":"close_app","app":"Safari"}
      {"action":"open_url","url":"https://…"} | {"action":"wait","seconds":1.5}
      {"action":"drag","start_x":..,"start_y":..,"end_x":..,"end_y":..,"hold_seconds":0.6}
    Element numbers refer to the get_screen BEFORE the batch, so only chain element taps that
    don't change the screen in between, or use coordinates/waits."""
    if not actions:
        raise PhoneError("actions is empty")
    if len(actions) > 30:
        raise PhoneError("at most 30 actions per batch")
    lines = []
    for i, a in enumerate(actions, 1):
        try:
            lines.append(f"{i}. {await run_action(a)}")
        except Exception as e:
            lines.append(f"{i}. FAILED {a.get('action')}: {e}")
            if stop_on_error:
                lines.append(f"stopped; {len(actions) - i} action(s) not run")
                break
    return ["\n".join(lines), *await _after(then)]


# ── keep-warm: start the session on its own once the phone is reachable ────
async def keep_warm() -> None:
    backoff = 60
    while True:
        await asyncio.sleep(backoff)
        try:
            if await phone.runner_alive():
                backoff = 60
                continue
            await phone.ensure_ready()
            log.info("keep-warm: session started")
            backoff = 60
        except Exception as e:
            log.info("keep-warm: %s", e)
            backoff = min(backoff * 2, 900)


# ── idle stop: end the session when unused, so the phone's "Automation Running" banner goes ──
async def idle_stop(idle_seconds: float) -> None:
    while True:
        await asyncio.sleep(5)
        try:
            await phone.stop_if_idle(idle_seconds)
        except Exception:
            log.exception("idle stop failed")


def build_app():
    secret = CONFIG["secret"]
    host = CONFIG.get("public_host", "")
    allowed = ["127.0.0.1:*", "localhost:*", "[::1]:*"] + ([host, f"{host}:*"] if host else [])
    origins = ["http://127.0.0.1:*", "http://localhost:*", "https://claude.ai", "https://*.claude.ai"] + \
              ([f"https://{host}"] if host else [])
    app = mcp.streamable_http_app(
        streamable_http_path=f"/{secret}/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                                     allowed_hosts=allowed, allowed_origins=origins),
        host="127.0.0.1",
    )
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a):
        # keep_warm and idle stop pull opposite ways: idle stop wins when both are set.
        idle = float(CONFIG.get("idle_stop_seconds", 60))
        if idle > 0:
            task = asyncio.create_task(idle_stop(idle))
        else:
            task = asyncio.create_task(keep_warm()) if CONFIG.get("keep_warm", True) else None
        async with inner(a):
            yield
        if task:
            task.cancel()
        await phone.close()

    app.router.lifespan_context = lifespan

    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def healthz(_req):
        return JSONResponse({"ok": True, **(await phone.status())})

    # Behind the secret too: Funnel publishes every path on this port.
    app.router.routes.append(Route(f"/{secret}/healthz", healthz))
    return app


if __name__ == "__main__":
    port = int(CONFIG.get("port", 8788))
    log.info("starting on 127.0.0.1:%d", port)
    uvicorn.run(build_app(), host="127.0.0.1", port=port, log_level="warning")
