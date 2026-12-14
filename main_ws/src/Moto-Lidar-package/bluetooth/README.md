# RTK corrections from an Android phone over Bluetooth

```
NTRIP caster --internet--> Phone (Lefebure NTRIP Client)
                              |  Bluetooth Serial Port (SPP)
                              v
                       Jetson /dev/rfcomm0  (rtk-bt-spp.service)
                              |
              gps_publisher.py -> bt_rtcm_source.py thread
                              |  RTCM3 written to the F9P serial port
                              v
                           ZED-F9P   (GGA position goes back to the phone)
```

Target: Jetson Nano A02, Ubuntu 18.04 / ROS Melodic, USB Bluetooth
dongle (CSR8510 or similar), Android phone.

## 1. Check the dongle

```bash
lsusb                 # dongle should be listed
hciconfig -a          # should show hci0
sudo apt install bluez   # only if hciconfig / rfcomm / sdptool are missing
```

## 2. Install the system files (once)

Run from this `bluetooth/` folder on the Jetson:

```bash
sudo mkdir -p /etc/systemd/system/bluetooth.service.d
sudo cp rtk-compat.conf /etc/systemd/system/bluetooth.service.d/
sudo cp rtk-bt-spp.service /etc/systemd/system/
sudo cp 99-rfcomm-no-modemmanager.rules /etc/udev/rules.d/

sudo udevadm control --reload
sudo systemctl daemon-reload
sudo systemctl restart bluetooth
sudo systemctl enable --now rtk-bt-spp.service

systemctl status rtk-bt-spp.service     # should be "active (running)"
sdptool browse local | grep "Serial Port"
```

## 3. Pair the phone (once)

```bash
sudo bluetoothctl
  power on
  agent on
  default-agent
  pairable on
  discoverable on
```

On the phone: Settings > Bluetooth > pair new device > pick the Jetson.
Confirm the code on the phone and type `yes` in bluetoothctl. Then:

```
  devices                 # note the phone's MAC address
  trust XX:XX:XX:XX:XX:XX
  discoverable off
  quit
```

Pairing is stored permanently; the Jetson does not need to stay
discoverable.

## 4. Configure Lefebure NTRIP Client (phone)

- Receiver settings: connect to an external Bluetooth receiver and pick
  the Jetson.
- NTRIP settings: caster address, port, username, password and mountpoint
  of your account (e.g. `vrs-rtcm3`).
- Enable sending the receiver's GGA / NMEA position to the caster
  (needed by VRS mountpoints). The exact option name depends on the app
  version.
- Android: disable battery optimisation for the app so it keeps running
  in the background.
- Press **Connect**.

## 5. Jetson side config

In `config.py`:

```python
RTCM_SOURCE = "bluetooth"    # "ntrip" to go back to the Jetson's own client
```

The user that runs `main.py` / `gps_publisher.py` must be able to open
`/dev/rfcomm0` (root, or member of the `dialout` group).

## 6. Check it works

```bash
ls -l /dev/rfcomm0                       # exists only while phone is connected
watch -n1 cat /tmp/zed_f9p_status.json   # rtcm_state, rtcm_bytes rising,
                                         # rtcm_age_s small, fix_type -> RTK FLOAT / RTK FIXED
less ~/jetson_recorder/logs/latest/gps_*.log   # "BT-RTCM: ..." lines
```

## What starts at boot

| Part | At boot |
|---|---|
| bluetooth + rtk-bt-spp.service | yes (enabled above) |
| gps_publisher.py + Bluetooth thread | when `main.py` starts (it launches the GPS publisher) |
| Phone | open Lefebure and press Connect |

## Undo everything

```bash
sudo systemctl disable --now rtk-bt-spp.service
sudo rm /etc/systemd/system/rtk-bt-spp.service
sudo rm /etc/systemd/system/bluetooth.service.d/rtk-compat.conf
sudo rm /etc/udev/rules.d/99-rfcomm-no-modemmanager.rules
sudo udevadm control --reload
sudo systemctl daemon-reload && sudo systemctl restart bluetooth
```
and set `RTCM_SOURCE = "ntrip"` or `"off"` in `config.py`.
