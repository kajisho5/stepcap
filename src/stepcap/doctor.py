"""`stepcap doctor`: check that recording can work on this machine.

``collect_probes()`` talks to the OS (not unit tested); ``evaluate()`` turns
the probe results into checks with fix instructions and is pure, so the
logic for every OS is tested on any OS.
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import shutil
import sys
import threading
from dataclasses import asdict, dataclass
from typing import Any

from stepcap import __version__

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"


@dataclass
class Check:
    id: str
    status: str
    label: str
    detail: str = ""
    fix: str = ""


# ------------------------------------------------------------------ probes (OS-dependent)
def _dep_version(module: str) -> tuple[str | None, str | None]:
    try:
        mod = __import__(module)
    except Exception as exc:  # ImportError, or pynput's backend error
        return None, f"{type(exc).__name__}: {exc}".splitlines()[0]
    try:
        from importlib.metadata import version

        return version({"PIL": "pillow"}.get(module, module)), None
    except Exception:  # frozen binaries (PyInstaller) may ship without dist-info
        return str(getattr(mod, "__version__", "bundled")), None


def probe_screenshot() -> dict[str, Any]:
    try:
        from stepcap.capture.screenshot import ScreenGrabber

        g = ScreenGrabber("active")
        try:
            m = g.monitors[0]
            img, _ = g.grab(m.left + 1, m.top + 1)
            return {
                "ok": True,
                "monitors": [mm.to_dict() for mm in g.monitors],
                "image_size": [img.width, img.height],
            }
        finally:
            g.close()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}".splitlines()[0]}


def probe_hooks(timeout: float = 3.0) -> dict[str, Any]:
    """Try to start pynput mouse + keyboard listeners, then stop them."""
    result: dict[str, Any] = {"ok": False, "trusted": None, "error": None}
    try:
        from pynput import keyboard, mouse
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}".splitlines()[0]
        return result

    listeners = []
    try:
        listeners = [mouse.Listener(), keyboard.Listener()]
        for lst in listeners:
            lst.start()
        done = threading.Event()

        def wait_all() -> None:
            for lst in listeners:
                lst.wait()
            done.set()

        threading.Thread(target=wait_all, daemon=True).start()
        if not done.wait(timeout):
            result["error"] = "listeners did not become ready in time"
            return result
        alive = all(lst.is_alive() for lst in listeners)
        trusted = [getattr(lst, "IS_TRUSTED", None) for lst in listeners]
        if any(t is not None for t in trusted):
            result["trusted"] = all(t is not False for t in trusted)
        result["ok"] = alive and result["trusted"] is not False
        if not alive:
            result["error"] = "listener thread exited immediately"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}".splitlines()[0]
    finally:
        for lst in listeners:
            with contextlib.suppress(Exception):
                lst.stop()
    return result


def _mac_permissions() -> dict[str, Any]:
    import ctypes

    res: dict[str, Any] = {
        "accessibility": None,
        "screen_recording": None,
        "input_monitoring": None,
    }
    # Each probe is optional: an API missing on older macOS leaves the value None
    # ("could not be determined"), which evaluate() reports as a warning.
    with contextlib.suppress(Exception):
        app_services = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        app_services.AXIsProcessTrusted.restype = ctypes.c_bool
        res["accessibility"] = bool(app_services.AXIsProcessTrusted())
    with contextlib.suppress(Exception):
        cg = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
        )
        cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        res["screen_recording"] = bool(cg.CGPreflightScreenCaptureAccess())
    with contextlib.suppress(Exception):
        iokit = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/IOKit.framework/IOKit")
        iokit.IOHIDCheckAccess.restype = ctypes.c_uint32
        iokit.IOHIDCheckAccess.argtypes = [ctypes.c_uint32]
        # kIOHIDRequestTypeListenEvent = 1 ; result 0 granted, 1 denied, 2 unknown
        res["input_monitoring"] = {0: True, 1: False}.get(iokit.IOHIDCheckAccess(1))
    return res


def _windows_admin() -> bool | None:
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return None


def collect_probes(include_hooks: bool = True) -> dict[str, Any]:
    from stepcap.capture import window

    p: dict[str, Any] = {
        "platform": sys.platform,
        "os": platform.platform(),
        "python": platform.python_version(),
        "stepcap": __version__,
        "executable": sys.executable,
        "deps": {},
        "env": {
            "DISPLAY": os.environ.get("DISPLAY"),
            "WAYLAND_DISPLAY": os.environ.get("WAYLAND_DISPLAY"),
            "XDG_SESSION_TYPE": os.environ.get("XDG_SESSION_TYPE"),
        },
        "xdotool": shutil.which("xdotool"),
    }
    for mod in ("PIL", "mss", "pynput"):
        ver, err = _dep_version(mod)
        p["deps"][mod] = {"version": ver, "error": err}
    p["screenshot"] = probe_screenshot()
    if include_hooks:
        p["hooks"] = probe_hooks()
    if sys.platform == "darwin":
        p["mac"] = _mac_permissions()
    if sys.platform == "win32":
        p["windows"] = {"admin": _windows_admin()}
    info = window.get_active_window()
    p["window"] = {"backend": window.backend_name(), "title": info.title, "app": info.app}
    from stepcap.capture import clipboard

    p["clipboard"] = clipboard.backend()
    from stepcap.capture import element

    p["element"] = element.backend()
    from stepcap import voice
    from stepcap.build import ocr

    p["voice"] = voice.probe()
    p["ocr"] = ocr.backend()
    from stepcap import video

    found = video.locate()
    p["video"] = {"root": str(found.root), "version": found.version} if found else None
    from stepcap.build import screen_blur

    cmd = screen_blur.locate()
    p["secrets"] = " ".join(cmd) if cmd else None
    p["secrets_problem"] = screen_blur.engine_problem(cmd) if cmd else None
    return p


# ------------------------------------------------------------------ evaluation (pure)
MAC_ACCESSIBILITY_FIX = (
    "System Settings > Privacy & Security > Accessibility: add and enable the app that runs "
    "stepcap (Terminal, iTerm2, VS Code...). Then quit and reopen that app."
)
MAC_INPUT_FIX = (
    "System Settings > Privacy & Security > Input Monitoring: enable the app that runs stepcap, "
    "then restart it."
)
MAC_SCREEN_FIX = (
    'System Settings > Privacy & Security > Screen & System Audio Recording ("Screen Recording" '
    "on older macOS): enable the app that runs stepcap, then restart it. Without it screenshots "
    "show only the wallpaper and window titles are empty."
)
WAYLAND_FIX = (
    "Wayland sessions are not supported in v0.1 (global input hooks and screen capture are "
    'blocked by design). Log out and pick an "X11" / "Xorg" session on the login screen.'
)
MAC_URL_NOTE = (
    "Safari, Chrome, Edge and Arc are supported; macOS asks once per browser to allow "
    "the app that runs stepcap to control it (Privacy & Security > Automation)"
)
WIN_URL_NOTE = (
    "Chrome and Edge (and Chromium-based Brave, Vivaldi, Opera): the address bar is read "
    "with UI Automation, no permission needed. Firefox is not supported"
)
X11_FIX = "Run stepcap inside a graphical X11 session (DISPLAY must be set, e.g. DISPLAY=:0)."
SESSION_FIX = "Run stepcap in an interactive desktop session (not a service or SSH session)."
WIN_ADMIN_NOTE = (
    'Windows blocks input hooks from a normal process while an elevated ("Run as '
    'administrator") window is in front. To document admin tools, run stepcap from an '
    "elevated terminal too."
)


def is_wayland(env: dict[str, str | None]) -> bool:
    return (env.get("XDG_SESSION_TYPE") or "").lower() == "wayland" or bool(
        env.get("WAYLAND_DISPLAY")
    )


def evaluate(p: dict[str, Any]) -> list[Check]:
    checks: list[Check] = []
    plat = p.get("platform", sys.platform)
    checks.append(
        Check("stepcap", INFO, "stepcap", f"{p.get('stepcap')} on Python {p.get('python')}", "")
    )
    checks.append(Check("os", INFO, "Operating system", str(p.get("os", plat))))

    py = tuple(int(x) for x in str(p.get("python", "3.11")).split(".")[:2])
    if py < (3, 11):
        checks.append(
            Check(
                "python",
                FAIL,
                "Python version",
                str(p.get("python")),
                "Install Python 3.11 or newer.",
            )
        )

    for mod, label in (("PIL", "Pillow"), ("mss", "mss"), ("pynput", "pynput")):
        d = p.get("deps", {}).get(mod, {})
        if d.get("version"):
            checks.append(Check(f"dep-{mod}", OK, f"{label} installed", d["version"]))
        else:
            err = d.get("error") or "not importable"
            fix = f"pip install --upgrade {label.lower()}"
            if mod == "pynput" and plat.startswith("linux") and "display" in err.lower():
                fix = X11_FIX
            checks.append(Check(f"dep-{mod}", FAIL, f"{label} importable", err, fix))

    env = p.get("env", {})
    if plat.startswith("linux"):
        if is_wayland(env):
            checks.append(
                Check("display", FAIL, "Display server", "Wayland session detected", WAYLAND_FIX)
            )
        elif not env.get("DISPLAY"):
            checks.append(Check("display", FAIL, "Display server", "DISPLAY is not set", X11_FIX))
        else:
            checks.append(Check("display", OK, "Display server", f"X11 (DISPLAY={env['DISPLAY']})"))

    mac = p.get("mac") or {}
    if plat == "darwin":
        for key, label, fix in (
            ("accessibility", "Accessibility permission", MAC_ACCESSIBILITY_FIX),
            ("input_monitoring", "Input Monitoring permission", MAC_INPUT_FIX),
            ("screen_recording", "Screen Recording permission", MAC_SCREEN_FIX),
        ):
            val = mac.get(key)
            if val is True:
                checks.append(Check(f"mac-{key}", OK, label, "granted"))
            elif val is False:
                sev = WARN if key == "input_monitoring" and mac.get("accessibility") else FAIL
                checks.append(Check(f"mac-{key}", sev, label, "not granted", fix))
            else:
                checks.append(Check(f"mac-{key}", WARN, label, "could not be determined", fix))

    shot = p.get("screenshot") or {}
    if shot.get("ok"):
        mons = shot.get("monitors") or []
        detail = f"{len(mons)} monitor(s): " + ", ".join(
            f"#{m['index']} {m['width']}x{m['height']}@({m['left']},{m['top']})" for m in mons
        )
        checks.append(Check("screenshot", OK, "Screen capture", detail))
    else:
        if plat == "darwin":
            fix = MAC_SCREEN_FIX
        elif plat.startswith("linux"):
            fix = WAYLAND_FIX if is_wayland(env) else X11_FIX
        else:
            fix = SESSION_FIX
        checks.append(Check("screenshot", FAIL, "Screen capture", shot.get("error", "failed"), fix))

    hooks = p.get("hooks")
    if hooks is not None:
        if hooks.get("ok"):
            checks.append(Check("hooks", OK, "Global mouse/keyboard hooks", "listeners started"))
        else:
            err = hooks.get("error") or ""
            if hooks.get("trusted") is False:
                err = err or "process is not trusted for input monitoring"
            if plat == "darwin":
                fix = MAC_ACCESSIBILITY_FIX
            elif plat.startswith("linux"):
                fix = WAYLAND_FIX if is_wayland(env) else X11_FIX
            else:
                fix = SESSION_FIX
            checks.append(Check("hooks", FAIL, "Global mouse/keyboard hooks", err or "failed", fix))

    if plat == "win32":
        admin = (p.get("windows") or {}).get("admin")
        checks.append(
            Check(
                "win-admin",
                INFO,
                "Elevation",
                "running as administrator" if admin else "not elevated",
                "" if admin else WIN_ADMIN_NOTE,
            )
        )

    win = p.get("window") or {}
    if win.get("title") or win.get("app"):
        checks.append(
            Check(
                "window",
                OK,
                "Foreground window name",
                f"{win.get('app') or '?'} - {win.get('title') or '(no title)'} "
                f"[{win.get('backend')}]",
            )
        )
    else:
        fix = ""
        if plat.startswith("linux") and not p.get("xdotool"):
            fix = "Optional: install xdotool (sudo apt install xdotool) for window names."
        elif plat == "darwin":
            fix = MAC_SCREEN_FIX
        checks.append(
            Check(
                "window",
                WARN,
                "Foreground window name",
                f"unavailable [{win.get('backend')}]; steps will be titled without the window name",
                fix,
            )
        )

    if "element" in p:
        backend = p.get("element")
        if backend:
            detail = f"{backend}: steps are titled with the clicked button / field name"
            checks.append(Check("element", OK, "Element names", detail))
        else:
            fix = (
                "pip install comtypes"
                if plat == "win32"
                else "not available on Linux yet; titles use the window name"
            )
            checks.append(Check("element", INFO, "Element names", "unavailable", fix))
    if plat == "darwin":
        checks.append(Check("urls", INFO, "Browser URLs (--record-urls)", MAC_URL_NOTE, ""))
    elif plat == "win32":
        checks.append(Check("urls", INFO, "Browser URLs (--record-urls)", WIN_URL_NOTE, ""))
    clip = p.get("clipboard")
    if clip:
        checks.append(Check("clipboard", OK, "Clipboard reader (--record-clipboard)", clip))
    elif "clipboard" in p:
        checks.append(
            Check(
                "clipboard",
                INFO,
                "Clipboard reader (--record-clipboard)",
                "none found; only needed with --record-clipboard",
                "sudo apt install xclip (or xsel)",
            )
        )
    if "ocr" in p:
        label = "Names from screenshot text (build OCR)"
        if p["ocr"]:
            checks.append(Check("ocr", OK, label, p["ocr"]))
        else:
            fix = "sudo apt install tesseract-ocr (tesseract-ocr-jpn for Japanese)"
            if plat != "linux" and not plat.startswith("linux"):
                fix = "reinstall stepcap (pip install -U stepcap) to get the OCR bindings"
            checks.append(Check("ocr", INFO, label, "unavailable; steps keep window names", fix))
    if "video" in p:
        label = "How-to video (stepcap video)"
        if p["video"]:
            v = p["video"]
            checks.append(Check("video", OK, label, f"ffmpeg-skill {v['version']} at {v['root']}"))
        else:
            from stepcap.video import REPO_URL

            fix = f"clone {REPO_URL} and set STEPCAP_FFMPEG_SKILL_DIR (FFmpeg 6.1+ on PATH)"
            checks.append(
                Check("video", INFO, label, "ffmpeg-skill not found; only needed for video", fix)
            )
    if "secrets" in p:
        label = "Blur secrets seen on screen (build)"
        if p["secrets"] and p.get("secrets_problem"):
            checks.append(
                Check(
                    "secrets",
                    INFO,
                    label,
                    f"detection-skill: {p['secrets']}, but {p['secrets_problem']}; "
                    "screenshots are not checked (blur by hand)",
                    f"install tesseract with English data, then run: {p['secrets']} doctor",
                )
            )
        elif p["secrets"]:
            checks.append(Check("secrets", OK, label, f"detection-skill: {p['secrets']}"))
        else:
            from stepcap.build.screen_blur import ENV_COMMAND, REPO_URL

            fix = f"pip install git+{REPO_URL} (and tesseract), or set {ENV_COMMAND}"
            checks.append(
                Check(
                    "secrets",
                    INFO,
                    label,
                    "detection-skill not found; screenshots are not checked (blur by hand)",
                    fix,
                )
            )
    v = p.get("voice")
    if isinstance(v, dict):
        label = "Voice notes (--voice)"
        if v.get("missing"):
            from stepcap.voice import install_hint

            detail = f"not installed ({', '.join(v['missing'])}); only needed with --voice"
            fix = install_hint()
            if "sounddevice" in v["missing"] and plat.startswith("linux"):
                fix += "; on Linux also: sudo apt install libportaudio2"
            checks.append(Check("voice", INFO, label, detail, fix))
        elif v.get("microphone"):
            checks.append(Check("voice", OK, label, f"microphone: {v['microphone']}"))
        else:
            err = v.get("microphone_error", "no input device")
            fix = "Connect or enable a microphone"
            if plat == "darwin":
                fix += " and allow it in System Settings > Privacy & Security > Microphone"
            checks.append(Check("voice", WARN, label, err, fix))
    return checks


def exit_code(checks: list[Check]) -> int:
    return 1 if any(c.status == FAIL for c in checks) else 0


def blocking_problems(checks: list[Check]) -> list[Check]:
    return [c for c in checks if c.status == FAIL]


_SYMBOL = {OK: "[ok]  ", WARN: "[warn]", FAIL: "[FAIL]", INFO: "[info]"}


def format_text(checks: list[Check]) -> str:
    lines = []
    for c in checks:
        lines.append(f"{_SYMBOL[c.status]} {c.label}: {c.detail}".rstrip(": "))
        if c.fix and c.status != OK:
            lines.append(f"         -> {c.fix}")
    fails = blocking_problems(checks)
    lines.append("")
    if fails:
        lines.append(
            f"{len(fails)} problem(s) block recording. Fix them and run `stepcap doctor` "
            "again. See docs/permissions.md."
        )
    else:
        lines.append("Ready to record: stepcap record")
    return "\n".join(lines)


def run(as_json: bool = False) -> int:
    probes = collect_probes()
    checks = evaluate(probes)
    if as_json:
        print(
            json.dumps(
                {
                    "ok": exit_code(checks) == 0,
                    "checks": [asdict(c) for c in checks],
                    "probes": probes,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(format_text(checks))
    return exit_code(checks)
