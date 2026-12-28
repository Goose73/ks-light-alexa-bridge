# KS Light Alexa Bridge

I made this so I can control my **KS Light** (Keepsmile) LED strip with my **Echo Dot** by voice — including from bed without grabbing my phone.

## The problem

My LED strip is Bluetooth Low Energy only. The KS Light phone app talks to it over BLE, and there is no Wi-Fi and no official Alexa skill for it.

I had already worked out the BLE protocol for my Windows `ks` terminal tool and my Gooses Hub Android app. The packets are pretty simple:

| Action | Packet (hex) |
| --- | --- |
| On | `5B F0 00 B5` |
| Off | `5B 0F 00 B5` |
| Colour + brightness | `5A 00 01 RR GG BB 00 LL 00 A5` |
| Query state | `5F 01 00 F5` |
| State report (notify) | `5F 06 .. F0 .. RR GG BB .. LL ..` |

An Echo Dot can't send Bluetooth packets to random devices, so something has to sit in the middle. I already have a Raspberry Pi that is always on and in range of the strip, so I put a small bridge service on it.

## How it works

```
Echo Dot  ──▶  Alexa  ──HTTPS──▶  Tailscale Funnel (port 443)
                                       └─▶ ks_bridge.py (127.0.0.1:8791)
                                              └─ BLE ──▶ KS03 LED controller
```

- **`ks_bridge.py`** runs on the Pi. It's a tiny HTTP server:
  - `POST /alexa` receives the Alexa custom-skill requests, checks the signature and timestamp against Amazon's certificate, then converts the intent into BLE frames.
  - `GET /health` shows the last known light state.
  - It connects to the strip only while sending a command and disconnects straight away, so the phone app and the PC `ks` tool can still connect whenever they want.
  - It remembers the last colour/brightness in `state.json`, because the strip's colour packet needs both values every time.
- **The Alexa skill** ("KS Light", English UK) is a custom skill whose interaction model lives in [`skill/interaction-model-en-GB.json`](skill/interaction-model-en-GB.json).
- **The endpoint** is exposed on port 443 through a Tailscale Funnel on a second lightweight Tailscale node called `ks-light-alexa`, so the main Pi's dashboard stays private. (Alexa only accepts HTTPS on port 443, and it rejects wildcard certificates.)

### Voice commands

Newer Alexa firmware didn't like invoking my unfinished skill by voice directly, so I added some **Alexa Routines** in the Alexa app. Each routine has a voice trigger and a *Customised* action that runs `ask ks light to ...`:

| I say | It does |
| --- | --- |
| "Alexa, turn on the lights" | Lights on |
| "Alexa, turn off the lights" | Lights off |
| "Alexa, red lights" | Red |
| "Alexa, blue lights" | Blue |
| "Alexa, white lights" | White |
| "Alexa, lights twenty percent" | Brightness 20% |
| "Alexa, lights fifty percent" | Brightness 50% |
| "Alexa, lights hundred percent" | Brightness 100% |

The bridge is set to `silent_success: true`, so the lights just change with no "OK, turning the lights on" chatter (it still says something if the lights can't be reached).

## Files

| File | What it is |
| --- | --- |
| `ks_bridge.py` | The bridge service (Python 3, `bleak` for Bluetooth, `cryptography` for the Alexa signature check) |
| `skill/interaction-model-en-GB.json` | Custom skill interaction model (invocation name `ks light`) |
| `tests/test_ks_bridge.py` | 33 unit tests (packets, colour names, every intent, HTTP, silent mode) |
| `ks-light-bridge.service` | systemd unit for the Pi |
| `install-pi.sh` | Copies everything to `/home/pihub/ks-alexa-bridge`, runs the tests and (re)starts the service |
| `config.example.json` | Example config — copy to `config.json` and put your strip's name/address in |

## Setting it up

1. **Find your strip's Bluetooth name and address** (mine was a `KS03~...` device, findable with any BLE scanner).
2. **Configure the Pi:**
   ```bash
   # on the Pi
   sudo apt install python3 python3-pip bluetooth
   python3 -m pip install bleak cryptography
   ```
   Copy the files to `/home/pihub/ks-alexa-bridge`, copy `config.example.json` to `config.json` and fill in `name` and `address`.
3. **Install the service:**
   ```bash
   sudo bash install-pi.sh
   ```
   It runs the unit tests first, then installs and starts `ks-light-bridge.service`.
   Quick local test: `python3 ks_bridge.py set on` and `python3 ks_bridge.py state`.
4. **Get a public HTTPS endpoint on port 443.** I used Tailscale Funnel on a separate tiny node:
   ```bash
   sudo tailscaled --tun=userspace-networking --statedir=/var/lib/tailscale-ks \
     --socket=/run/tailscale-ks/tailscaled.sock --port=0 &
   sudo tailscale --socket=/run/tailscale-ks/tailscaled.sock up --hostname=ks-light-alexa
   sudo tailscale --socket=/run/tailscale-ks/tailscaled.sock funnel --bg --https=443 http://127.0.0.1:8791
   ```
   The endpoint is then `https://ks-light-alexa.<your-tailnet>.ts.net/alexa` (Tailscale gives it a proper hostname certificate, not a wildcard).
5. **Alexa Developer Console:** create a Custom skill (English UK, *Provision your own*), paste the JSON from `skill/` into the interaction-model JSON editor, build it, then set the HTTPS endpoint to the URL above (certificate type: *trusted certificate authority*), save and build again. Enable testing (Development) and enable the skill in the Alexa app.
6. **Routines:** in the Alexa app, create the routines from the table above. For each one: *Add New → Add an event → Voice* with the phrase, then *Add an action → Customised* and type e.g. `ask ks light to turn on the lights`. Save.
7. **`alexa_app_id`**: once the skill exists, paste its Skill ID into `config.json` and restart the service, so the bridge only accepts requests for my skill.

## Notes

- The bridge listens on `127.0.0.1:8791` only — the Funnel is the only public part, and `/alexa` rejects anything that isn't correctly signed by Amazon.
- `verify_alexa` (default on) checks the certificate SAN against `echo-api.amazon.com` / `echo.api.amazon.com` and accepts SHA-256 or SHA-1 RSA signatures (my EU requests were signed with SHA-1).
- The Echo Dot 3rd gen has no Matter, so a custom skill (plus the routines) was the only route.
- Colour names: white, warm white, cool white, blue, cyan, red, green, purple, pink, amber, orange, yellow, or any `#RRGGBB` via the CLI.

## Licence

MIT — see [LICENSE](LICENSE).
