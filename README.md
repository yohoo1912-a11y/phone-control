# Phone Control for Windows

Control an iPhone from the Claude app. Claude is the brain: this repo only
gives it hands and eyes, as MCP tools. No API keys, no VPS, no Mac.

Forked from [bryanrg22/phone-control](https://github.com/bryanrg22/phone-control)
(MIT). The on-phone runner comes from Maestro's iOS XCTest driver (Apache-2.0, see
`runner/LICENSE`).

```
Claude app ──HTTPS (Tailscale Funnel)──► Windows PC  windows/server.py  (127.0.0.1:8788)
                                            │  pymobiledevice3, userspace tunnel (no admin)
                                            ▼
                     iPhone (Tailscale) :49152 RemotePairing → testmanagerd → runner app
                                        :22087 runner HTTP: tap / swipe / type / screenshot / tree
```

## What changed from upstream

| Upstream | Here |
|---|---|
| Linux VPS, systemd, Node server | Windows PC, logon task, Python server (`windows/`) |
| Server-side AI agent (GPT/Claude/Gemini keys) | Removed. Primitive tools; Claude in the Claude app decides |
| go-ios (patched) + kernel tunnel as root | pymobiledevice3 userspace tunnel + its XCUITest launcher, no admin |
| Build + install + pair on a Mac | Build on GitHub Actions macOS, install with Impactor, pair from Windows over USB |
| OAuth + connect code | A 256-bit secret in the connector URL path |

New runner route: `POST /openURL {"url": …}` (web links and deep links).

## Tools

`phone_status`, `get_screen` (accessibility tree as numbered text lines),
`screenshot` (JPEG, 1 px = 1 point), `tap` (point or element number, long press),
`swipe` (direction or points), `type_text` (clear / type / submit), `press`
(home, lock, keyboard keys), `open_app` (name or bundle id), `open_url`,
`list_apps`, and `batch` (several actions in one call, screen returned at the end).
Every action tool takes `then="screen" | "screenshot"` to return the result in the same call.

## Setup

See [windows/README.md](windows/README.md).
