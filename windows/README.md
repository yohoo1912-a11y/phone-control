# Windows setup

Tested target: Windows 11, iPhone on iOS 27.3. Needs iOS 17.4 or later.

## Once

1. **PC tools:** Python 3.13, Git, GitHub CLI, Tailscale, iTunes plus
   *Apple Mobile Device Support* (the USB driver), and Impactor.
2. **Tailscale** on the PC and the iPhone, same account. On the iPhone, open
   Tailscale › Settings and turn on **VPN On Demand** so it reconnects by itself after a reboot.
   In the Tailscale admin console, enable **HTTPS certificates** and **Funnel** for this PC.
3. **Build the runner:** push this repo to GitHub. The *Build runner IPA* workflow runs on
   macOS. Then:
   ```powershell
   gh run download --pattern "runner-ipa-*" --dir dist
   ```
4. **Install it:** open Impactor, sign in with your Apple ID, plug in the iPhone, choose
   `dist\runner.ipa`, install. Then on the phone:
   - Settings › General › VPN & Device Management › your Apple ID › **Trust**.
   - Settings › Privacy & Security › **Developer Mode** › On. Restart and confirm.
5. **Pair + server + Funnel:** with the phone plugged in and unlocked:
   ```powershell
   powershell -ExecutionPolicy Bypass -File windows\setup.ps1
   ```
   It prints the connector URL and also saves it in `windows\connector-url.txt`.
6. **Claude app:** Settings › Connectors › Add custom connector. Paste the URL and leave the
   OAuth fields empty. In a chat, enable the connector and pick your model.

## Every day

- The server starts when you sign in to Windows, and restarts itself if it crashes.
- **Starting** a session needs the phone on **Wi-Fi** with Tailscale connected. Once it's running,
  it also works on cellular.
- **After a phone reboot:** unlock it once. On the first session the phone asks for your passcode
  to enable UI Automation; enter it. The disk image is remounted automatically.
- **Free Apple ID:** the signature expires after 7 days. Re-install `runner.ipa` with Impactor
  (it keeps your settings). A paid developer account lasts a year.

## Troubleshooting

| Symptom | Fix |
|---|---|
| "isn't answering on Wi-Fi" | Phone on Wi-Fi? Tailscale on the phone connected? |
| "Developer Mode is off" | Settings › Privacy & Security › Developer Mode |
| "runner isn't installed" / "won't launch" | Re-install with Impactor, then trust the profile |
| Tunnel keeps failing | Plug in by USB, re-run `setup.ps1` (re-pairs) |

Log: `windows\logs\server.log`. Health check (local only):
`http://127.0.0.1:8788/<secret>/healthz`.
