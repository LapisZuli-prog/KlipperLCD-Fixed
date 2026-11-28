# KlipperLCD (for Elegoo Neptune 3 Pro LCD screen)

Want to run Klipper on your Neptune 3 Pro? And still want to be able to use your Neptune 3 Pro LCD touch screen?

Take a look at this Python service for the Elegoo Neptune 3 Pro LCD! Running together with Klipper3d and Moonraker!

This is a fork of the great [KlipperLCD](https://github.com/joakimtoe/KlipperLCD) project by [joakimtoe](https://github.com/joakimtoe), extended with:

* an **automated installer** (`install.py`) that checks the environment, installs dependencies, patches the serial port and IP addresses, creates the systemd service and guarantees the first start;
* **automatic replacement of LAN IP addresses** in the project files with your own address (no manual editing of `printer.py` anymore);
* **fixed thumbnail behavior** when starting prints from the web interface (Mainsail/Fluidd): the preview on the screen now matches the file actually being printed;
* more robust serial/UART handling (retry, resend, watchdog).

The hardware part of this guide is based on the excellent Printables guide
**[Elegoo Neptune 3 Pro Klipper Upgrade with BTT Pi](https://www.printables.com/model/841472-elegoo-neptune-3-pro-klipper-upgrade-with-btt-pi-v)** — check it out for pictures and details.

## Look and feel
<p float="left">
    <img src="img/boot_screen.PNG" height="400">
    <img src="img/main_screen.PNG" height="400">
    <img src="img/about_screen.PNG" height="400">
</p>

## What's needed?
* An Elegoo Neptune 3 Pro with LCD screen.
* A Raspberry Pi or similar SBC to run Klipper. On the Neptune 3 Pro the usual choice is the **BigTreeTech CB1** (on a BTT Pi or CB1 adapter board) running Armbian/Debian. Use the [Klipper Installation And Update Helper (KIAUH)](https://github.com/dw-0/kiauh) to install Klipper, Moonraker and the web UI of choice ([Fluidd](https://docs.fluidd.xyz/)/[Mainsail](https://docs.mainsail.xyz/)).
* A **USB-to-UART converter** (CH340/CP210x) — strongly recommended, see below.
* Some re-wiring of the LCD screen.
* A soldering iron — you will have to remove two resistors on the printer's MCU board (see below).

## Hardware notes for the BTT CB1 (v1.2) — read this first!

### Use a USB-to-UART converter, not the on-board UART
The most common board for this upgrade is the **BigTreeTech CB1 v1.2**, which has only **a single UART**, and that UART is already used by the Linux console. Wiring the screen directly to the CB1 UART is **unreliable** — expect garbage bytes, hangs and random errors.

**Recommendation: do not use the serial (direct UART) connection method. Use a cheap USB-to-UART converter plugged into one of the CB1 USB ports instead.** In Linux it shows up as `/dev/ttyUSB0` (usually CH340/CP210x). The legacy direct-UART section is kept at the bottom of this README for other boards, but it is **not recommended** for the CB1 v1.2.

### Desolder the two resistors near the stock screen connector
**You must desolder the two small SMD resistors right next to the stock screen connector on the printer's MCU board.** The stock MCU keeps talking on that line and generates **UART noise** that corrupts the communication with your Klipper host.

Where they are (blue circle):

<p float="left">
    <img src="img/UART_resistors.jpg" height="400">
</p>

### Wiring: 3 required wires (TX, RX, GND), +5V optional
Only **three wires are required: TX, RX and GND**. The +5V line is **optional** — the screen can also be powered from its original connector/psu. Remember to **cross TX and RX** between the converter and the screen.

USB-to-UART converter plugged into the CB1:

<p float="left">
    <img src="img/USB-to-UART_connection_view.jpg" height="400">
</p>

Screen-side solder points (green = RX from TTL, yellow = TX from TTL, black = GND):

<p float="left">
    <img src="img/USB-to-UART_connection.jpg" height="400">
</p>

| USB <-> UART HW | LCD               |
| --------------- | ----------------- |
| 5V (optional)   | 5V                |
| GND             | GND               |
| TXD             | RX                |
| RXD             | TX                |

> **Note**: the screenshots in this section (`img/photo5.jpg`, `img/photo6.jpg`, `img/photo7.jpg`) come from the Printables guide linked above — put the images into the `img/` folder of your repository copy.

## Update the LCD screen firmware
1. Copy the LCD screen firmware `LCD/20260822.tft` to the root of a FAT32 formatted micro-SD card.
2. Make sure the LCD screen is powered off.
3. Insert the micro-SD card into the LCD screen's SD card holder. The back-cover needs to be removed.
4. Power on the LCD screen and wait for the screen to say `Update Successed!`

A more detailed guide on the LCD screen firmware update can be found on the [Elegoo web-pages](https://www.elegoo.com/blogs/3d-printing/elegoo-neptune-3-pro-plus-max-fdm-3d-printer-support-files).

## Installation (automated installer)

Install in this order:

1. **Install Klipper + Moonraker + Mainsail/Fluidd** on the SBC (easiest with [KIAUH](https://github.com/dw-0/kiauh)).
2. **Flash the LCD firmware** (section above).
3. **Wire the screen** through the USB-to-UART converter (section above) and desolder the two resistors.
4. **Get the code** and run the installer:

```bash
cd ~/
git clone <your fork URL> KlipperLCD   # or upload the files to ~/KlipperLCD
cd KlipperLCD
sudo python3 install.py
```

The installer runs 10 steps and is **idempotent** (safe to re-run, every change is backed up as `*.bak-YYYYMMDD-HHMMSS`):

1. Environment (Python 3.8+, architecture, OS)
2. Project files (`main.py`, `lcd.py`, `printer.py`, `lib_col_pic*.so`)
3. User and paths (service user, `klippy.sock`, dialout group)
4. **IP addresses** — the author's LAN addresses (e.g. `192.168.0.27`) are automatically replaced with this machine's address; `127.0.0.1` is left untouched; modified files are verified by compilation and rolled back on error
5. Python libraries (`pyserial`, `Pillow`, `requests`) — via apt, fallback to pip
6. `lib_col_pic` thumbnail encoder (checks the `.so` matches your Python/architecture)
7. Display serial port (auto-detects `/dev/ttyUSB*` and patches `main.py` if needed)
8. Moonraker / nginx / Klipper health checks (with authorization hints on 401/403)
9. systemd unit `KlipperLCD.service` (installed + enabled for autostart)
10. **Final test** — restarts the service and waits for `KlipperLCD start` in `/tmp/KlipperLCD.log`: first-start guarantee

Useful installer options:

```bash
python3 install.py --check-only              # diagnostics only, changes nothing
sudo python3 install.py --ip 192.168.1.50    # set your IP manually (if auto-detection fails)
sudo python3 install.py --url 127.0.0.1      # set the Moonraker address in main.py
sudo python3 install.py --port /dev/ttyUSB0  # set the serial port manually
sudo python3 install.py --uninstall          # remove the service (project files are kept)
```

5. **Reboot** and check the log: `tail -f /tmp/KlipperLCD.log`

> **Note**: the screen waits for Moonraker at boot — a few lines like `HTTP error`, `Web site exists` or `502` in the log during startup are normal. The interface appears as soon as Moonraker (nginx :80) is up.

## Commands

Start KlipperLCD manually (for debugging):

```bash
sudo systemctl stop KlipperLCD.service
cd ~/KlipperLCD && python3 main.py
```

**If your screen does not autostart, do these commands:**

```bash
sudo systemctl enable --now KlipperLCD.service
```

Verify it is enabled:

```bash
systemctl is-enabled KlipperLCD.service   # should return: enabled
```

If it is still not enabled (e.g. the unit was installed manually), copy the unit and enable it again:

```bash
sudo cp ~/KlipperLCD/KlipperLCD.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now KlipperLCD.service
```

## Known behavior — the Print button is slow on purpose

When you press **Print** on the main page, it can take a few seconds before the file list appears. **This is intentional** — the screen deliberately waits before loading the file list to avoid errors (requesting files while the system is busy causes failures). Do not try to "fix" this delay.

## Console
The console is enabled by default and can be accessed by clicking the center top of the main screen or by clicking the thumbnail area while printing.

The console enables sending commands and will display all gcode responses and information from Klipper normally found in the console tab in Mainsail or Fluidd.

<p float="left">
    <img src="img/console.PNG" height="400">
    <img src="img/console_key.PNG" height="400">
    <img src="img/console_num.PNG" height="400">
</p>

## Thumbnails
KlipperLCD also supports thumbnails!

Follow this guide to enable thumbnails in your slicer: https://klipperscreen.readthedocs.io/en/latest/Thumbnails/

When you start a print from the web interface, the screen shows the thumbnail of the file that is actually printing.

<p float="left">
    <img src="img/thumb1.png" height="400">
    <img src="img/thumb2.png" height="400">
</p>

## Legacy: direct wiring to a board UART (not recommended for BTT CB1 v1.2)
> **_Note_**: You can safely skip this section if you wired the display through a USB-to-UART converter (recommended).

### To a Raspberry Pi UART
1. Remove the back-cover of the LCD by unscrewing the four screws.

2. Connect the LCD to the Raspberry Pi UART according to the table below:

    | Raspberry Pi  | LCD               |
    | ------------- | ----------------- |
    | Pin 4 (5V)    | 5V                |
    | Pin 6 (GND)   | GND               |
    | GPIO 14 (TXD) | RX                |
    | GPIO 15 (RXD) | TX                |

    <p float="left">
        <img src="img/rpi_conn.png" height="400">
        <img src="img/LCD_conn.png" height="400">
    </p>

### Enable the UART
Follow the standard [Raspberry Pi UART configuration](https://www.raspberrypi.org/documentation/configuration/uart.md):

  * Start `raspi-config`
  * Select option 3 - Interface Options
  * Select option P6 - Serial Port
  * At the prompt *Would you like a login shell to be accessible over serial?* answer **No**
  * At the prompt *Would you like the serial port hardware to be enabled?* answer **Yes**
  * Exit and reboot

  In brief, add a line to the `/boot/config.txt` file to apply a Device Tree overlay:

    dtoverlay=disable-bt

## Credits
* Original KlipperLCD: [joakimtoe](https://github.com/joakimtoe/KlipperLCD)
* Hardware upgrade guide: [Elegoo Neptune 3 Pro Klipper Upgrade with BTT Pi (Printables)](https://www.printables.com/model/841472-elegoo-neptune-3-pro-klipper-upgrade-with-btt-pi-v)
* [Klipper](https://www.klipper3d.org/), [Moonraker](https://github.com/Arksine/moonraker), [Mainsail](https://docs.mainsail.xyz/), [Fluidd](https://docs.fluidd.xyz/)
