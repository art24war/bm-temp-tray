#!/usr/bin/env python3
"""Ubuntu tray monitor for BM1707 temperature sensors via direct USB access."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from ctypes import CDLL, POINTER, byref, c_int, c_ubyte, c_uint16, c_void_p
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import cairo
import gi

gi.require_version("GLib", "2.0")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "3.0")

from gi.repository import Gio, GLib, Gtk  # noqa: E402

PREFERRED_INDICATOR_API = os.environ.get("BM_TEMP_TRAY_INDICATOR", "gtk3").lower()
AppIndicator = None
APPINDICATOR_API = "none"

if PREFERRED_INDICATOR_API == "glib":
    try:
        gi.require_version("AyatanaAppIndicatorGlib", "2.0")
        from gi.repository import AyatanaAppIndicatorGlib as AppIndicator  # type: ignore  # noqa: E402

        APPINDICATOR_API = "glib"
    except (ImportError, ValueError):
        AppIndicator = None

if AppIndicator is None:
    try:
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as AppIndicator  # type: ignore  # noqa: E402

        APPINDICATOR_API = "gtk3"
    except (ImportError, ValueError):
        try:
            gi.require_version("AppIndicator3", "0.1")
            from gi.repository import AppIndicator3 as AppIndicator  # type: ignore  # noqa: E402

            APPINDICATOR_API = "gtk3"
        except (ImportError, ValueError):
            AppIndicator = None
            APPINDICATOR_API = "none"


APP_ID = "bm-temp-tray"
DEFAULT_INTERVAL_SECONDS = 10
INITIAL_SENSOR_IDS = ["c000002a8c5d428", "65000004b5f60a28"]
VENDOR_ID = 0x16C0
PRODUCT_ID = 0x05DF
USB_TIMEOUT_MS = 5000
USB_REPEAT = 5
ONEWIRE_REPEAT = 5


def config_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP_ID / "config.json"


def runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base:
        path = Path(base) / APP_ID
    else:
        path = Path(tempfile.gettempdir()) / f"{APP_ID}-{os.getuid()}"
    path.mkdir(parents=True, exist_ok=True)
    return path


class BmDeviceError(RuntimeError):
    pass


class BmDevice:
    def __init__(self) -> None:
        try:
            self.usb = CDLL("libusb-1.0.so.0")
        except OSError as exc:
            raise BmDeviceError(f"libusb-1.0 not found: {exc}") from exc

        self.context = c_void_p()
        self.handle = c_void_p()
        self.opened = False
        self.roms: list[int] = []
        self._configure_libusb()

    def _configure_libusb(self) -> None:
        self.usb.libusb_init.argtypes = [POINTER(c_void_p)]
        self.usb.libusb_init.restype = c_int
        self.usb.libusb_exit.argtypes = [c_void_p]
        self.usb.libusb_open_device_with_vid_pid.argtypes = [c_void_p, c_uint16, c_uint16]
        self.usb.libusb_open_device_with_vid_pid.restype = c_void_p
        self.usb.libusb_detach_kernel_driver.argtypes = [c_void_p, c_int]
        self.usb.libusb_detach_kernel_driver.restype = c_int
        self.usb.libusb_set_configuration.argtypes = [c_void_p, c_int]
        self.usb.libusb_set_configuration.restype = c_int
        self.usb.libusb_claim_interface.argtypes = [c_void_p, c_int]
        self.usb.libusb_claim_interface.restype = c_int
        self.usb.libusb_release_interface.argtypes = [c_void_p, c_int]
        self.usb.libusb_release_interface.restype = c_int
        self.usb.libusb_close.argtypes = [c_void_p]
        self.usb.libusb_control_transfer.argtypes = [
            c_void_p,
            c_ubyte,
            c_ubyte,
            c_uint16,
            c_uint16,
            POINTER(c_ubyte),
            c_uint16,
            c_int,
        ]
        self.usb.libusb_control_transfer.restype = c_int

    def __enter__(self) -> "BmDevice":
        if self.usb.libusb_init(byref(self.context)) < 0:
            raise BmDeviceError("Could not initialize libusb")

        self.handle = c_void_p(self.usb.libusb_open_device_with_vid_pid(self.context, VENDOR_ID, PRODUCT_ID))
        if not self.handle:
            self.close()
            raise BmDeviceError("Device not plugged")

        self.usb.libusb_detach_kernel_driver(self.handle, 0)
        self.usb.libusb_set_configuration(self.handle, 1)
        claim_result = self.usb.libusb_claim_interface(self.handle, 0)
        if claim_result < 0:
            self.close()
            raise BmDeviceError(f"Could not claim USB interface: {claim_result}")

        self.opened = True
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def close(self) -> None:
        if self.handle:
            if self.opened:
                self.usb.libusb_release_interface(self.handle, 0)
            self.usb.libusb_close(self.handle)
            self.handle = c_void_p()
        if self.context:
            self.usb.libusb_exit(self.context)
            self.context = c_void_p()
        self.opened = False

    def set_feature(self, output: list[int]) -> bool:
        data = (c_ubyte * 8)(*output[:8])
        return self.usb.libusb_control_transfer(
            self.handle,
            0x21,
            0x09,
            0x300,
            0,
            data,
            8,
            USB_TIMEOUT_MS,
        ) == 8

    def get_feature(self) -> list[int] | None:
        data = (c_ubyte * 8)()
        result = self.usb.libusb_control_transfer(
            self.handle,
            0xA1,
            0x01,
            0x300,
            0,
            data,
            8,
            USB_TIMEOUT_MS,
        )
        if result != 8:
            return None
        return list(data)

    def exchange(self, output: list[int], delay_ms: int = 1) -> list[int] | None:
        padded = (output + [0] * 8)[:8]
        if not self.set_feature(padded):
            return None
        time.sleep(delay_ms / 1000)
        return self.get_feature()

    def ow_reset(self) -> bool:
        for _ in range(ONEWIRE_REPEAT):
            response = self.exchange([0x18, 0x48], 1)
            if response and response[0] == 0x18 and response[1] == 0x48 and response[2] == 0:
                return True
        return False

    def ow_read_2bit(self) -> int:
        response = self.exchange([0x18, 0x82, 0x01, 0x01], 1)
        if not response or response[0] != 0x18 or response[1] != 0x82:
            raise BmDeviceError("Error OW_READ_2BIT")
        return (response[2] & 1) + ((response[3] << 1) & 2)

    def ow_read_byte(self) -> int:
        response = self.exchange([0x18, 0x88, 0xFF], 1)
        if not response or response[0] != 0x18 or response[1] != 0x88:
            raise BmDeviceError("Error OW_READ_BYTE")
        return response[2]

    def ow_read_4byte(self) -> int:
        response = self.exchange([0x18, 0x84, 0xFF, 0xFF, 0xFF, 0xFF], 2)
        if not response or response[0] != 0x18 or response[1] != 0x84:
            raise BmDeviceError("Error OW_READ_4BYTE")
        return response[2] + (response[3] << 8) + (response[4] << 16) + (response[5] << 24)

    def ow_write_bit(self, bit: int) -> bool:
        response = self.exchange([0x18, 0x81, bit & 1], 1)
        return bool(response and response[0] == 0x18 and response[1] == 0x81 and (response[2] & 1) == (bit & 1))

    def ow_write_byte(self, value: int) -> bool:
        response = self.exchange([0x18, 0x88, value & 0xFF], 1)
        return bool(response and response[0] == 0x18 and response[1] == 0x88 and response[2] == (value & 0xFF))

    def ow_write_4byte(self, value: int) -> bool:
        output = [0x18, 0x84, value & 0xFF, (value >> 8) & 0xFF, (value >> 16) & 0xFF, (value >> 24) & 0xFF]
        response = self.exchange(output, 2)
        return bool(response and response[:6] == output[:6])

    def skip_rom_convert(self) -> None:
        for _ in range(ONEWIRE_REPEAT):
            if self.ow_reset() and self.ow_write_byte(0xCC) and self.ow_write_byte(0x44):
                return
        raise BmDeviceError("Error SKIP_ROM_CONVERT")

    def match_rom(self, rom: int) -> None:
        for _ in range(ONEWIRE_REPEAT):
            if self.ow_reset() and self.ow_write_byte(0x55):
                low = rom & 0xFFFFFFFF
                high = (rom >> 32) & 0xFFFFFFFF
                if self.ow_write_4byte(low) and self.ow_write_4byte(high):
                    return
        raise BmDeviceError("Error MATCH_ROM")

    def read_temperature(self, rom: int) -> float:
        self.skip_rom_convert()
        for _ in range(ONEWIRE_REPEAT):
            self.match_rom(rom)
            if not self.ow_write_byte(0xBE):
                continue
            l1 = self.ow_read_4byte()
            l2 = self.ow_read_4byte()
            l3 = self.ow_read_byte()
            crc = 0
            for i in range(4):
                crc = crc8(crc, (l1 >> (i * 8)) & 0xFF)
            for i in range(4):
                crc = crc8(crc, (l2 >> (i * 8)) & 0xFF)
            crc = crc8(crc, l3)
            if crc != 0:
                continue

            raw = l1 & 0xFFFF
            if raw & 0x8000:
                raw -= 0x10000
            family = rom & 0xFF
            if family in (0x28, 0x22):
                return raw * 0.0625
            if family == 0x10:
                return raw * 0.5
            raise BmDeviceError(f"Unsupported sensor family: 0x{family:02x}")
        raise BmDeviceError("Error GET_TEMPERATURE")

    def scan(self) -> list[int]:
        self.roms = []
        self._search_rom(0, 0)
        return self.roms

    def _search_rom(self, rom_next: int, previous_level: int) -> bool:
        collisions: list[tuple[int, int]] = []
        for _ in range(ONEWIRE_REPEAT):
            result = True
            rom = 0
            if not (self.ow_reset() and self.ow_write_byte(0xF0)):
                continue

            for bit_index in range(64):
                bit_pair = self.ow_read_2bit()
                if bit_pair == 0:
                    if previous_level < bit_index:
                        collisions.append((bit_index, rom))
                    bit = (rom_next >> bit_index) & 1 if previous_level >= bit_index else 0
                elif bit_pair == 1:
                    bit = 1
                elif bit_pair == 2:
                    bit = 0
                else:
                    result = False
                    break

                if not self.ow_write_bit(bit):
                    result = False
                    break
                if bit:
                    rom |= 1 << bit_index

            if result and rom and check_rom_crc(rom):
                self.roms.append(rom)
                for level, collision_rom in collisions:
                    self._search_rom(collision_rom | (1 << level), level)
                return True
        return False


def crc8(crc: int, data: int) -> int:
    result = crc
    for bit_index in range(8):
        if (result ^ (data >> bit_index)) & 1:
            result = ((result ^ 0x18) >> 1) | 0x80
        else:
            result = (result >> 1) & 0x7F
    return result & 0xFF


def check_rom_crc(rom: int) -> bool:
    crc = 0
    for i in range(8):
        crc = crc8(crc, (rom >> (i * 8)) & 0xFF)
    return crc == 0


def parse_rom(sensor_id: str) -> int:
    try:
        return int(sensor_id, 16)
    except ValueError as exc:
        raise BmDeviceError(f"Invalid sensor id: {sensor_id}") from exc


def format_rom(rom: int) -> str:
    return f"{rom:x}"


def read_temperature(sensor_id: str) -> float:
    with BmDevice() as device:
        return device.read_temperature(parse_rom(sensor_id))


def scan_sensor_ids() -> list[str]:
    with BmDevice() as device:
        return sorted(format_rom(rom) for rom in device.scan())


@dataclass
class AppConfig:
    poll_interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    sensors: list[str] = field(default_factory=lambda: INITIAL_SENSOR_IDS.copy())
    active_sensor: str = INITIAL_SENSOR_IDS[0]

    @classmethod
    def load(cls) -> "AppConfig":
        path = config_path()
        if not path.exists():
            config = cls()
            config.save()
            return config

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()

        sensors = sorted(set(data.get("sensors") or INITIAL_SENSOR_IDS))
        active = data.get("active_sensor") or (sensors[0] if sensors else "")
        if active and active not in sensors:
            sensors.insert(0, active)

        return cls(
            poll_interval_seconds=max(2, int(data.get("poll_interval_seconds") or DEFAULT_INTERVAL_SECONDS)),
            sensors=sensors,
            active_sensor=active,
        )

    def save(self) -> None:
        path = config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "poll_interval_seconds": self.poll_interval_seconds,
            "sensors": self.sensors,
            "active_sensor": self.active_sensor,
        }
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


class TrayBackend:
    def set_menu(self, menu: Gtk.Menu) -> None:
        raise NotImplementedError

    def set_state(self, text: str, tooltip: str, icon_path: Path) -> None:
        raise NotImplementedError


class IndicatorBackend(TrayBackend):
    def __init__(self) -> None:
        self.indicator = AppIndicator.Indicator.new(
            APP_ID,
            "temperature-symbolic",
            AppIndicator.IndicatorCategory.HARDWARE,
        )
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.actions: Gio.SimpleActionGroup | None = None

    def set_menu(self, menu: Gtk.Menu) -> None:
        if APPINDICATOR_API != "glib":
            self.indicator.set_menu(menu)

    def set_gio_menu(self, menu: Gio.Menu, actions: Gio.SimpleActionGroup) -> None:
        self.actions = actions
        self.indicator.set_menu(menu)
        self.indicator.set_actions(actions)

    def set_state(self, text: str, tooltip: str, icon_path: Path) -> None:
        if APPINDICATOR_API == "glib":
            self.indicator.set_icon("temperature-symbolic", tooltip)
        else:
            self.indicator.set_icon_full("temperature-symbolic", tooltip)
        self.indicator.set_label(text, text)


class StatusIconBackend(TrayBackend):
    def __init__(self, on_popup: Callable[[Gtk.StatusIcon, int, int], None]) -> None:
        self.status_icon = Gtk.StatusIcon()
        self.status_icon.set_visible(True)
        self.status_icon.connect("popup-menu", on_popup)
        self.status_icon.connect("activate", lambda *_: on_popup(self.status_icon, 0, Gtk.get_current_event_time()))

    def set_menu(self, menu: Gtk.Menu) -> None:
        self.menu = menu

    def set_state(self, text: str, tooltip: str, icon_path: Path) -> None:
        self.status_icon.set_from_file(str(icon_path))
        self.status_icon.set_tooltip_text(tooltip)


class SettingsWindow(Gtk.Window):
    def __init__(self, app: "BmTempTrayApp") -> None:
        super().__init__(title="Настройки BM Temperature Tray")
        self.app = app
        self.selected_sensor = self.app.config.active_sensor
        self.set_default_size(520, 320)
        self.set_border_width(12)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add(outer)

        interval_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outer.pack_start(interval_box, False, False, 0)
        interval_box.pack_start(Gtk.Label(label="Интервал опроса, сек:", xalign=0), False, False, 0)
        self.interval_spin = Gtk.SpinButton.new_with_range(2, 3600, 1)
        self.interval_spin.set_value(self.app.config.poll_interval_seconds)
        interval_box.pack_start(self.interval_spin, False, False, 0)

        self.list_box = Gtk.ListBox()
        self.list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scrolled.add(self.list_box)
        outer.pack_start(scrolled, True, True, 0)

        button_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outer.pack_start(button_box, False, False, 0)
        scan_button = Gtk.Button(label="Сканировать")
        scan_button.connect("clicked", self.on_scan)
        save_button = Gtk.Button(label="Сохранить")
        save_button.connect("clicked", self.on_save)
        close_button = Gtk.Button(label="Закрыть")
        close_button.connect("clicked", lambda *_: self.hide())
        button_box.pack_start(scan_button, False, False, 0)
        button_box.pack_end(close_button, False, False, 0)
        button_box.pack_end(save_button, False, False, 0)

        self.refresh_sensor_rows()

    def refresh_from_config(self) -> None:
        self.selected_sensor = self.app.config.active_sensor
        self.interval_spin.set_value(self.app.config.poll_interval_seconds)
        self.refresh_sensor_rows()

    def refresh_sensor_rows(self) -> None:
        for child in self.list_box.get_children():
            self.list_box.remove(child)

        group = None
        for sensor_id in self.app.config.sensors:
            row = Gtk.ListBoxRow()
            button = Gtk.RadioButton.new_with_label_from_widget(group, sensor_id)
            if group is None:
                group = button
            button.set_active(sensor_id == self.selected_sensor)
            button.connect("toggled", self.on_sensor_toggled, sensor_id)
            row.add(button)
            self.list_box.add(row)

        if not self.app.config.sensors:
            row = Gtk.ListBoxRow()
            row.add(Gtk.Label(label="Датчики не найдены. Нажмите Сканировать.", xalign=0))
            self.list_box.add(row)

        self.show_all()

    def on_sensor_toggled(self, button: Gtk.RadioButton, sensor_id: str) -> None:
        if button.get_active():
            self.selected_sensor = sensor_id

    def on_scan(self, _button: Gtk.Button) -> None:
        self.app.scan_sensors(self.refresh_sensor_rows)

    def on_save(self, _button: Gtk.Button) -> None:
        self.app.config.poll_interval_seconds = int(self.interval_spin.get_value())
        if self.selected_sensor:
            self.app.config.active_sensor = self.selected_sensor
            if self.selected_sensor not in self.app.config.sensors:
                self.app.config.sensors.append(self.selected_sensor)
        self.app.config.save()
        self.app.reset_timer()
        self.app.rebuild_menu()
        self.app.poll_now()
        self.hide()

    def delete_event(self, *_args) -> bool:
        self.hide()
        return True


class BmTempTrayApp:
    def __init__(self) -> None:
        self.config = AppConfig.load()
        self.temperature = "--°C"
        self.status_message = "Waiting for first poll"
        self.icon_path = runtime_dir() / "temperature.png"
        self.menu = Gtk.Menu()
        self.settings_window: SettingsWindow | None = None
        self.timer_id: int | None = None
        self.device_lock = threading.Lock()

        if AppIndicator is not None:
            self.backend: TrayBackend = IndicatorBackend()
        else:
            self.backend = StatusIconBackend(self.popup_status_icon_menu)

        self.rebuild_menu()
        self.update_tray()

    def popup_status_icon_menu(self, icon: Gtk.StatusIcon, button: int, activate_time: int) -> None:
        self.menu.popup(None, None, Gtk.StatusIcon.position_menu, icon, button, activate_time)

    def start(self) -> None:
        self.poll_now()
        self.reset_timer()
        Gtk.main()

    def on_timer(self) -> bool:
        self.poll_now()
        return True

    def reset_timer(self) -> None:
        if self.timer_id is not None:
            GLib.source_remove(self.timer_id)
        self.timer_id = GLib.timeout_add_seconds(self.config.poll_interval_seconds, self.on_timer)

    def poll_now(self) -> None:
        threading.Thread(target=self._poll_worker, daemon=True).start()

    def _poll_worker(self) -> None:
        sensor_id = self.config.active_sensor
        if not sensor_id:
            GLib.idle_add(self.set_status, "--°C", "Основной датчик не выбран")
            return

        try:
            with self.device_lock:
                value = read_temperature(sensor_id)
            temperature = f"{value:.1f}°C"
            message = f"{sensor_id}: {temperature}"
            GLib.idle_add(self.set_status, temperature, message)
        except BmDeviceError as exc:
            GLib.idle_add(self.set_status, "ERR", str(exc))

    def scan_sensors(self, after: Callable[[], None] | None = None) -> None:
        def worker() -> None:
            try:
                with self.device_lock:
                    sensors = scan_sensor_ids()
            except BmDeviceError as exc:
                GLib.idle_add(self.set_status, "ERR", str(exc))
            else:
                self.config.sensors = sensors
                if sensors and self.config.active_sensor not in sensors:
                    self.config.active_sensor = sensors[0]
                self.config.save()
                GLib.idle_add(self.rebuild_menu)
                GLib.idle_add(self.poll_now)
                if not sensors:
                    GLib.idle_add(self.set_status, "ERR", "Датчики не найдены")
            if after:
                GLib.idle_add(after)

        threading.Thread(target=worker, daemon=True).start()

    def set_active_sensor(self, sensor_id: str) -> None:
        self.config.active_sensor = sensor_id
        if sensor_id not in self.config.sensors:
            self.config.sensors.append(sensor_id)
        self.config.save()
        self.rebuild_menu()
        self.poll_now()

    def set_status(self, temperature: str, message: str) -> bool:
        self.temperature = temperature
        self.status_message = message
        self.update_tray()
        return False

    def update_tray(self) -> None:
        label = self.temperature
        tooltip = f"Температура BM: {self.status_message}"
        self.draw_icon(label)
        self.backend.set_state(label, tooltip, self.icon_path)

    def draw_icon(self, text: str) -> None:
        width, height = 96, 32
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        ctx = cairo.Context(surface)
        ctx.set_source_rgba(0.08, 0.10, 0.12, 0.95)
        rounded_rectangle(ctx, 0, 0, width, height, 7)
        ctx.fill()

        ctx.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        font_size = 14
        ctx.set_font_size(font_size)
        extents = ctx.text_extents(text)
        while extents.width > width - 8 and font_size > 8:
            font_size -= 1
            ctx.set_font_size(font_size)
            extents = ctx.text_extents(text)

        ctx.set_source_rgb(0.95, 0.98, 1.0)
        ctx.move_to(
            max(0, (width - extents.width) / 2 - extents.x_bearing),
            max(0, (height - extents.height) / 2 - extents.y_bearing),
        )
        ctx.show_text(text)
        surface.write_to_png(str(self.icon_path))

    def rebuild_menu(self) -> bool:
        if APPINDICATOR_API == "glib" and isinstance(self.backend, IndicatorBackend):
            self.rebuild_gio_menu()
            return False

        for child in self.menu.get_children():
            self.menu.remove(child)

        header = Gtk.MenuItem(label=f"Основной: {self.config.active_sensor or 'не выбран'}")
        header.set_sensitive(False)
        self.menu.append(header)

        for sensor_id in self.config.sensors:
            item = Gtk.RadioMenuItem.new_with_label([], sensor_id)
            if self.config.active_sensor:
                for existing in self.menu.get_children():
                    if isinstance(existing, Gtk.RadioMenuItem):
                        item.join_group(existing)
                        break
            item.set_active(sensor_id == self.config.active_sensor)
            item.connect("activate", self.on_sensor_menu_activate, sensor_id)
            self.menu.append(item)

        self.menu.append(Gtk.SeparatorMenuItem())
        settings = Gtk.MenuItem(label="Настройки")
        settings.connect("activate", self.show_settings)
        self.menu.append(settings)

        refresh = Gtk.MenuItem(label="Обновить сейчас")
        refresh.connect("activate", lambda *_: self.poll_now())
        self.menu.append(refresh)

        scan = Gtk.MenuItem(label="Обновить список датчиков")
        scan.connect("activate", lambda *_: self.scan_sensors())
        self.menu.append(scan)

        self.menu.append(Gtk.SeparatorMenuItem())
        quit_item = Gtk.MenuItem(label="Выход")
        quit_item.connect("activate", lambda *_: Gtk.main_quit())
        self.menu.append(quit_item)

        self.menu.show_all()
        self.backend.set_menu(self.menu)
        return False

    def rebuild_gio_menu(self) -> None:
        actions = Gio.SimpleActionGroup()
        menu = Gio.Menu()

        sensors_menu = Gio.Menu()

        for index, sensor_id in enumerate(self.config.sensors):
            action_name = f"sensor{index}"
            action = Gio.SimpleAction.new(action_name, None)
            action.connect("activate", self.on_gio_sensor_activate, sensor_id)
            actions.add_action(action)
            marker = "[x]" if sensor_id == self.config.active_sensor else "[ ]"
            sensors_menu.append(f"{marker} {sensor_id}", f"indicator.{action_name}")

        if self.config.sensors:
            menu.append_section("Основной датчик", sensors_menu)

        commands_menu = Gio.Menu()
        settings = Gio.SimpleAction.new("settings", None)
        settings.connect("activate", self.show_settings)
        actions.add_action(settings)
        commands_menu.append("Настройки", "indicator.settings")

        refresh = Gio.SimpleAction.new("refresh", None)
        refresh.connect("activate", lambda *_: self.poll_now())
        actions.add_action(refresh)
        commands_menu.append("Обновить сейчас", "indicator.refresh")

        scan = Gio.SimpleAction.new("scan", None)
        scan.connect("activate", lambda *_: self.scan_sensors())
        actions.add_action(scan)
        commands_menu.append("Обновить список датчиков", "indicator.scan")
        menu.append_section(None, commands_menu)

        exit_menu = Gio.Menu()
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: Gtk.main_quit())
        actions.add_action(quit_action)
        exit_menu.append("Выход", "indicator.quit")
        menu.append_section(None, exit_menu)

        self.backend.set_gio_menu(menu, actions)

    def on_sensor_menu_activate(self, item: Gtk.RadioMenuItem, sensor_id: str) -> None:
        if item.get_active() and self.config.active_sensor != sensor_id:
            self.set_active_sensor(sensor_id)

    def on_gio_sensor_activate(self, _action: Gio.SimpleAction, _parameter, sensor_id: str) -> None:
        if self.config.active_sensor != sensor_id:
            self.set_active_sensor(sensor_id)

    def show_settings(self, *_args) -> None:
        if self.settings_window is None:
            self.settings_window = SettingsWindow(self)
            self.settings_window.connect("delete-event", self.settings_window.delete_event)
        self.settings_window.refresh_from_config()
        self.settings_window.present()


def rounded_rectangle(ctx: cairo.Context, x: float, y: float, width: float, height: float, radius: float) -> None:
    degrees = 3.141592653589793 / 180.0
    ctx.new_sub_path()
    ctx.arc(x + width - radius, y + radius, radius, -90 * degrees, 0 * degrees)
    ctx.arc(x + width - radius, y + height - radius, radius, 0 * degrees, 90 * degrees)
    ctx.arc(x + radius, y + height - radius, radius, 90 * degrees, 180 * degrees)
    ctx.arc(x + radius, y + radius, radius, 180 * degrees, 270 * degrees)
    ctx.close_path()


def main() -> None:
    app = BmTempTrayApp()
    app.start()


if __name__ == "__main__":
    main()
