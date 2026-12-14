# Setup portal: phone setup for NTRIP + Wi-Fi at every boot

At boot the Jetson's Wi-Fi dongle becomes an **access point**. A phone joins
it and opens a small web page to enter the **BIG NTRIP account** and choose
the **Wi-Fi network** the Jetson should use. The Jetson then switches back to
**client mode**, joins that network, and starts `main.py` (GPS + RTK +
recorder) with those settings.

## Using it

1. Power on the Jetson and wait about 1 minute.
2. On the phone, join Wi-Fi **`Jetson-Setup`** (password **`jetsonsetup`**).
   Most phones then show "Sign in to network" and open the page by
   themselves. If not, open **http://10.42.0.1** in the browser.
   Android may warn "no internet"; choose to stay connected.
3. **Step 1 – NTRIP caster:** host/IP, port, mountpoint, username, password.
   The saved values are filled in. Leave the password blank to keep the
   saved one.
4. **Step 2 – Wi-Fi:** pick a network from the list (scanned at boot), or type
   one under "Other". Saved networks need no password.
5. Tap **Finish setup and connect**. The phone loses `Jetson-Setup`; this is
   expected. The Jetson joins the network and the recorder starts in the
   autostart terminal.

If joining fails (wrong password, out of range), `Jetson-Setup` comes back
within about a minute. Reconnect and the page shows the error.

**Tip for RTK in the field:** turn on the phone's hotspot *before* powering
the Jetson and choose it in step 2. The Jetson then reaches the NTRIP caster
through the phone's mobile data.

## Files

| File | Purpose |
|---|---|
| `portal.py` | Access point, web pages, saves settings, switches to client mode |
| `portal_config.json` | AP name/password/channel, timeouts, `auto_continue_seconds` |
| `launch_recorder.sh` | Called by `~/.bashrc`: waits for setup, then runs `main.py` |
| `jetson-setup-portal.service.in` | systemd service template (installed by `install.sh`) |
| `dnsmasq-captive.conf` | Captive portal DNS (phone opens the page automatically) |
| `install.sh` / `uninstall.sh` | Install or completely remove (run with `sudo`) |

Where settings are stored:

- NTRIP: `../ntrip_secrets.py` (chmod 600, git-ignored). `config.py` reads the
  host, port, mountpoint, user and password from it.
- Wi-Fi passwords: NetworkManager (`/etc/NetworkManager/system-connections`, root-only).

## Options (`portal_config.json`)

- `ap_ssid`, `ap_password` (8+ characters), `ap_channel`: change the setup
  network. **Change the default password.**
- `auto_continue_seconds`: `0` (default) waits for the phone forever. For
  example `300` means: if nobody opens the page within 5 minutes, use the
  saved Wi-Fi and NTRIP settings and start the recorder anyway.

## Behaviour notes

- `main.py` is started only by the **desktop autostart terminal**. SSH logins
  never start it (a second copy fights over the GPIO pins), and a second
  desktop terminal says "Already started".
- If the portal service is disabled or fails, `main.py` starts directly with
  the saved settings, as before.
- The service never leaves `wlan0` stuck in AP mode: on stop or crash it
  takes the access point down and NetworkManager reconnects.
- While in AP mode the Jetson is **not** on the lab network. SSH to
  `192.168.11.138` works again after setup is finished.

## Commands

```bash
sudo ./install.sh                                # install (once)
sudo ./uninstall.sh                              # remove, restore old autostart
systemctl status jetson-setup-portal             # service state
journalctl -u jetson-setup-portal -b             # this boot's portal log
cat /run/jetson-setup/state.json                 # current setup phase
sudo systemctl start jetson-setup-portal         # run setup again now (drops Wi-Fi!)
python3 portal.py --dry-run --bind 127.0.0.1 --port 8765 \
    --state-dir /tmp/js --secrets-path /tmp/js/s.py   # test without touching Wi-Fi
```
