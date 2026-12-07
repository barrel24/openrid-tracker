# OpenRID Tracker installation guide

This guide covers the source candidate, a spare ESP32-WROOM-32 DevKit V1, a fresh Debian container on Proxmox, and Home Assistant. Extract `openrid-tracker-community.zip` before you begin. The candidate's complete installation has yet to be run on a fresh Proxmox and Home Assistant setup.

If you already have a working tracker, use a spare receiver and separate test container. For Home Assistant testing, use a separate test instance and broker. This candidate scopes MQTT by installation and leaves older discovery records alone. Use isolated testing until clean integration checks pass.

## 1. Flash the ESP32

1. Connect the spare ESP32 to your computer with a USB **data** cable. Open Arduino IDE and go to **File → Preferences**. Add the Espressif index below to **Additional Boards Manager URLs**.

   ```text
   https://espressif.github.io/arduino-esp32/package_esp32_index.json
   ```

2. In **Boards Manager**, find **esp32 by Espressif Systems** and install **3.0.7**. Select **Tools → Board → esp32 → ESP32 Dev Module** for a 4 MB ESP32-WROOM-32 DevKit V1. In **Tools**, set **Flash Size → 4MB** and **Partition Scheme → No OTA (2MB APP/2MB SPIFFS)**. Select the port that appears when you plug in the board. Changing the flash partition layout can affect existing data on the board, so use a spare receiver.
3. Open `firmware/openrid_receiver/openrid_receiver.ino` from the extracted archive. Click **Verify**, then **Upload**. If upload stalls on **Connecting**, close Serial Monitor and hold **BOOT** until the upload begins. Use the board's **EN/RESET** button after upload if the sketch does not start.
4. Open **Serial Monitor** at **115200 baud**, then reset the board. Look for a JSON line with `"type":"status"` and the receiver-ready message. Close Serial Monitor and unplug the board before moving it to Proxmox. The ready line verifies serial output. Wi-Fi and BLE reception require a separate radio test.

See [Espressif Arduino installation](https://docs.espressif.com/projects/arduino-esp32/en/latest/installing.html) and [upload troubleshooting](https://docs.espressif.com/projects/arduino-esp32/en/latest/troubleshooting.html).

### Arduino CLI alternative

Run from the extracted project root using Arduino CLI 1.6.0. Replace `PORT` with the actual board port, such as a Windows COM port. The profile selects the board and pins the ESP32 core.

```sh
arduino-cli board list
arduino-cli compile --clean --profile esp32-wroom --output-dir build/firmware firmware/openrid_receiver
arduino-cli upload --profile esp32-wroom --port PORT --input-dir build/firmware firmware/openrid_receiver
arduino-cli monitor --port PORT --config baudrate=115200
```

See [Arduino CLI build profiles](https://docs.arduino.cc/arduino-cli/sketch-project-file/).

## 2. Install on a fresh Proxmox LXC

### Create the container and attach the serial port

1. Download a Debian 12 or newer container template in Proxmox. Use **Create CT** to make a fresh, unprivileged container. Two cores, 1 GiB RAM and 16 GiB storage are reasonable starting values. Attach its network to your LAN bridge and configure DHCP or your usual static networking. Installation requires CPython 3.11–3.14 on 64-bit x86 or ARM Linux, systemd, DNS and outbound access to Debian package servers and [PyPI](https://pypi.org/). Start the container.
2. Plug the flashed ESP32 into the Proxmox host. In the **Proxmox host shell**, list serial devices. If several are present, compare the list before and after unplugging only the spare board. A `by-id` link identifies the adapter when available. A `by-path` link identifies the physical USB port.

   ```sh
   ls -l /dev/serial/by-id/ /dev/serial/by-path/
   ```

3. On the Proxmox host, substitute your new CT ID and the exact serial link you found. If no serial link exists, set `SERIAL_LINK` to the verified device path such as `/dev/ttyUSB0`. These commands assume `dev0` is unused in the new container. Confirm that with `pct config "$CTID"` before setting it.

   ```sh
   CTID=123
   SERIAL_LINK='/dev/serial/by-id/REPLACE_WITH_YOUR_RECEIVER'
   SERIAL=$(readlink -e "$SERIAL_LINK")
   DIALOUT_GID=$(pct exec "$CTID" -- getent group dialout | cut -d: -f3)
   printf 'Serial device: %s\nContainer dialout GID: %s\n' "$SERIAL" "$DIALOUT_GID"
   ```

   Continue only when the device resolves to a character device and the group ID is a number. Stop and start **only the new container** to apply passthrough. If Proxmox lacks `-dev0` support, use a version that supports LXC device passthrough.

   ```sh
   if test -c "$SERIAL" && [[ "$DIALOUT_GID" =~ ^[0-9]+$ ]]; then
       pct shutdown "$CTID" &&
       pct set "$CTID" -dev0 "path=$SERIAL,gid=$DIALOUT_GID,mode=0660" &&
       pct start "$CTID" &&
       pct exec "$CTID" -- ls -l "$SERIAL"
   else
       echo 'Check the ESP32 device path and the container dialout group.'
   fi
   ```

   This example passes through the resolved device path. After a USB reconnect or host reboot, check whether the link still resolves to that path. If the device number changes, update passthrough and `DRONE_SERIAL_DEVICE` in the container, then restart the new container. Keep one reader per serial port.

See [Proxmox container configuration](https://pve.proxmox.com/pve-docs/pct.conf.5.html).

### Install and open the dashboard

1. From the folder containing the ZIP on your computer, copy it to the Proxmox host using its existing SSH access. Replace `PVE_HOST` with your host name or address.

   ```sh
   scp openrid-tracker-community.zip root@PVE_HOST:/tmp/openrid-tracker-community.zip
   ```

2. In the **Proxmox host shell**, with `CTID` still set to the new container, transfer the archive and enter the container.

   ```sh
   pct push "$CTID" /tmp/openrid-tracker-community.zip /root/openrid-tracker-community.zip
   pct enter "$CTID"
   ```

3. Run the following **inside the new container**. Replace `/dev/ttyUSB0` with the exact device path shown by the earlier `pct exec` check.

   ```sh
   apt-get update && apt-get install -y unzip
   cd /root
   unzip openrid-tracker-community.zip
   cd openrid-tracker
   bash install.sh /dev/ttyUSB0
   systemctl is-active openrid-tracker
   curl -fsS http://127.0.0.1:8080/health
   grep '^DRONE_ADMIN_PASSWORD=' /etc/openrid-tracker.env
   ```

   The installer creates a dedicated service user, a private database directory and a random admin password. Expect `active` and a JSON response containing `"ok":true`. Keep the password private.

4. The web server listens on the container's loopback interface. With SSH enabled in the container and a working login, run this from your computer. Replace `YOUR_USER` and `CT_IP` with your container SSH login and address. Keep the terminal open and visit [the forwarded dashboard](http://127.0.0.1:8080/).

   ```sh
   ssh -N -L 127.0.0.1:8080:127.0.0.1:8080 YOUR_USER@CT_IP
   ```

   Sign in with the generated password. The optional browser charts and map require locally installed assets described in [security settings](../SECURITY-STATUS.md). Check that the serial receiver shows online. To use local-day counters, set `DRONE_TIMEZONE` to your IANA timezone in `/etc/openrid-tracker.env` and restart `openrid-tracker` inside the container. Set receiver coordinates in the dashboard if you want the map centred on the receiver.

## 3. Add Home Assistant

### Connect MQTT and verify discovery

OpenRID and Home Assistant connect to the **same MQTT broker**. The OpenRID web interface can stay on loopback because Home Assistant receives the data from the broker.

1. **Use an existing broker**, or on Home Assistant OS install and start the [official Mosquitto broker app](https://github.com/home-assistant/app-mosquitto). For a separate Linux broker see [Eclipse Mosquitto downloads](https://mosquitto.org/download/) and its [authentication and listener guide](https://mosquitto.org/man/mosquitto-conf-5.html). Open **Settings → Devices & services → MQTT** in Home Assistant and connect it to the broker, using the discovered integration where available. MQTT discovery should be enabled with the discovery prefix `homeassistant`.
2. **Create a dedicated OpenRID broker login.** In the Mosquitto app, open **Configuration** and add a dedicated login without replacing any existing entries. Choose a unique password and restart the test broker app after saving. Use a certificate-validating TLS listener on port `8883` if available. The broker hostname must match the certificate. For the Mosquitto app, the server files belong in Home Assistant's `ssl` directory as described in its [official configuration guide](https://github.com/home-assistant/addons/blob/master/mosquitto/DOCS.md). A stock app with no server certificate generally listens on `1883`. On a trusted local network you can explicitly use that option with the setting below. Keep MQTT off the public internet.

   ```yaml
   logins:
     - username: openrid
       password: "REPLACE_WITH_A_UNIQUE_PASSWORD"
   ```

3. **Link the tracker.** Inside the new Linux container, edit the existing root-only environment file with `sudoedit /etc/openrid-tracker.env` (or use a root editor from the Proxmox console). Add the broker password without replacing the dashboard admin credentials. Use a quoted systemd environment value if the password contains whitespace. For TLS with a private CA, place the CA's **public certificate** at a service-readable path and set `DRONE_MQTT_CA_FILE`. For a broker on trusted LAN port 1883 without TLS, explicitly set `DRONE_MQTT_ALLOW_PLAINTEXT=1`. Leave this option absent for TLS.

   ```ini
   DRONE_MQTT_PASSWORD="REPLACE_WITH_THE_BROKER_PASSWORD"
   # DRONE_MQTT_CA_FILE=/etc/ssl/certs/local-broker-ca.pem
   # DRONE_MQTT_ALLOW_PLAINTEXT=1
   ```

   Restart `openrid-tracker`. In its web dashboard, sign in and open **Settings & backups**. Enter the **broker address as reached from the tracker container** (for the Mosquitto app, usually the Home Assistant server's LAN address), the port, and username `openrid`. Use `8883` for the TLS listener or `1883` for the explicitly enabled LAN plaintext listener. Do not use `localhost` unless the broker runs in the same container. Leave the topic prefix at `drone-tracker` or set your own. Save and copy the full **MQTT namespace** shown in Settings.

4. **Verify broker delivery.** In Home Assistant, use the MQTT integration's **Listen to a topic** function. Listen to `YOUR_MQTT_NAMESPACE/status`; a retained JSON status should arrive after the tracker connects. Then locate the discovered **Drone Tracker** device and **Live aircraft** entity. Also listen to `YOUR_MQTT_NAMESPACE/map/live` to check the aircraft count. If you maintain broker ACLs, grant the tracker write access to its namespace and to `homeassistant/sensor/INSTALLATION/#`, where `INSTALLATION` is the final part of its namespace. Keep Home Assistant's own MQTT read permissions intact. Check actual entity IDs before applying the dashboard YAML.

See [Home Assistant MQTT setup and discovery](https://www.home-assistant.io/integrations/mqtt/).

### Install the dashboard and dynamic card

1. Copy only `home-assistant/openrid-map.js` to `www/openrid-map.js` under the Home Assistant configuration directory, typically `/config/www/openrid-map.js`. Use your normal Home Assistant file access. If you just created the `www` directory, restart the **test** Home Assistant instance once so it is served.
2. Open **Settings → Dashboards → ⋮ → Resources**. Add `/local/openrid-map.js` as a **JavaScript module**. If **Resources** is hidden, enable **Advanced Mode** in your Home Assistant user profile. Refresh the browser after registering the resource.
3. For a dedicated dashboard, create a new dashboard, open **Edit dashboard → ⋮ → Raw configuration editor** and paste the entire `home-assistant/dashboard.yaml`. For an existing dashboard, add the supplied view as another item under its existing `views:` key. If you are editing one view's YAML directly, start with `title: Drone tracker` and `cards:` at the top level.
4. The map uses a single MQTT sensor and fills in markers as aircraft with valid positions appear. **No aircraft with a reported position** is normal when the list is empty. Enable live position sharing with `DRONE_MQTT_SHARE_POSITIONS=1` in the service environment and restart it. The supplied dashboard keeps OpenStreetMap tiles disabled.

See [Home Assistant dashboard resources](https://contributors.home-assistant.io/frontend/custom-ui/resources/) and [multiple dashboards](https://www.home-assistant.io/dashboards/dashboards/).

### Optional phone notifications

Create a new automation in **Settings → Automations & scenes**, choose **Edit in YAML**, and paste `home-assistant/automation.yaml`. Replace `notify.mobile_app_REPLACE_ME` with the phone notification action listed in **Developer tools → Actions**. Replace `REPLACE_WITH_MQTT_NAMESPACE` with the full namespace shown in Settings. Save and enable the automation. Test the phone action directly first, then check for distinct detection and airborne events during a real observation.

### Quick troubleshooting

| Symptom | Check |
| --- | --- |
| Arduino shows no serial port | Use a USB data cable, try another port and check the board's USB-to-serial driver. |
| Dashboard works but receiver is offline | In the container, run `id openrid`, check the serial device path and group, and review `journalctl -u openrid-tracker -n 50 --no-pager`. |
| MQTT entities missing | Verify the broker address is reachable from the container, credentials and discovery permissions are correct, and the Home Assistant discovery prefix is `homeassistant`. |
| Home Assistant says the custom element does not exist | Open `/local/openrid-map.js` on the Home Assistant URL to confirm it loads, check the module registration and refresh the browser. |
| Aircraft count changes but no marker appears | Compare the MQTT payload with the live map state. A detection can exist before valid aircraft GPS is available. |
