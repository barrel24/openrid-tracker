# OpenRID Tracker — release candidate

Local passive Remote ID receiver and tracking dashboard. ESP32 Wi-Fi/BLE receiver sends JSON over USB to a Python/SQLite server. The browser uses local scripts. MQTT and external map tiles are optional. Home assistant incorporation is optional.  this has only been tested on the listed hardware. feel free to test yourself on your own hardware but i am not responsible for any issues. ALWAYS MAKE BACKUPS OF IMPORTANT DATA OR SYSTEMS FIRST.

See [step-by-step installation](docs/install.md) and [security and verification status](SECURITY-STATUS.md).

## Licence

OpenRID Tracker's original source is source-available under the [PolyForm Noncommercial License 1.0.0](LICENSE). Hobbyists can install it, modify it, and share non-commercial forks under the licence terms. Commercial use requires separate permission. Keep the [required notice](NOTICE) with redistributed copies. [Third-party notices](THIRD-PARTY.md) cover dependencies under their own terms.

## Quick start

1. Use a 4 MB ESP32-WROOM-32 development board with a USB data cable. Install Arduino IDE and Espressif ESP32 board package **3.0.7**. Open `firmware/openrid_receiver/openrid_receiver.ino`, select **ESP32 Dev Module**, **4 MB** flash and **No OTA (2MB APP/2MB SPIFFS)**, then select the USB port, verify, and upload. Serial Monitor at 115200 baud should show the ready message.
2. On the Linux test host, use `ls -l /dev/serial/by-id/ /dev/serial/by-path/` to identify the receiver. Run `sudo bash install.sh /dev/serial/by-id/DEVICE`, substituting the reported path. The installer requires internet access and a Debian-based system running systemd.
3. Open `http://127.0.0.1:8080` on the Linux host. From another machine with SSH access, run `ssh -N -L 8080:127.0.0.1:8080 user@receiver-host` and open the same URL on that machine. Retrieve the generated password with `sudo grep DRONE_ADMIN_PASSWORD /etc/openrid-tracker.env`.
4. Configure receiver coordinates and optional MQTT in Settings. To change the timezone, set `DRONE_TIMEZONE` to an IANA timezone in `/etc/openrid-tracker.env` and restart with `sudo systemctl restart openrid-tracker`.

## Firmware from the command line

Use Arduino CLI 1.6.0 with the pinned ESP32 profile. The first compile downloads the specified toolchain. Build and flash only a spare receiver while evaluating this candidate. Replace `PORT` with the board's actual serial port.

```sh
arduino-cli compile --clean --profile esp32-wroom --output-dir build/firmware firmware/openrid_receiver
arduino-cli board list
arduino-cli upload --profile esp32-wroom --port PORT --input-dir build/firmware firmware/openrid_receiver
arduino-cli monitor --port PORT --config baudrate=115200
```

After reset, look for a JSON message with `"type":"status"`. Close the monitor before running the service. A ready message confirms the serial connection. Real Wi-Fi and BLE reception require a separate radio test.

## Proxmox

Create a fresh Debian LXC (2 cores, 1 GiB RAM, 16 GiB storage suggested). Pass through the receiver's serial device using the Proxmox device passthrough configuration, granting the container's dialout group read/write access. Verify the path inside the container before installing. Never share one serial port between two readers.

## Home Assistant

Enable the MQTT integration and configure a local broker account. Enter the verified TLS endpoint and username in tracker settings, store the password in the service environment, and grant the account access to its displayed namespace plus its discovery topics. Set the full namespace in the example automation. Position sharing is opt-in.

1. Copy `home-assistant/openrid-map.js` to Home Assistant's `/config/www/openrid-map.js`. Add `/local/openrid-map.js` as a JavaScript module under dashboard resources.
2. Import `home-assistant/dashboard.yaml` and substitute the discovered entity IDs. The card reads the aircraft list from MQTT. Set `DRONE_MQTT_SHARE_POSITIONS=1` to show live positions. The example omits external OpenStreetMap tiles.
3. Set the recipient in `home-assistant/automation.yaml` to your own `notify` service. Import and enable the automation.

For removal, delete the dashboard card, its JavaScript resource and file, and the optional notification automation. The Home Assistant card in this candidate still requires verification in a clean Home Assistant instance.

## Operations

Check `sudo systemctl status openrid-tracker` and `sudo journalctl -u openrid-tracker -n 100`. If the receiver is offline, verify the cable, serial path and dialout permissions. If MQTT is offline, verify broker access and credentials. Use dashboard backup controls; protect backups and configuration because they contain private telemetry and credentials. Before upgrades, stop the service and back up `/var/lib/openrid-tracker` and `/etc/openrid-tracker.env`; review migrations before replacing code. To uninstall, disable and stop the service, remove its unit and application directory, and reload systemd. Preserve data and configuration unless intentionally deleting them.

## Limitations and privacy

Receiver coverage targets 2.4 GHz Wi-Fi Beacon Remote ID and legacy BLE service advertisements. Wi-Fi NAN, 5 GHz and 6 GHz Wi-Fi, and Bluetooth extended advertising and coded PHY are outside this build's target. Broadcast identity is unverified. Reported height may reference takeoff or terrain, and heading is broadcast direction of travel. Signal loss can split flight sessions. Simultaneous BLE and Wi-Fi reception is limited by the shared ESP32 radio. Restrict access to the local network. Operator identifiers and aircraft positions are sensitive. Operator location collection is excluded. Diagnostic logging is off by default.

## Release status

Source-first community beta candidate. See the [verification workflow](.github/workflows/verify.yml) for firmware compilation, software tests, dependency and secret checks, clean Ubuntu installation, MQTT TLS and Home Assistant discovery. Physical receiver and USB passthrough coverage depends on the installation. Firmware binaries are excluded.
