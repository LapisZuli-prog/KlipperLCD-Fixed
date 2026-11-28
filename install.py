#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KlipperLCD — installer/diagnostic tool for the Elegoo Neptune 3 Pro screen
firmware (Klipper + Moonraker + Mainsail, BigTreeTech CB1 / Armbian / Debian).

The script is placed INSIDE the project directory (next to main.py) and run
on the printer over SSH:

    sudo python3 install.py              # full installation + test run
    python3 install.py --check-only      # diagnostics only, changes nothing
    sudo python3 install.py --uninstall  # remove the service (project files are kept)
    sudo python3 install.py --ip 192.168.1.50   # your IP if auto-detection is unavailable

What is checked and configured:
  * environment: Python >= 3.8, architecture, OS;
  * project files: main.py, lcd.py, printer.py, lib_col_pic*.so;
  * Python libraries: pyserial, Pillow, requests — installed via apt,
    on failure via pip (--break-system-packages), the result is re-checked
    with a real import;
  * lib_col_pic — compiled thumbnail encoder module (checked with a real
    import; must match the Python version and architecture);
  * display serial port: auto-detection of /dev/ttyUSB*|ttyACM*,
    main.py is patched automatically on mismatch (with a backup),
    access permissions are checked (dialout group);
  * IP addresses: author's LAN addresses in the project files (e.g. 192.168.0.27)
    are replaced automatically with this machine's address (or the --ip key);
    service addresses like 127.0.0.1 are left untouched; if the address cannot
    be detected, the files are left as is; after replacement the files are
    verified by compilation and rolled back on error;
  * Moonraker: HTTP check via nginx (:80) and directly (:7125),
    authorization hints on 401/403;
  * klippy.sock: path and Klipper state;
  * KlipperLCD.service systemd unit: installation (old one backed up), enable;
  * final test: the service is restarted and /tmp/KlipperLCD.log is watched
    for up to --wait seconds for the line "KlipperLCD start" — first-start guarantee.

Return codes: 0 — success (warnings allowed), 2 — critical errors.
The script is idempotent: it can be run repeatedly, all changes are made
with backups (*.bak-YYYYMMDD-HHMMSS).
"""

import argparse
import glob
import grp
import os
import pwd
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

UNIT_NAME = "KlipperLCD.service"
UNIT_PATH = "/etc/systemd/system/" + UNIT_NAME
LOG_PATH = "/tmp/KlipperLCD.log"

# module -> apt package / pip package
APT_PKGS = {"serial": "python3-serial", "PIL": "python3-pil", "requests": "python3-requests"}
PIP_PKGS = {"serial": "pyserial", "PIL": "Pillow", "requests": "requests"}

PROJECT_FILES = ["main.py", "lcd.py", "printer.py"]

CHANGES = []  # what the script changed on the system
WARNS = []  # non-critical problems
ERRORS = []  # critical problems

UNIT_TEMPLATE = """# KlipperLCD — Elegoo Neptune screen firmware (Klipper)
# Installed by install.py {ts}
[Unit]
Description=KlipperLCD Service (Elegoo Neptune screen for Klipper)
After=network-online.target moonraker.service nginx.service
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User={user}
WorkingDirectory={project}
ExecStart={python} -u {project}/main.py
Restart=always
RestartSec=2
StandardOutput=append:{log}
StandardError=append:{log}
{supp}\
[Install]
WantedBy=multi-user.target
"""


# ---------------------------------------------------------------- output ----
class C:
    enabled = True
    G = ""  # green
    Y = ""  # yellow
    R = ""  # red
    B = ""  # cyan
    D = ""  # dim
    N = ""  # reset

    @classmethod
    def setup(cls, on):
        cls.enabled = bool(on)
        if on:
            cls.G, cls.Y, cls.R, cls.B, cls.D, cls.N = \
                "\033[92m", "\033[93m", "\033[91m", "\033[96m", "\033[90m", "\033[0m"
        else:
            cls.G = cls.Y = cls.R = cls.B = cls.D = cls.N = ""


def ok(msg):
    print("  %s[ OK ]%s %s" % (C.G, C.N, msg))


def warn(msg):
    print("  %s[ !! ]%s %s" % (C.Y, C.N, msg))
    WARNS.append(msg)


def err(msg):
    print("  %s[FAIL]%s %s" % (C.R, C.N, msg))
    ERRORS.append(msg)


def act(msg):
    print("  %s[ -> ]%s %s" % (C.B, C.N, msg))
    CHANGES.append(msg)


def info(msg):
    print("       %s%s%s" % (C.D, msg, C.N))


def head(idx, total, title):
    line = "─" * max(8, 52 - len(title))
    print("\n%s[%d/%d] %s %s%s" % (C.B, idx, total, title, line, C.N))


# ------------------------------------------------------------- utilities ----
def run(cmd, timeout=60, user=None, cwd=None, env=None):
    """Run a command. Returns: (code, stdout, stderr). Never raises."""
    e = dict(os.environ)
    if env:
        e.update(env)
    try:
        if user and user != current_user():
            if shutil.which("runuser"):
                cmd = ["runuser", "-u", user, "--"] + cmd
            elif shutil.which("sudo"):
                cmd = ["sudo", "-u", user, "--"] + cmd
        p = subprocess.run(cmd, timeout=timeout, cwd=cwd, env=e,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, errors="replace")
        return p.returncode, p.stdout or "", p.stderr or ""
    except FileNotFoundError:
        return 127, "", "command not found: %s" % cmd[0]
    except subprocess.TimeoutExpired:
        return 124, "", "timeout: %s" % " ".join(cmd)


def current_user():
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return "root"


def is_root():
    return os.getuid() == 0


def user_exists(name):
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def ensure_root_or_reexec():
    """For modes that modify the system. Re-executes itself via sudo."""
    if is_root():
        return
    if shutil.which("sudo"):
        print("Root privileges required — re-running via sudo...")
        cmd = ["sudo", "--", sys.executable, os.path.abspath(__file__)] + sys.argv[1:]
        os.execvp("sudo", cmd)
    print("Run the script as root: sudo python3 install.py")
    sys.exit(2)


def detect_printer_user():
    """The user owning /home/*/printer_data (kiauh layout)."""
    for home in sorted(glob.glob("/home/*")):
        comms = os.path.join(home, "printer_data", "comms")
        if os.path.isdir(comms):
            try:
                return pwd.getpwuid(os.stat(comms).st_uid).pw_name
            except KeyError:
                pass
    su = os.environ.get("SUDO_USER")
    if su and su != "root":
        return su
    if user_exists("biqu"):
        return "biqu"
    return current_user()


def read_text(path):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def backup_file(path):
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = "%s.bak-%s" % (path, ts)
    shutil.copy2(path, bak)
    return bak


# ------------------------------------------------------------ IP addresses --
# IPv4 in text; does not match versions (v0.13.0-820) or chains of 5+ octets
LAN_RE = re.compile(r"(?<![\w.])(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})(?![\w.])")


def valid_ipv4(s):
    parts = s.split(".")
    if len(parts) != 4:
        return False
    return all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)


def ip_is_lan(ip):
    """Private (RFC1918) addresses — only these are subject to replacement."""
    if not valid_ipv4(ip):
        return False
    a, b = int(ip.split(".")[0]), int(ip.split(".")[1])
    return (a == 10
            or (a == 172 and 16 <= b <= 31)
            or (a == 192 and b == 168))


def detect_local_ip():
    """This machine's IP via the default route; None if there is no network."""
    for probe in ("8.8.8.8", "1.1.1.1", "192.168.0.255", "10.255.255.255"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect((probe, 9))  # UDP: the packet is not actually sent
                ip = s.getsockname()[0]
            finally:
                s.close()
            if valid_ipv4(ip) and not ip.startswith(("127.", "169.254.")):
                return ip
        except OSError:
            pass
    rc, out, _e = run(["ip", "route", "get", "1.1.1.1"], timeout=10)
    if rc == 0:
        m = re.search(r"src\s+(\d{1,3}(?:\.\d{1,3}){3})", out)
        if m and valid_ipv4(m.group(1)):
            return m.group(1)
    return None


def scan_project_ips(project):
    """All IPv4 in project *.py files: {file: {address: [line numbers]}}."""
    found = {}
    for fn in sorted(glob.glob(os.path.join(project, "*.py"))):
        try:
            text = read_text(fn)
        except OSError:
            continue
        ips = {}
        for i, ln in enumerate(text.splitlines(), 1):
            for m in LAN_RE.finditer(ln):
                ips.setdefault(m.group(1), []).append(i)
        if ips:
            found[fn] = ips
    return found


def step_ip_addresses(args, state, idx, total):
    head(idx, total, "IP addresses (yours instead of the author's)")
    if not state.get("project"):
        err("project directory not detected — IP step skipped")
        return False
    found = scan_project_ips(state["project"])

    lan = sorted({ip for ips in found.values() for ip in ips if ip_is_lan(ip)})
    for ip in sorted({ip for ips in found.values() for ip in ips if not ip_is_lan(ip)}):
        info("%s — service address (127.0.0.1 etc.), left untouched" % ip)
    for fn, ips in sorted(found.items()):
        hits = [ip for ip in ips if ip_is_lan(ip)]
        if hits:
            info("%s: %s" % (os.path.basename(fn), ", ".join(sorted(hits))))
    if not lan:
        ok("no author's LAN addresses found in project files — no replacement needed")

    # replacement target: --ip -> auto-detection -> optional manual input
    target, src = None, None
    if args.ip:
        if valid_ipv4(args.ip):
            target, src = args.ip, "set via --ip"
        else:
            err("invalid --ip: %s" % args.ip)
    if not target:
        target = detect_local_ip()
        if target:
            src = "detected automatically"
    if not target and sys.stdin.isatty() and not args.check_only:
        try:
            ans = input("       Enter your IP (Enter to skip replacement): ").strip()
        except (EOFError, KeyboardInterrupt):
            ans = ""
        if valid_ipv4(ans):
            target, src = ans, "entered manually"
    state["ip_target"] = target
    if target:
        info("IP to substitute: %s (%s)" % (target, src))

    changed = []
    if target and lan:
        def _sub(m):
            return target if ip_is_lan(m.group(1)) else m.group(1)

        for fn in sorted(found):
            old_text = read_text(fn)
            new_text = LAN_RE.sub(_sub, old_text)  # single pass, no cascade
            if new_text == old_text:
                continue
            if args.check_only:
                warn("[dry-run] %s: %s -> %s"
                     % (os.path.basename(fn), ", ".join(lan), target))
                continue
            bak = backup_file(fn)
            with open(fn, "w", encoding="utf-8") as f:
                f.write(new_text)
            act("%s: %s -> %s (backup: %s)"
                % (os.path.basename(fn), ", ".join(lan), target, bak))
            changed.append(fn)

        # safety net: modified files must compile, otherwise roll back
        if changed:
            bad = []
            py = state.get("python") or sys.executable
            for fn in changed:
                rc, _o, e = run([py, "-m", "py_compile", fn], timeout=30,
                                user=state.get("user"), cwd=state["project"])
                if rc != 0:
                    bad.append(fn)
            if bad:
                for fn in bad:
                    err("%s does not compile after replacement — rolling back" % os.path.basename(fn))
                for fn in changed:
                    baks = sorted(glob.glob(fn + ".bak-*"))
                    if baks:
                        shutil.copy2(baks[-1], fn)
                        info("restored %s" % os.path.basename(baks[-1]))
                return False
            ok("modified files passed the compilation check")
    elif lan and target and not args.check_only:
        ok("all LAN addresses already equal %s — no replacement needed" % target)
    elif lan and not target:
        warn("Could not detect this machine's IP — files left as is. "
             "Set it manually: sudo python3 install.py --ip 192.168.x.x")

    # final Moonraker address in main.py (--url keeps the old behavior)
    main_py = state.get("main_py")
    url_cur = None
    if main_py and os.path.isfile(main_py):
        m = re.search(r"URL\s*=\s*[\"']([^\"']+)[\"']", read_text(main_py))
        if m:
            url_cur = m.group(1)
    state["url"] = url_cur or "?"
    if url_cur:
        if args.url and args.url != url_cur:
            if args.check_only:
                warn("main.py: URL=%s, but %s requested (--url)" % (url_cur, args.url))
            else:
                bak = backup_file(main_py)
                new = read_text(main_py).replace('URL="%s"' % url_cur,
                                                 'URL="%s"' % args.url, 1)
                with open(main_py, "w", encoding="utf-8") as f:
                    f.write(new)
                act("main.py: URL %s -> %s (backup: %s)" % (url_cur, args.url, bak))
                state["url"] = args.url
        elif url_cur == "127.0.0.1":
            ok("Moonraker address in main.py: 127.0.0.1 (local, via nginx)")
        elif ip_is_lan(url_cur):
            warn("main.py targets an external address %s — 127.0.0.1 is more reliable "
                 "(Moonraker is local): sudo python3 install.py --url 127.0.0.1" % url_cur)
        else:
            ok("Moonraker address in main.py: %s" % url_cur)

    # soft hint about moonraker.conf (the file itself is NOT modified)
    home = state.get("home")
    conf = os.path.join(home, "printer_data", "config", "moonraker.conf") if home else None
    if conf and os.path.isfile(conf):
        hits = sorted({m.group(1) for m in LAN_RE.finditer(read_text(conf))
                       if ip_is_lan(m.group(1))})
        if hits:
            info("moonraker.conf contains LAN addresses: %s" % ", ".join(hits))
            info("check [authorization] trusted_clients: it should contain "
                 "127.0.0.1 and your subnet (e.g. 192.168.0.0/16)")
    return True


def http_probe(url, timeout=5):
    """Returns (HTTP code or None, short error description)."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "klipperlcd-installer"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.getcode(), ""
    except urllib.error.HTTPError as e:
        return e.code, str(e.reason)
    except Exception as e:
        return None, str(e)[:120]


def svc_active(name):
    if not shutil.which("systemctl"):
        return None
    rc, out, _err = run(["systemctl", "is-active", name], timeout=15)
    return out.strip() == "active"


def tail(path, n=15, from_off=0):
    if not os.path.exists(path):
        return ""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        if from_off:
            f.seek(from_off)
        lines = f.read().splitlines()
    return "\n       ".join(lines[-n:])


def module_ok(python, module, user=None, cwd=None):
    rc, _out, e = run([python, "-c", "import %s" % module], timeout=30, user=user, cwd=cwd)
    if rc == 0:
        return True, ""
    lines = [l for l in e.strip().splitlines() if l.strip()]
    return False, lines[-1] if lines else "import failed"


# ---------------------------------------------------------------- steps -----
def step_environment(args, state, idx, total):
    head(idx, total, "Environment")
    st = 0
    # OS
    osname = ""
    try:
        for ln in read_text("/etc/os-release").splitlines():
            if ln.startswith("PRETTY_NAME="):
                osname = ln.split("=", 1)[1].strip().strip('"')
    except Exception:
        pass
    rc, arch, _ = run(["uname", "-m"], timeout=10)
    info("OS: %s (%s)" % (osname or "Linux", arch.strip() or "?"))

    # Python interpreter the service will run under.
    # System interpreter takes priority: the systemd unit runs without a venv.
    ver = ""
    py = None
    for cand in ("/usr/bin/python3", shutil.which("python3"), sys.executable):
        if not cand or not os.path.isfile(cand):
            continue
        rc, out, _ = run([cand, "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"],
                         timeout=15)
        if rc == 0 and out.strip():
            py, ver = cand, out.strip()
            break
    state["python"] = py
    if not py:
        err("No working python3 interpreter found")
        return False
    major, minor = (int(x) for x in ver.split(".")[:2])
    if (major, minor) >= (3, 8):
        ok("Python %s (%s)" % (ver, py))
    else:
        err("Python %s is too old — 3.8+ required" % ver)
        st = 1

    state["arch"] = arch.strip()
    # systemctl
    if shutil.which("systemctl"):
        ok("systemd available")
    else:
        warn("systemctl not found — service installation will be skipped")
    return st == 0


def step_project(args, state, idx, total):
    head(idx, total, "Project files")
    project = os.path.abspath(args.project_dir or os.path.dirname(os.path.abspath(__file__)))
    state["project"] = project
    if not os.path.isdir(project):
        err("Project directory not found: %s (use --project-dir)" % project)
        return False
    info("Directory: %s" % project)

    allok = True
    for fn in PROJECT_FILES:
        p = os.path.join(project, fn)
        if os.path.isfile(p):
            ok("%s found" % fn)
        else:
            err("%s missing in %s" % (fn, project))
            allok = False

    sos = sorted(glob.glob(os.path.join(project, "lib_col_pic*")))
    if sos:
        for s in sos:
            ok("found %s" % os.path.basename(s))
        state["has_libcol"] = True
    else:
        err("lib_col_pic*.so not found — thumbnail rendering will not work without it")
        info("Copy a lib_col_pic*.so built for Python %s/%s into the project directory"
             % ("3.13", state.get("arch") or "aarch64"))
        allok = False
    state["main_py"] = os.path.join(project, "main.py")
    return allok


def step_user(args, state, idx, total):
    head(idx, total, "User and paths")
    user = args.user or detect_printer_user()
    state["user"] = user
    if not user_exists(user):
        err("User '%s' does not exist (use --user)" % user)
        return False
    ok("Service user: %s" % user)
    home = pwd.getpwnam(user).pw_dir
    state["home"] = home

    pd = os.path.join(home, "printer_data")
    if os.path.isdir(pd):
        ok("printer_data: %s" % pd)
    else:
        warn("%s not found — Klipper may be installed differently" % pd)

    sock = args.sock or os.path.join(home, "printer_data", "comms", "klippy.sock")
    state["sock"] = sock
    info("klippy.sock: %s" % sock)

    # dialout group
    rc, groups, _ = run(["id", "-nG", user], timeout=15)
    groups = groups.split()
    if "dialout" in groups:
        ok("%s is a member of the dialout group" % user)
    elif args.check_only:
        warn("%s is NOT in the dialout group — access to /dev/ttyUSB* will be denied" % user)
    else:
        rc2, _o, e2 = run(["usermod", "-aG", "dialout", user], timeout=30)
        if rc2 == 0:
            act("added to the dialout group: usermod -aG dialout %s" % user)
        else:
            err("failed to add %s to dialout: %s" % (user, e2.strip()[:100]))
    return True


def step_python_deps(args, state, idx, total):
    head(idx, total, "Python libraries (pyserial, Pillow, requests)")
    py = state["python"]
    user = state.get("user")
    missing = []
    for mod in ("serial", "PIL", "requests"):
        good, e = module_ok(py, mod, user=user)
        if good:
            ok("%s imports fine" % mod)
        else:
            warn("%s does NOT import (%s)" % (mod, e[:80]))
            missing.append(mod)

    if not missing:
        return True
    if args.check_only:
        err("Missing libraries: %s — run the installation without --check-only" %
            ", ".join(missing))
        return False

    # --- path 1: apt (bypasses PEP 668 on Debian trixie) ---
    still = []
    if shutil.which("apt-get"):
        pkgs = [APT_PKGS[m] for m in missing]
        act("apt-get install -y %s" % " ".join(pkgs))
        env = {"DEBIAN_FRONTEND": "noninteractive"}
        rc, _o, e = run(["apt-get", "install", "-y"] + pkgs, timeout=600, env=env)
        if rc != 0:
            info("apt exited with code %d — trying apt-get update and retry" % rc)
            if e.strip():
                info("apt stderr: %s" % e.strip().splitlines()[-1][:160])
            run(["apt-get", "update"], timeout=300, env=env)
            rc, _o, e = run(["apt-get", "install", "-y"] + pkgs, timeout=600, env=env)
        if rc != 0:
            warn("apt failed to install packages (code %d): %s" %
                 (rc, e.strip().splitlines()[-1][:160] if e.strip() else "unknown reason"))
            still = missing[:]
        else:
            ok("packages installed via apt")
    else:
        still = missing[:]

    # --- path 2: pip --break-system-packages ---
    still = [m for m in still if not module_ok(py, m, user=user)[0]]
    if still:
        rc0, _o, _e = run([py, "-m", "pip", "--version"], timeout=30)
        if rc0 != 0:
            run(["apt-get", "install", "-y", "python3-pip"], timeout=600,
                env={"DEBIAN_FRONTEND": "noninteractive"})
        pips = [PIP_PKGS[m] for m in still]
        act("%s -m pip install --break-system-packages %s" % (py, " ".join(pips)))
        rc, _o, e = run([py, "-m", "pip", "install", "--break-system-packages"] + pips,
                        timeout=600)
        if rc != 0:
            info("pip with --break-system-packages failed (code %d), trying without it" % rc)
            rc, _o, e = run([py, "-m", "pip", "install"] + pips, timeout=600)
        if rc != 0:
            warn("pip stderr: %s" % (e.strip().splitlines()[-1][:160] if e.strip() else "?"))

    # --- final re-check ---
    bad = []
    for mod in ("serial", "PIL", "requests"):
        good, e = module_ok(py, mod, user=user)
        if good:
            ok("%s imports fine (post-install check)" % mod)
        else:
            err("%s still does not work after installation: %s" % (mod, e[:100]))
            bad.append(mod)
    return not bad


def step_lib_col_pic(args, state, idx, total):
    head(idx, total, "lib_col_pic (thumbnail encoder)")
    if not state.get("has_libcol"):
        info("file missing — see the error in the 'Project files' section")
        return False  # the error is already recorded in step_project
    py = state["python"]
    user = state.get("user")
    cwd = state["project"]
    if not is_root() and args.check_only:
        info("the check runs as the current user")
        user = None
    good, e = module_ok(py, "lib_col_pic", user=user, cwd=cwd)
    if good:
        ok("lib_col_pic imports under %s" % py)
        return True
    err("lib_col_pic import failed: %s" % e[:120])
    info("Common cause: the .so was built for a different Python version or architecture.")
    info("You need a file like lib_col_pic.cpython-3XX-<arch>.so for the current Python.")
    return False


def step_serial(args, state, idx, total):
    head(idx, total, "Display serial port")
    ports = sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))
    if ports:
        for p in ports:
            info("found device: %s" % p)
    else:
        err("No serial devices /dev/ttyUSB*|ttyACM* found.")
        info("Check: the screen USB cable is plugged in, the screen has power,")
        info("lsusb shows the device (usually CH340/CP210x).")
        return False

    # current port in main.py
    cur = None
    main_py = state.get("main_py")
    if main_py and os.path.isfile(main_py):
        m = re.search(r"self\.lcd\s*=\s*LCD\(\s*[\"']([^\"']+)[\"']", read_text(main_py))
        if m:
            cur = m.group(1)
    info("port currently set in main.py: %s" % cur)

    # target port selection
    target = args.port or cur
    if target not in ports:
        if len(ports) == 1 and not args.port:
            target = ports[0]
        elif cur and cur in ports:
            target = cur
        else:
            err("Could not pick a port unambiguously. Found: %s. Use --port." %
                ", ".join(ports))
            return False

    if target != cur and main_py and os.path.isfile(main_py):
        if args.check_only:
            warn("main.py refers to %s, but the existing device is: %s" % (cur, target))
        else:
            bak = backup_file(main_py)
            new = read_text(main_py).replace('"%s"' % cur, '"%s"' % target, 1)
            with open(main_py, "w", encoding="utf-8") as f:
                f.write(new)
            act("main.py: port %s -> %s (backup: %s)" % (cur, target, bak))
    else:
        ok("port %s matches main.py" % target)
    state["port"] = target

    # permission check: open the port as the service user
    svc_running = svc_active(UNIT_NAME)
    if svc_running and not args.check_only:
        info("the service is already running — direct port test skipped (port busy),")
        info("the final test run will verify the port")
        return True
    py = state["python"]
    rc, _o, e = run([py, "-c", "f=open(%r,'r+b'); f.close(); print('ok')" % target],
                    user=state.get("user"), timeout=15)
    if rc == 0:
        ok("port %s opens as %s" % (target, state.get("user")))
        return True
    if "Permission denied" in (e or ""):
        warn("no access to %s: %s" % (target, e.strip()[:100]))
        info("Check the dialout group and the udev rule; re-login needed after usermod")
        return False
    # other errors (device busy etc.) — non-critical
    warn("could not open the port for the test (%s) — it may be busy with another process"
         % (e.strip()[:80] or "code %d" % rc))
    return True


def step_services_network(args, state, idx, total):
    head(idx, total, "Moonraker / nginx / Klipper")
    # klipper / moonraker as services
    for name in ("klipper", "moonraker"):
        st = svc_active(name)
        if st is True:
            ok("%s service is active" % name)
        elif st is False:
            warn("%s service is NOT active" % name)
        else:
            info("could not determine the status of %s (no systemctl)" % name)

    # Moonraker via nginx (as main.py does) and directly
    code, e = http_probe("http://127.0.0.1/printer/objects/list")
    if code == 200:
        ok("Moonraker responds via 127.0.0.1:80 (nginx)")
    elif code in (401, 403):
        warn("Moonraker returned %d — configure [authorization] in moonraker.conf:" % code)
        info("[authorization]")
        info("trusted_clients:")
        info("    127.0.0.1")
        info("    192.168.0.0/16")
    elif code == 502:
        warn("nginx is alive but Moonraker is not up yet (502) — the screen service will wait for it")
    elif code == 500:
        warn("Moonraker responds but Klipper is not ready yet (500) — normal at startup")
    elif code is not None:
        warn("unexpected HTTP %d response from 127.0.0.1:80 (%s)" % (code, e))
    else:
        code2, _e2 = http_probe("http://127.0.0.1:7125/printer/objects/list")
        if code2 is not None:
            warn("nginx on :80 is unreachable, but Moonraker is alive on :7125")
            info("main.py targets port 80 — make sure nginx (Mainsail) is installed")
        else:
            warn("Moonraker is unreachable on both :80 and :7125")
            info("The screen will wait for Moonraker (this is the normal boot loop),")
            info("but without Moonraker the interface will never appear.")

    # klippy.sock
    sock = state.get("sock")
    if os.path.exists(sock):
        ok("klippy.sock exists: %s" % sock)
    else:
        if svc_active("klipper") is False:
            warn("klippy.sock missing, klipper service is not running")
        else:
            info("klippy.sock not there yet — it will appear once Klipper is ready")
    return True


def build_unit_text(state):
    supp = ""
    try:
        grp.getgrnam("dialout")
        supp = "SupplementaryGroups=dialout\n"
    except KeyError:
        pass
    return UNIT_TEMPLATE.format(ts=datetime.now().strftime("%Y-%m-%d %H:%M"),
                                user=state["user"], project=state["project"],
                                python=state["python"], log=LOG_PATH, supp=supp)


def step_service(args, state, idx, total):
    head(idx, total, "systemd unit %s" % UNIT_NAME)
    if not shutil.which("systemctl"):
        warn("systemd unavailable — install the unit manually (see KlipperLCD.service)")
        return False

    unit_text = build_unit_text(state)

    if args.check_only:
        if os.path.exists(UNIT_PATH):
            t = read_text(UNIT_PATH)
            m = re.search(r"ExecStart=(.+)", t)
            info("unit installed: %s" % UNIT_PATH)
            info("ExecStart: %s" % (m.group(1).strip() if m else "?"))
            ok("unit in place")
        else:
            warn("unit not installed (run without --check-only to install)")
        st = svc_active(UNIT_NAME)
        if st is True:
            ok("service %s is running" % UNIT_NAME)
        elif st is False:
            warn("service %s is not running" % UNIT_NAME)
        return True

    changed = False
    if os.path.exists(UNIT_PATH):
        old = read_text(UNIT_PATH)
        if old != unit_text:
            bak = backup_file(UNIT_PATH)
            changed = True
            act("unit updated (old one saved: %s)" % bak)
        else:
            ok("unit already up to date")
    else:
        changed = True
        act("unit created: %s" % UNIT_PATH)

    if changed:
        with open(UNIT_PATH, "w", encoding="utf-8") as f:
            f.write(unit_text)
        os.chmod(UNIT_PATH, 0o644)
        run(["systemctl", "daemon-reload"], timeout=30)

    rc, _o, e = run(["systemctl", "enable", UNIT_NAME], timeout=30)
    if rc == 0:
        ok("service added to autostart (enable)")
    else:
        err("systemctl enable failed: %s" % e.strip()[:120])

    # hint about update_manager (we do not modify moonraker.conf ourselves)
    conf = os.path.join(state.get("home", ""), "printer_data", "config", "moonraker.conf")
    if os.path.isfile(conf):
        if "update_manager klipperlcd" not in read_text(conf):
            info("To let the screen be updated from Mainsail, add to moonraker.conf:")
            info("[update_manager klipperlcd]")
            info("type: git_repo")
            info("path: %s" % state["project"])
            info("origin: <URL of your KlipperLCD git repository>")
            info("managed_services: %s" % UNIT_NAME)
        else:
            ok("update_manager klipperlcd already configured")
    return True


def guess_problem(tail_text):
    if "Unable to connect socket" in tail_text:
        return "klippy.sock does not exist — Klipper did not start"
    if "HTTP error" in tail_text or "non-JSON" in tail_text or "Network is unreachable" in tail_text:
        return "waiting for Moonraker/network — check klipper/moonraker/nginx"
    if "Display write error" in tail_text or "Display read error" in tail_text:
        return "display UART problem: port busy/wrong port/screen power"
    if "Traceback" in tail_text:
        return "Python crash — see the log below"
    if "Waiting for connect" in tail_text:
        return "waiting for klippy.sock — Klipper is still starting"
    return "see the last lines of the log"


def step_final_test(args, state, idx, total):
    head(idx, total, "Test run (first-start guarantee)")
    if args.check_only:
        info("in --check-only mode the test run is not performed")
        return True
    if args.no_start:
        info("--no-start: the service was not restarted.")
        info("Check manually: sudo systemctl restart %s && tail -f %s"
             % (UNIT_NAME, LOG_PATH))
        return True
    if not shutil.which("systemctl"):
        warn("systemd unavailable — test skipped")
        return False

    size0 = os.path.getsize(LOG_PATH) if os.path.exists(LOG_PATH) else 0
    act("systemctl restart %s" % UNIT_NAME)
    rc, _o, e = run(["systemctl", "restart", UNIT_NAME], timeout=60)
    if rc != 0:
        err("failed to restart the service: %s" % e.strip()[:120])
        return False

    wait = max(10, args.wait)
    deadline = time.time() + wait
    last_new = ""
    while time.time() < deadline:
        time.sleep(2)
        st = svc_active(UNIT_NAME)
        new = ""
        if os.path.exists(LOG_PATH):
            with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
                f.seek(size0)
                new = f.read()
        last_new = new
        if "KlipperLCD start" in new:
            ok("SCREEN READY: the 'KlipperLCD start' line appeared in the log")
            info("last log lines:")
            info(tail(LOG_PATH, 6, from_off=size0))
            return True
        if "Traceback" in new or "Forcing restart" in new:
            err("a crash was found in the log:")
            info(tail(LOG_PATH, 12, from_off=size0))
            return False
        if st is False:
            err("service stopped working (systemd restarts it automatically):")
            info(tail(LOG_PATH, 12, from_off=size0))
            return False
    err("the screen did not finish booting within %d s. %s" % (wait, guess_problem(last_new)))
    info("last log lines:")
    info(tail(LOG_PATH, 12, from_off=size0))
    info("full log: %s" % LOG_PATH)
    return False


# -------------------------------------------------------- install/uninstall -
def do_uninstall(args):
    ensure_root_or_reexec()
    head(1, 1, "Removing the service")
    for cmd, desc in ((["systemctl", "stop", UNIT_NAME], "stopping"),
                      (["systemctl", "disable", UNIT_NAME], "disabling autostart")):
        rc, _o, _e = run(cmd, timeout=30)
        info("%s: %s" % (desc, "done" if rc == 0 else "skipped/failed"))
    if os.path.exists(UNIT_PATH):
        bak = backup_file(UNIT_PATH)
        os.remove(UNIT_PATH)
        act("unit removed (copy: %s)" % bak)
        run(["systemctl", "daemon-reload"], timeout=30)
    else:
        info("unit %s not found" % UNIT_PATH)
    ok("Project files untouched. Log: %s" % LOG_PATH)


def summary(args, state):
    print("\n" + C.B + "═══ SUMMARY ═══" + C.N)
    info("Project:      %s" % state.get("project", "?"))
    info("User: %s | Python: %s | Port: %s | Moonraker: %s"
         % (state.get("user", "?"), state.get("python", "?"), state.get("port", "not detected"),
            state.get("url", "?")))
    info("Service log:  %s" % LOG_PATH)
    if CHANGES:
        print(C.G + "  Changes:" + C.N)
        for c in CHANGES:
            print("    + " + c)
    if WARNS:
        print(C.Y + "  Warnings (%d):" % len(WARNS) + C.N)
        for w in WARNS:
            print("    ! " + w)
    if ERRORS:
        print(C.R + "  Errors (%d):" % len(ERRORS) + C.N)
        for e in ERRORS:
            print("    X " + e)
        print(C.R + "\nResult: CRITICAL ERRORS FOUND — fix them and run again."
              + C.N)
        return 2
    print(C.G + "\nResult: ALL SET. The screen should work right after a reboot "
                "or systemctl restart %s." % UNIT_NAME + C.N)
    return 0


# ---------------------------------------------------------------- main ------
def main():
    ap = argparse.ArgumentParser(
        description="Installer/diagnostic for the KlipperLCD screen firmware (Elegoo Neptune 3 Pro)")
    ap.add_argument("--check-only", action="store_true",
                    help="diagnostics only, change nothing")
    ap.add_argument("--uninstall", action="store_true", help="remove the service")
    ap.add_argument("--project-dir", default=None, help="KlipperLCD directory (default: the script's directory)")
    ap.add_argument("--user", default=None, help="system user for the service (default: auto)")
    ap.add_argument("--port", default=None, help="display serial port, e.g. /dev/ttyUSB0")
    ap.add_argument("--sock", default=None, help="path to klippy.sock")
    ap.add_argument("--url", default=None, help="Moonraker address for main.py (e.g. 127.0.0.1)")
    ap.add_argument("--ip", default=None,
                    help="your IP to replace the author's addresses in the files (e.g. 192.168.1.50); "
                         "detected automatically by default, replacement is simply skipped "
                         "on failure")
    ap.add_argument("--no-start", action="store_true", help="do not restart the service after installation")
    ap.add_argument("--wait", type=int, default=120, help="seconds to wait for the first start (default 120)")
    ap.add_argument("--no-color", action="store_true", help="disable colored output")
    args = ap.parse_args()

    C.setup(sys.stdout.isatty() and not args.no_color and not os.environ.get("NO_COLOR"))
    print(C.B + "KlipperLCD installer — getting the Elegoo Neptune screen ready" + C.N)

    if args.uninstall:
        do_uninstall(args)
        return 0

    if not args.check_only:
        ensure_root_or_reexec()

    state = {}
    total = 9 if args.check_only else 10
    step_environment(args, state, 1, total)
    step_project(args, state, 2, total)
    step_user(args, state, 3, total)
    step_ip_addresses(args, state, 4, total)
    step_python_deps(args, state, 5, total)
    step_lib_col_pic(args, state, 6, total)
    step_serial(args, state, 7, total)
    step_services_network(args, state, 8, total)

    if args.check_only:
        step_service(args, state, 9, total)
    else:
        step_service(args, state, 9, total)
        step_final_test(args, state, 10, total)

    return summary(args, state)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted by user")
        sys.exit(130)
