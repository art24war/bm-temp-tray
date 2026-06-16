# BM Temperature Tray

Small Ubuntu tray monitor for BM1707 temperature sensors.

The app talks to the BM1707 USB device directly through system `libusb-1.0`;
the external `bmcontrol` binary is not required.

## Run

```bash
python3 bm_temp_tray.py
```

The app stores settings in `~/.config/bm-temp-tray/config.json`.

Initial sensors:

- `c000002a8c5d428`
- `65000004b5f60a28`

These IDs are only a first-run seed. Use `Scan` in the settings window or
`Обновить список датчиков` in the tray menu to replace the list with sensors
currently found on the 1-Wire bus.

## Install For Current User

```bash
mkdir -p ~/.local/bin ~/.local/share/applications
install -m 0755 bm_temp_tray.py ~/.local/bin/bm-temp-tray
install -m 0644 bm-temp-tray.desktop ~/.local/share/applications/bm-temp-tray.desktop
```

Then run `bm-temp-tray` or start it from the application menu.

## AppIndicator

If the tray icon is not visible in Ubuntu GNOME, install AppIndicator support:

```bash
sudo apt install gir1.2-ayatanaappindicator3-0.1 gnome-shell-extension-appindicator
```

Without AppIndicator the app falls back to `Gtk.StatusIcon` and draws the temperature into the tray icon.

## Device Permissions

The current user must be allowed to access USB device `16c0:05df`.

```bash
sudo tee /etc/udev/rules.d/99-bmcontrol.rules >/dev/null <<'EOF'
SUBSYSTEM=="usb", ATTR{idVendor}=="16c0", ATTR{idProduct}=="05df", MODE="0660", GROUP="plugdev", TAG+="uaccess"
EOF

sudo udevadm control --reload-rules
sudo udevadm trigger --attr-match=idVendor=16c0 --attr-match=idProduct=05df
```

Then unplug and plug the device again.
