#!/usr/bin/env python3
"""Argos backend.

The QML widget calls this script for everything that is not UI:

    duxai.py ask       send a message to Claude (streams JSON lines on stdout)
    duxai.py list      list saved chats + how much disk space they use
    duxai.py load ID   print one saved chat
    duxai.py delete ID delete one chat (or "all")
    duxai.py capture   let the user select a screen region, print the image path
    duxai.py selection print the text currently highlighted anywhere on screen
    duxai.py screen    screenshot of the whole monitor (for lecture questions)
    duxai.py listen    lecture mode: transcribe the lecture audio (see lecture.py)

Claude is reached through the Claude Code CLI (`claude -p`), so it runs on your
Pro/Max subscription login. No API key needed.

Every line this script prints is one JSON object, so QML can parse it easily.
Only the Python standard library is required (Pillow is optional and only used
to shrink big screenshots).
"""

import argparse
import base64
import hashlib
import math
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from fractions import Fraction
from pathlib import Path

# ---------------------------------------------------------------- paths ----

IS_WINDOWS = os.name == "nt"
if IS_WINDOWS:   # C:\Users\<you>\.dux-ai
    # Not in AppData: Python from the Microsoft Store secretly redirects what it
    # writes there to a private folder that Claude Code can't see.
    DATA_DIR = Path.home() / ".dux-ai"
else:            # ~/.local/share/dux-ai
    DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "dux-ai"
CHATS_DIR = DATA_DIR / "chats"      # one JSON file per chat
IMAGES_DIR = DATA_DIR / "images"    # screenshots that were attached to chats
WORK_DIR = DATA_DIR / "workdir"     # empty folder claude runs in (no CLAUDE.md, no git)
LECTURE_DIR = DATA_DIR / "lecture"  # lecture mode: transcript of the last minutes (see lecture.py)
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))

# Short system prompt. It replaces Claude Code's large coding-agent prompt,
# which is the single biggest token saving in this project.
SYSTEM_PROMPT = (
    "You are Claude, an assistant that lives in the user's desktop top bar "
    "(Linux, niri + DankMaterialShell). Be concise and direct: answer first, "
    "then add detail only if it helps. Use short Markdown (lists, code blocks) "
    "when useful. When the user attaches a screenshot, answer about what they "
    "selected. A message may start with [Active window: ...]: that is the app "
    "the user was looking at; 'this file/folder/page' usually refers to it."
)

# Agent mode keeps Claude Code's own (tool-using) system prompt and adds this.
AGENT_PROMPT = (
    "You are running inside Argos, a desktop assistant app in the user's top bar "
    "(Linux, niri + DankMaterialShell), with access to their computer. Keep "
    "replies short. A message may start with [Active window: app - title]: "
    "'this folder/file/page' usually refers to that window (e.g. a Dolphin title "
    "is the folder path). Every change you make is shown to the user for "
    "approval; if they deny something, don't try to work around it."
)

# Added when the screen viewer is on (both modes).
SCREEN_PROMPT = (
    "You can look at the user's screen with the view_screen tool (active window, "
    "or full=true for the whole monitor). Use it only when the user refers to "
    "something on their screen that they didn't attach and the window title "
    "isn't enough. Don't mention the tool, just answer."
)
# Added when the user picked a fixed monitor for the screen viewer.
MONITOR_PROMPT = ("view_screen always shows the whole monitor the user picked for you (which may not be "
                  "the one with the active window).")
SCREEN_TOOL = "mcp__duxai__view_screen"

# Lecture mode: put before the question, after the transcript.
LECTURE_NOTE = ("Above is what was said in the last {minutes} min of the lecture I'm following (automatic "
                "speech-to-text on my PC, so some words may be wrong: go by the meaning). {shot} "
                "Answer in the language of the lecture.")
LECTURE_SHOT = "The screenshot is my screen right now, probably the slides."
LECTURE_DEFAULT = ("Explain what was just covered, like a good tutor: the main idea first, then the reasoning "
                   "step by step (with the formulas, if any). Point out what is easy to misunderstand.")

# Always blocked in agent mode, whatever the user clicks.
ALWAYS_DENY = ["Bash(sudo *)", "Bash(rm -rf *)", "Bash(rm -fr *)",
               "Read(~/.ssh/**)", "Edit(~/.ssh/**)", "Read(~/.gnupg/**)", "Edit(~/.gnupg/**)"]

# Flags that cut tokens/startup work. Each one is only passed if the installed
# `claude` version supports it (checked once via `claude --help`).
# Selected text longer than this is cut off (a whole page is ~3000 tokens).
MAX_QUOTE_CHARS = 20000

LEAN_FLAGS = ["--strict-mcp-config", "--disable-slash-commands", "--safe-mode"]


# Extra options for every subprocess: always UTF-8 (Windows would default to
# an old code page) and, on Windows, no black console window popping up.
SP = {"encoding": "utf-8", "errors": "replace"}
if IS_WINDOWS:
    SP["creationflags"] = 0x08000000   # CREATE_NO_WINDOW


def emit(**obj):
    """Print one JSON line and flush so QML receives it immediately."""
    print(json.dumps(obj), flush=True)


def now():
    return int(time.time())


# ------------------------------------------------------------------ math --
# The chat can't run LaTeX, so formulas in an answer ($...$, $$...$$, \(...\),
# \[...\]) are drawn as small vector images (with the pure-Python package
# ziamath, STIX math font) in the chat's text colour and size, and shown in
# place of the code. The answer itself keeps the LaTeX (copy button, history).


_FENCE = re.compile(r"```.*?(?:```|$)|`[^`\n]*`", re.S)
_MATH = re.compile(
    r"\$\$(?P<d1>.+?)\$\$"                              # $$ display $$
    r"|\\\[(?P<d2>.+?)\\\]"                             # \[ display \]
    r"|\\\((?P<i2>.+?)\\\)"                             # \( inline \)
    r"|(?<![\\$\w])\$(?P<i1>[^\s$](?:[^$\n]*?[^\s$\\])?)\$(?!\d)",   # $inline$ (not "$5 and $10")
    re.S)


def split_math(text):
    """[("text", str) | ("math", latex, display)] pieces; code is left alone."""
    pieces, pos = [], 0
    # Look for formulas with code blanked out (same length, so positions match).
    masked = _FENCE.sub(lambda m: "\0" * len(m.group(0)), text)
    for m in _MATH.finditer(masked):
        if "\0" in m.group(0):
            continue
        if m.start() > pos:
            pieces.append(("text", text[pos:m.start()]))
        latex = next(g for g in m.groups() if g is not None).strip()
        pieces.append(("math", latex, bool(m.group("d1") or m.group("d2")), text[m.start():m.end()]))
        pos = m.end()
    if pos < len(text):
        pieces.append(("text", text[pos:]))
    return pieces


MATH_VERSION = 6    # bump when formulas are drawn differently: old drawings are then deleted


def write_file_safely(path, data):
    """Write bytes so nobody ever reads a half-written file: write a temporary
    file next to it, then swap it in. Skipped if the file already has exactly
    this content (Windows keeps reading icons/images while they're replaced).
    Returns False if the swap failed (e.g. Windows had the old file open)."""
    path = Path(path)
    try:
        if path.read_bytes() == data:
            return True
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    try:
        os.replace(tmp, path)
        return True
    except OSError:
        tmp.unlink(missing_ok=True)
        return False


_SVG_SIZE = re.compile(r'width="(\d+)" height="(\d+)"')


def _cached_svg_size(path):
    """(width, height) of a finished formula drawing, or None if it's missing
    or broken (e.g. left half-written by an older version)."""
    try:
        svg = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    size = _SVG_SIZE.search(svg)
    return size.groups() if size and svg.rstrip().endswith("</svg>") else None


def _maybe_math(text):
    return "$" in text or "\\(" in text or "\\[" in text


def render_math(text, style):
    """The answer as pieces for the chat: {"t": text} or a formula {"m": latex,
    "raw": formula as written, "display": bool, "src": SVG file, "w", "h": size
    in screen-independent px}. None if there's no math or it can't be drawn
    (the text then shows as is). style = "COLOR,FONT_PX,X_HEIGHT_PX,SCALE",
    where SCALE is the scaling of the screen the chat is on (1.25 at 125%)."""
    if not style or not _maybe_math(text):
        return None
    pieces = split_math(text)
    if not any(p[0] == "math" for p in pieces):
        return None
    try:
        import ziamath
        color, size, xheight, scale = style.split(",")
        size, xheight, scale = float(size), float(xheight), min(max(float(scale), 1.0), 4.0)
    except (ImportError, ValueError):
        return None
    ziamath.config.svg2 = False        # plain SVG 1.1: Qt can't draw <symbol>/<use>
    folder = DATA_DIR / f"math-v{MATH_VERSION}"     # drawings are reused (history, streaming)
    if not folder.exists():
        for old in [DATA_DIR / "math", *DATA_DIR.glob("math-v*")]:     # drawn by an older version
            shutil.rmtree(old, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
    out = []
    for piece in pieces:
        if piece[0] == "text":
            out.append({"t": piece[1]})
            continue
        _, latex, display, raw = piece
        path = folder / (hashlib.sha1(f"{latex}|{display}|{style}".encode()).hexdigest()[:16] + ".svg")
        try:
            size_px = _cached_svg_size(path)
            if size_px is None:
                svg = _draw_math(ziamath, latex, display, color, size, xheight, scale)
                write_file_safely(path, svg.encode("utf-8"))
                size_px = _SVG_SIZE.search(svg).groups()
                if _cached_svg_size(path) is None:    # couldn't be saved: leave it as code
                    raise OSError("formula image not saved")
            # The file's size is in screen pixels; the chat wants it unscaled.
            pw, ph = size_px
            out.append({"m": latex, "raw": raw, "display": display, "src": path.as_uri(),
                        "w": round(int(pw) / scale), "h": round(int(ph) / scale)})
        except Exception:  # noqa: BLE001 - a formula ziamath can't draw stays as code
            out.append({"t": raw})
    return out


def count_math(text):
    """How many complete formulas the text has (cheap; for streaming)."""
    return sum(1 for p in split_math(text) if p[0] == "math") if _maybe_math(text) else 0


def _draw_math(ziamath, latex, display, color, size, xheight, scale):
    """SVG of one formula, sized so the chat can show it pixel for pixel.

    Qt rounds an image in rich text to whole px, so the size must be whole px
    *and* whole screen pixels (at 125%: a multiple of 4 px = 5 screen pixels).
    Anything else gets stretched by a fraction of a pixel, which blurs it."""
    m = ziamath.Latex(latex, size=size * 1.08, color=color, inline=not display)
    svg = m.svg()
    w, h = m.getsize()
    descent = -m.getyofst()
    # The chat centres an image at half the x-height above the text's baseline:
    # pad it so the formula's own baseline lands on the text's baseline.
    diff = xheight - (h - descent) + descent
    top, bottom = (diff, 0.0) if diff > 0 else (0.0, -diff)
    vb = re.search(r'viewBox="([-\d.]+) ([-\d.]+) ([-\d.]+) ([-\d.]+)"', svg)
    x0, y0, vw, vh = map(float, vb.groups())     # ziamath adds a 1 px margin all round
    # Round the size up, padding evenly on both sides (keeps it lined up).
    step = Fraction(scale).limit_denominator(8).denominator
    step = step if step <= 5 else 1            # odd scalings (1.1...): whole px is the best we can do
    W, H = (math.ceil(v / step - 1e-6) * step for v in (vw, vh + top + bottom))
    left, top = (W - vw) / 2, top + (H - vh - top - bottom) / 2
    svg = svg.replace(vb.group(0), f'viewBox="{x0 - left:.3f} {y0 - top:.3f} {W} {H}"', 1)
    svg = re.sub(r'width="[\d.]+" height="[\d.]+"', f'width="{round(W * scale)}" height="{round(H * scale)}"', svg, count=1)
    # A hair of outline: the math font is thin, and next to (hinted) UI text it
    # looks grey and soft without it.
    outline = size * 0.017
    svg = _snap_bars(svg, y0 - top, scale, outline)
    svg = re.sub(r"(<svg [^>]*>)", lambda g: g.group(1) + f'<g stroke="{color}" stroke-width="{outline:.3f}" '
                 'stroke-linejoin="round">', svg, count=1)
    return svg[:svg.rindex("</svg>")] + "</g></svg>"


def _snap_bars(svg, top, scale, outline):
    """Put the horizontal bars (fraction lines, root tops, minus and equals
    signs) on whole screen pixels, like hinted text does. Otherwise a 1.4 px
    line lands across two pixel rows and shows as a grey smear. top is the
    image's top edge in SVG units (= px)."""
    def bar(y1, y2):
        """A bar's top and bottom, snapped (as thick as it looks with the outline)."""
        rows = max(1, round((y2 - y1 + outline) * scale))
        first = round(((y1 + y2) / 2 - top) * scale - rows / 2)
        return top + first / scale, top + (first + rows) / scale

    def rect(g):
        y1, y2 = bar(float(g["y"]), float(g["y"]) + float(g["h"]))
        return f'<rect x="{g["x"]}" y="{y1:.4f}" width="{g["w"]}" height="{y2 - y1:.4f}" stroke="none"'

    def path(g):
        """Paths that are only plain rectangles ("-", "="); others stay as they are."""
        out = []
        for sub in re.findall(r"M[^M]*", g[1]):
            nums = [float(n) for n in re.findall(r"-?[\d.]+", sub)]
            pts = list(zip(nums[::2], nums[1::2]))
            ys = sorted({y for _, y in pts})
            if re.sub(r"[-\d.\s]", "", sub).rstrip("Z") not in ("MLLL", "MLLLL") or len({x for x, _ in pts}) != 2 or len(ys) != 2:
                return g[0]
            y1, y2 = bar(*ys)
            out.append(" ".join(f"{'L' if i else 'M'} {x} {y1 if y == ys[0] else y2:.4f}" for i, (x, y) in enumerate(pts)) + " Z")
        return f'<path d="{" ".join(out)}" stroke="none"'

    svg = re.sub(r'<rect x="(?P<x>[-\d.]+)" y="(?P<y>[-\d.]+)" width="(?P<w>[\d.]+)" height="(?P<h>[\d.]+)"', rect, svg)
    return re.sub(r'<path d="([^"]*)"', path, svg)


# --------------------------------------------------------- usage limits --
# Claude Code reports how much of your subscription limits you've used with
# every answer (a "rate_limit_event"). Argos keeps the last numbers in
# limits.json so they're there when the chat opens.

def parse_limits(info):
    """{"five_hour": {"pct": 23.5, "resets_at": epoch_s}, "seven_day": {...}} from rate_limit_info."""
    def window(util, resets):
        if util is None:
            return None
        util = float(util)
        pct = util * 100 if util <= 1 else util          # Claude Code sends 0-1
        resets = int(resets or 0)
        if resets > 10**12:                              # milliseconds -> seconds
            resets //= 1000
        return {"pct": round(min(pct, 100), 1), "resets_at": resets}

    limits = {}
    for key, w in (info.get("unifiedWindows") or {}).items():
        if key in ("five_hour", "seven_day") and isinstance(w, dict):
            win = window(w.get("utilization"), w.get("resetsAt"))
            if win:
                limits[key] = win
    # Older Claude Code: one window per event, utilization only near the limit.
    kind = info.get("rateLimitType")
    if kind in ("five_hour", "seven_day") and kind not in limits:
        win = window(info.get("utilization"), info.get("resetsAt"))
        if win:
            limits[kind] = win
    return limits


def save_limits(limits):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / "limits.json"
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    old.update(limits)
    path.write_text(json.dumps(old), encoding="utf-8")


def current_limits():
    """Saved limits, without windows that have reset since."""
    try:
        saved = json.loads((DATA_DIR / "limits.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in saved.items() if isinstance(v, dict) and v.get("resets_at", 0) > now()}


def cmd_limits(_args):
    emit(type="limits", limits=current_limits())
    return 0


# --------------------------------------------------------------- chats -----

def chat_path(chat_id):
    # Chat ids are generated by us (hex), but never trust input with paths.
    safe = "".join(c for c in chat_id if c.isalnum() or c in "-_")
    return CHATS_DIR / f"{safe}.json"


def load_chat(chat_id):
    try:
        return json.loads(chat_path(chat_id).read_text())
    except (OSError, ValueError):
        return None


def save_chat(chat):
    CHATS_DIR.mkdir(parents=True, exist_ok=True)
    path = chat_path(chat["id"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(chat, indent=1))
    tmp.replace(path)  # atomic: never leaves a half-written chat


def new_chat(model, effort):
    return {
        "id": uuid.uuid4().hex[:12],
        "title": "New chat",
        "created": now(),
        "updated": now(),
        "model": model,
        "effort": effort,
        "session_id": None,   # Claude Code session, used with --resume
        "cost_usd": 0.0,
        "messages": [],
    }


def token_stats(chat):
    """Token counts for the chat window's usage label.

    total   = everything sent + received over all turns (cached input included,
              since every follow-up re-reads the conversation)
    context = size of the conversation at the last turn
    last    = what the last answer cost: input, of which cached, and output
    """
    total, last = 0, None
    for msg in chat.get("messages", []):
        u = msg.get("usage")
        if not u:
            continue
        inp = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens",
                                           "cache_creation_input_tokens"))
        out = u.get("output_tokens") or 0
        total += inp + out
        last = {"input": inp, "cached": u.get("cache_read_input_tokens") or 0, "output": out}
    return {"total": total, "context": (last["input"] + last["output"]) if last else 0, "last": last}


def make_title(text):
    """Title = start of the first message (free: no extra API call)."""
    text = " ".join(text.split())
    return (text[:48] + "…") if len(text) > 48 else (text or "Screenshot")


def transcript_paths(session_id):
    """Claude Code's own transcript files for a session (for size + delete)."""
    if not session_id:
        return []
    projects = CLAUDE_DIR / "projects"
    return list(projects.glob(f"*/{session_id}.jsonl")) + list(projects.glob(f"*/{session_id}"))


def path_size(path):
    if path.is_file():
        return path.stat().st_size
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def all_chats():
    chats = []
    for file in CHATS_DIR.glob("*.json"):
        try:
            chats.append(json.loads(file.read_text()))
        except (OSError, ValueError):
            continue
    chats.sort(key=lambda c: c.get("updated", 0), reverse=True)
    return chats


def storage_bytes(chats):
    total = path_size(CHATS_DIR) if CHATS_DIR.exists() else 0
    total += path_size(IMAGES_DIR) if IMAGES_DIR.exists() else 0
    for chat in chats:
        for p in transcript_paths(chat.get("session_id")):
            total += path_size(p)
    return total


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def delete_chat(chat):
    for msg in chat.get("messages", []):
        img = msg.get("image")
        if img and Path(img).parent == IMAGES_DIR:
            Path(img).unlink(missing_ok=True)
    for p in transcript_paths(chat.get("session_id")):
        shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
    chat_path(chat["id"]).unlink(missing_ok=True)


# --------------------------------------------------------------- claude ----

def find_claude():
    native = Path.home() / ".local/bin/claude.exe"
    if IS_WINDOWS and native.exists():
        return str(native)   # the native installer; preferred over an npm "claude.cmd"
    found = shutil.which("claude")
    if found:
        return found
    for guess in (Path.home() / ".local/bin/claude", Path.home() / ".claude/local/claude",
                  Path.home() / ".local/bin/claude.exe"):
        if guess.exists():
            return str(guess)
    return None


def supported_flags(claude):
    """Which optional flags this claude version has. Cached per binary version."""
    cache = DATA_DIR / "claude-flags.json"
    key = f"{claude}:{os.stat(claude).st_mtime}"
    try:
        data = json.loads(cache.read_text())
        if data.get("key") == key:
            return set(data["flags"])
    except (OSError, ValueError, KeyError):
        pass
    try:
        help_text = subprocess.run([claude, "--help"], capture_output=True, text=True, **SP, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        help_text = ""
    flags = [f for f in LEAN_FLAGS + ["--effort", "--tools", "--permission-prompt-tool"] if f in help_text]
    if '"manual"' in help_text:
        flags.append("mode:manual")   # newer name of the "default" permission mode
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"key": key, "flags": flags}))
    return set(flags)


def mcp_config(target_window="", monitor="", own_screens=None):
    """Our own tiny tool server (this script with `mcp`): gives Claude view_screen.

    target_window (Windows): handle of the window the user was looking at, so a
    screenshot shows that window and not the chat window in front of it.
    monitor: the monitor the user picked for the screen viewer (output name
    like "DP-1", or on Windows "@x,y", a point on it); "" = the active one.
    own_screens (DMS): monitors with an Argos window on them (None = unknown),
    so it only steps aside when it is on the monitor being captured.
    """
    server = {"type": "stdio", "command": sys.executable, "args": [str(Path(__file__).resolve()), "mcp"]}
    env = {}
    if target_window:
        env["DUXAI_TARGET_WINDOW"] = str(target_window)
    if monitor:
        env["DUXAI_MONITOR"] = monitor
    if own_screens is not None:
        env["DUXAI_OWN_SCREENS"] = ",".join(own_screens)
    for key in ("DUXAI_APP_PID",               # Windows app: its windows get hidden while screenshotting...
                "DUXAI_HIDDEN_FROM_CAPTURE"):  # ...or left out of the screenshot (Windows 10 2004+)
        if os.environ.get(key):
            env[key] = os.environ[key]
    if env:
        server["env"] = env
    return json.dumps({"mcpServers": {"duxai": server}})


def lean_env(screen):
    """Environment for normal chat. --safe-mode would also block our own tool
    server, so with the screen viewer on we keep CLAUDE.md/memory out this way."""
    env = dict(os.environ)
    if screen:
        env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


def screen_prompt(screen, monitor=""):
    if not screen:
        return ""
    return "\n\n" + SCREEN_PROMPT + ("\n\n" + MONITOR_PROMPT if monitor else "")


def build_command(claude, flags, model, effort, session_id, web, extra_prompt, screen=False, target_window="",
                  monitor="", own_screens=None):
    system = SYSTEM_PROMPT + screen_prompt(screen, monitor)
    system += ("\n\n" + extra_prompt.strip() if extra_prompt.strip() else "")
    cmd = [
        claude, "-p",
        "--input-format", "stream-json",      # lets us send images as content blocks
        "--output-format", "stream-json",
        "--verbose", "--include-partial-messages",  # token-by-token streaming
        "--model", model,
        "--system-prompt", system,
    ]
    if "--effort" in flags and effort:
        cmd += ["--effort", effort]
    if "--tools" in flags:
        # No tools = no tool definitions in the prompt (saves tokens).
        # With web search on, only the two web tools are offered.
        cmd += ["--tools", "WebSearch,WebFetch" if web else ""]
    allowed = (["WebSearch", "WebFetch"] if web else []) + ([SCREEN_TOOL] if screen else [])
    if allowed:
        cmd += ["--allowedTools", ",".join(allowed)]
    if screen:
        cmd += ["--mcp-config", mcp_config(target_window, monitor, own_screens)]
    cmd += [f for f in LEAN_FLAGS if f in flags and not (screen and f == "--safe-mode")]
    if session_id:
        cmd += ["--resume", session_id]
    return cmd


def rule_path(folder):
    """Folder from the settings -> path for a permission rule.

    Claude Code rules use ~/x for home-relative and //x for absolute paths.
    """
    folder = folder.strip().rstrip("/")
    if folder.startswith("~/") or folder == "~":
        return folder
    if folder.startswith("/"):
        return "/" + folder
    return "~/" + folder   # "Documents/KUL" -> under home


def split_folders(text):
    return [f for f in (x.strip() for x in (text or "").split(",")) if f]


def permission_rules(level, trusted, ask_dirs, deny_dirs, screen=False):
    """Build the allow/ask/deny rules for agent mode.

    deny  > ask > allow: a denied folder stays denied even if allowed elsewhere.
    level "ask_all"     - every action needs approval, even reading files
          "ask_changes" - reading is free, every change asks (Claude Code default)
          "trusted"     - edits inside the trusted folders are free, rest asks
    """
    allow, ask, deny = [], [], list(ALWAYS_DENY)
    for d in split_folders(deny_dirs):
        deny += [f"Read({rule_path(d)}/**)", f"Edit({rule_path(d)}/**)"]
    for d in split_folders(ask_dirs):
        ask += [f"Edit({rule_path(d)}/**)"]
    if level == "ask_all":
        ask += ["Read", "Glob", "Grep", "Bash", "Edit", "WebFetch", "WebSearch"]
    elif level == "trusted":
        allow += [f"Edit({rule_path(d)}/**)" for d in split_folders(trusted)]
    if screen and level != "ask_all":
        allow.append(SCREEN_TOOL)        # looking at the screen doesn't change anything
    return {"allow": allow, "ask": ask, "deny": deny}


def build_agent_command(claude, flags, model, effort, session_id, extra_prompt, rules, screen=False,
                        target_window="", monitor="", own_screens=None):
    """Agent mode: Claude Code with its normal tools, your settings and MCP
    servers, and every permission question sent to us (shown as buttons)."""
    system = AGENT_PROMPT + screen_prompt(screen, monitor)
    system += ("\n\n" + extra_prompt.strip() if extra_prompt.strip() else "")
    cmd = [
        claude, "-p",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose", "--include-partial-messages",
        "--model", model,
        "--append-system-prompt", system,
        "--permission-prompt-tool", "stdio",   # ask us instead of a terminal prompt
        "--permission-mode", "manual" if "mode:manual" in flags else "default",
        "--settings", json.dumps({"permissions": rules}),
        "--disallowedTools", "AskUserQuestion",
    ]
    if "--effort" in flags and effort:
        cmd += ["--effort", effort]
    if screen:
        cmd += ["--mcp-config", mcp_config(target_window, monitor, own_screens)]
    if session_id:
        cmd += ["--resume", session_id]
    return cmd


def describe_tool(name, inp):
    """Short human description of a tool call, for the chat and the approve card."""
    inp = inp or {}
    home = str(Path.home())
    short = lambda v: str(v).replace(home, "~")
    if name == "Bash":
        return "Run: " + short(inp.get("command", ""))
    if name in ("Edit", "MultiEdit"):
        return "Edit " + short(inp.get("file_path", ""))
    if name == "Write":
        return "Write " + short(inp.get("file_path", ""))
    if name == "Read":
        return "Read " + short(inp.get("file_path", ""))
    if name in ("Glob", "Grep"):
        return f"Search {short(inp.get('path', '') or '.')} for {inp.get('pattern', '')}"
    if name == "WebFetch":
        return "Open " + inp.get("url", "")
    if name == "WebSearch":
        return "Search the web: " + inp.get("query", "")
    if name == "TodoWrite":
        return "Update plan"
    detail = json.dumps(inp)[:120]
    return f"{name} {detail}"


def prepare_image(path, max_side):
    """Return (media_type, base64) for an image, shrunk if it is large.

    Image tokens grow with pixel count (~ width*height/750), so shrinking a
    big screenshot is a cheap way to save tokens. Needs Pillow; without it
    the image is sent as-is (Claude also downsizes very large images itself).
    """
    data = Path(path).read_bytes()
    media = "image/jpeg" if path.lower().endswith((".jpg", ".jpeg")) else "image/png"
    if max_side > 0:
        try:
            from io import BytesIO
            from PIL import Image
            img = Image.open(BytesIO(data))
            if max(img.size) > max_side:
                img.thumbnail((max_side, max_side))
                out = BytesIO()
                img.save(out, format="PNG", optimize=True)
                data, media = out.getvalue(), "image/png"
        except Exception:
            pass
    return media, base64.b64encode(data).decode()


def friendly_error(text):
    low = text.lower()
    if "login" in low or "not logged in" in low or "authentication" in low or "401" in low:
        return "Claude Code is not logged in. Open a terminal, run `claude` once and use /login."
    if "rate" in low and "limit" in low or "usage limit" in low:
        return "Usage limit reached for your plan. Try again later or pick a smaller model."
    return text.strip()[-600:] or "Claude exited without an answer."


def cmd_ask(args):
    claude = find_claude()
    if not claude:
        emit(type="error", message="The `claude` command was not found. Install Claude Code first (see README).")
        return 1

    # Lecture mode: the last minutes of the lecture, as text.
    lecture_text = ""
    if args.lecture:
        import lecture   # lecture.py, next to this file
        emit(type="status", text="Transcribing the lecture…")
        try:
            lecture_text = lecture.recent_text(LECTURE_DIR, args.lecture * 60)
        except lecture.ListenError as exc:
            emit(type="error", message=str(exc))
            return 1
        if not lecture_text:
            emit(type="error", message=f"Nothing was heard in the last {args.lecture} min. Is the lecture's "
                                        "sound playing on this PC (or, with the microphone as source, audible)?")
            return 1

    chat = load_chat(args.chat) if args.chat else None
    if chat is None:
        chat = new_chat(args.model, args.effort)
    emit(type="start", chat=chat["id"])
    if lecture_text:
        emit(type="lecture", minutes=args.lecture, text=lecture_text)

    # A deleted/missing transcript can't be resumed: start a fresh session.
    session_id = chat.get("session_id")
    if session_id and not transcript_paths(session_id):
        session_id = None

    # --- build the user message (optional image + text) ---
    content = []
    image_path = None
    if args.image and Path(args.image).is_file():
        image_path = str(Path(args.image).resolve())
        media, b64 = prepare_image(image_path, args.max_image_side)
        content.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": b64}})
    quote = args.quote.strip()[:MAX_QUOTE_CHARS]
    window = args.window.strip()[:300]
    prompt = args.prompt or ("What is this?" if image_path else "Explain this." if quote else "")
    if lecture_text:
        note = " ".join(LECTURE_NOTE.format(minutes=args.lecture, shot=LECTURE_SHOT if image_path else "").split())
        prompt = (f"<lecture_transcript minutes=\"{args.lecture}\">\n{lecture_text}\n</lecture_transcript>\n\n"
                  f"{note}\n\n{args.prompt or LECTURE_DEFAULT}")
    if quote:
        prompt = f"<selected_text>\n{quote}\n</selected_text>\n\n{prompt}"
    if window:
        prompt = f"[Active window: {window}]\n\n{prompt}"
    content.append({"type": "text", "text": prompt})

    if not chat["messages"]:
        chat["title"] = make_title(args.prompt or quote or (f"Lecture: last {args.lecture} min" if lecture_text
                                                            else "Screenshot"))
    user_message = {"role": "user", "text": args.prompt, "image": image_path,
                    "quote": quote, "window": window, "agent": args.agent, "time": now()}
    if lecture_text:
        user_message["lecture"] = {"minutes": args.lecture, "text": lecture_text}
    chat["messages"].append(user_message)
    chat.update(model=args.model, effort=args.effort, updated=now())
    save_chat(chat)

    # --- run claude ---
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    flags = supported_flags(claude)
    own_screens = None if args.own_screens is None else [n for n in args.own_screens.split(",") if n]
    if args.agent:
        rules = permission_rules(args.perm, args.trusted, args.ask_dirs, args.deny_dirs, args.screen)
        cmd = build_agent_command(claude, flags, args.model, args.effort, session_id, args.extra, rules,
                                  args.screen, args.target_window, args.monitor, own_screens)
        cwd, env = Path.home(), None   # so "~/Downloads" etc. are inside its working folder
    else:
        cmd = build_command(claude, flags, args.model, args.effort, session_id, args.web, args.extra,
                            args.screen, args.target_window, args.monitor, own_screens)
        cwd, env = WORK_DIR, lean_env(args.screen)
    errfile = tempfile.TemporaryFile(mode="w+")
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=errfile, text=True, **SP, bufsize=1)
    write_lock = threading.Lock()

    def send_to_claude(obj):
        with write_lock:
            try:
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, ValueError, OSError):
                pass

    # Messages from the widget arrive on our stdin, one JSON object per line:
    #   {"id": ..., "allow": true/false}   answer to an Allow/Deny card
    #   {"stop": true}                     stop button (used on Windows, which has no SIGTERM)
    def read_widget_messages():
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("stop"):
                on_stop(None, None)
                continue
            try:
                req = pending.pop(msg["id"])
            except KeyError:
                continue
            if msg.get("allow"):
                reply = {"behavior": "allow", "updatedInput": req}
            else:
                reply = {"behavior": "deny", "message": "The user denied this action."}
            send_to_claude({"type": "control_response",
                            "response": {"subtype": "success", "request_id": msg["id"], "response": reply}})

    pending = {}   # request_id -> tool input
    stopped = False

    def on_stop(_sig, _frame):
        # The widget's stop button: stop claude too, keep the partial answer.
        nonlocal stopped
        stopped = True
        if proc.poll() is None:
            if IS_WINDOWS:
                proc.terminate()
            else:
                proc.send_signal(signal.SIGINT)

    threading.Thread(target=read_widget_messages, daemon=True).start()

    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)

    send_to_claude({"type": "user", "message": {"role": "user", "content": content},
                    "parent_tool_use_id": None, "session_id": session_id or ""})

    text, result, thinking_sent, steps = "", None, False, []
    math_count = 0                     # formulas drawn so far while streaming
    try:
        for line in proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind = ev.get("type")
            if kind == "system" and ev.get("subtype") == "init":
                chat["session_id"] = ev.get("session_id") or chat.get("session_id")
            elif kind == "stream_event":
                e = ev.get("event", {})
                if e.get("type") == "content_block_delta":
                    delta = e.get("delta", {})
                    if delta.get("type") == "text_delta":
                        text += delta.get("text", "")
                        emit(type="text", text=delta.get("text", ""))
                        if args.math and count_math(text) != math_count:     # a formula just completed
                            math_count = count_math(text)
                            pieces = render_math(text, args.math)
                            if pieces:
                                emit(type="math", math=pieces)
                    elif delta.get("type") == "thinking_delta" and not thinking_sent:
                        thinking_sent = True
                        emit(type="status", text="Thinking…")
                elif e.get("type") == "content_block_start":
                    block = e.get("content_block", {})
                    if block.get("type") in ("tool_use", "server_tool_use"):
                        name = block.get("name", "")
                        emit(type="status", text="Looking at your screen…" if name == SCREEN_TOOL
                             else "Searching the web…" if name.startswith("Web") or block.get("type") == "server_tool_use"
                             else "Working…")
                    elif block.get("type") == "text":
                        thinking_sent = False
                        emit(type="status", text="")
            elif kind == "assistant" and not ev.get("parent_tool_use_id"):
                # Log what Claude does ("Read ~/x", "Run: ls") as small steps.
                for block in ev.get("message", {}).get("content", []):
                    if block.get("type") == "tool_use" and block.get("name") == SCREEN_TOOL:
                        emit(type="status", text="Looking at your screen…")   # not logged as a step
                    elif block.get("type") == "tool_use":
                        step = describe_tool(block.get("name"), block.get("input"))
                        steps.append(step)
                        emit(type="step", text=step)
            elif kind == "control_request":
                req = ev.get("request", {})
                if req.get("subtype") == "can_use_tool":
                    pending[ev["request_id"]] = req.get("input", {})
                    emit(type="permission", id=ev["request_id"], tool=req.get("tool_name", ""),
                         summary=describe_tool(req.get("tool_name"), req.get("input")),
                         plain=str((req.get("input") or {}).get("description") or ""),
                         reason=req.get("decision_reason") or req.get("description") or "")
                else:
                    send_to_claude({"type": "control_response", "response": {
                        "subtype": "error", "request_id": ev.get("request_id"),
                        "error": "Not supported by Argos"}})
            elif kind == "rate_limit_event":
                limits = parse_limits(ev.get("rate_limit_info") or {})
                if limits:
                    save_limits(limits)
                    emit(type="limits", limits=current_limits())
            elif kind == "control_cancel_request":
                pending.pop(ev.get("request_id"), None)
                emit(type="permission_cancel", id=ev.get("request_id"))
            elif kind == "result":
                result = ev
                break
    finally:
        with write_lock:
            try:
                proc.stdin.close()   # only now: closing early could cancel the turn
            except OSError:
                pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()

    # --- save + report ---
    if result and not result.get("is_error"):
        final = result.get("result") or text
        cost = float(result.get("total_cost_usd") or 0)
        usage = result.get("usage") or {}
        chat["session_id"] = result.get("session_id") or chat.get("session_id")
        chat["cost_usd"] = cost  # claude reports the running total for the session
        chat["messages"].append({"role": "assistant", "text": final, "time": now(), "steps": steps,
                                 "usage": {k: usage.get(k) for k in ("input_tokens", "output_tokens",
                                                                     "cache_read_input_tokens",
                                                                     "cache_creation_input_tokens")}})
        chat["updated"] = now()
        save_chat(chat)
        emit(type="done", chat=chat["id"], text=final, usage=usage, cost=cost, tokens=token_stats(chat),
             steps=steps, math=render_math(final, args.math))
        return 0

    if stopped:
        if text:
            chat["messages"].append({"role": "assistant", "text": text + "\n\n*(stopped)*", "time": now(),
                                     "steps": steps})
        save_chat(chat)
        shown = text + ("\n\n*(stopped)*" if text else "*(stopped)*")
        emit(type="done", chat=chat["id"], text=shown, stopped=True, math=render_math(shown, args.math))
        return 0

    errfile.seek(0)
    message = (result or {}).get("result") or errfile.read()
    save_chat(chat)
    emit(type="error", chat=chat["id"], message=friendly_error(message))
    return 1


# ------------------------------------------------------------- capture -----

def cmd_capture(args):
    """Region screenshot (or the focused window with --window).

    Prefers DMS's own tool, else grim+slurp.
    """
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    name = time.strftime("shot-%Y%m%d-%H%M%S")
    path = None
    if shutil.which("dms"):
        mode = ["window"] if args.window else ["region", "--no-confirm", "--reset"]
        out = subprocess.run(
            ["dms", "screenshot", *mode, "--no-clipboard", "--no-notify",
             "--json", "-d", str(IMAGES_DIR), "--filename", name + ".png"],
            capture_output=True, text=True, **SP)
        for line in out.stdout.splitlines():
            try:
                meta = json.loads(line)
            except ValueError:
                continue
            if meta.get("status") == "success" or meta.get("path"):
                path = meta.get("path")
    elif shutil.which("grim") and shutil.which("slurp"):
        geom = subprocess.run(["slurp"], capture_output=True, text=True, **SP)
        if geom.returncode == 0 and geom.stdout.strip():
            path = str(IMAGES_DIR / (name + ".png"))
            subprocess.run(["grim", "-g", geom.stdout.strip(), path])
    else:
        emit(type="error", message="No screenshot tool found (need `dms` or grim + slurp).")
        return 1

    if path and Path(path).is_file() and Path(path).stat().st_size > 0:
        emit(type="captured", path=str(Path(path).resolve()))
        return 0
    emit(type="cancelled")
    return 0


def active_window():
    """(app, title) of the focused window, via niri or Hyprland."""
    try:
        if shutil.which("niri"):
            out = subprocess.run(["niri", "msg", "--json", "focused-window"],
                                 capture_output=True, text=True, **SP, timeout=3)
            win = json.loads(out.stdout or "null") or {}
            app, title = win.get("app_id") or "", win.get("title") or ""
        elif shutil.which("hyprctl"):
            out = subprocess.run(["hyprctl", "activewindow", "-j"], capture_output=True, text=True, **SP, timeout=3)
            win = json.loads(out.stdout or "{}") or {}
            app, title = win.get("class") or "", win.get("title") or ""
        else:
            return "", ""
    except (OSError, ValueError, subprocess.SubprocessError):
        return "", ""
    # "org.kde.dolphin" -> "Dolphin"
    app = app.split(".")[-1].replace("-", " ").strip().title() if app else ""
    return app, title.strip()


def focused_output():
    """Name of the focused monitor (niri / Hyprland), or "" if unknown."""
    try:
        if shutil.which("niri"):
            out = subprocess.run(["niri", "msg", "--json", "focused-output"],
                                 capture_output=True, text=True, **SP, timeout=3)
            return (json.loads(out.stdout or "null") or {}).get("name") or ""
        if shutil.which("hyprctl"):
            out = subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True, text=True, **SP, timeout=3)
            return next((m.get("name", "") for m in json.loads(out.stdout or "[]") if m.get("focused")), "")
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
        pass
    return ""


def needs_hiding():
    """Do Argos's windows have to step aside for this screenshot?

    Windows 10 2004+: no, the app leaves them out of the screenshot.
    DMS: only when one of them is on the monitor being captured (the one
    the user picked, else the focused one). If either is unknown: yes."""
    if IS_WINDOWS:
        return not os.environ.get("DUXAI_HIDDEN_FROM_CAPTURE")
    own = os.environ.get("DUXAI_OWN_SCREENS")
    if own is None:
        return True
    target = os.environ.get("DUXAI_MONITOR") or focused_output()
    return not target or target in own.split(",")


def hide_own_windows():
    """Hide the chat (and bubble) so they don't cover the screenshot, if they
    would. Returns something to pass to show_own_windows()."""
    if not needs_hiding():
        return None
    if IS_WINDOWS:
        import winutil
        pid = int(os.environ.get("DUXAI_APP_PID") or 0)
        hidden = winutil.hide_windows_of(pid) if pid else []
        time.sleep(0.12)
        return hidden
    if shutil.which("dms"):
        subprocess.run(["dms", "ipc", "call", "widget", "openWith", "duxAi", "screenshot-hide"],
                       capture_output=True, timeout=5, **SP)
        time.sleep(0.4)     # let them step aside (a short animation)
        return True
    return None


def show_own_windows(hidden):
    if IS_WINDOWS:
        import winutil
        winutil.show_windows(hidden or [])
    elif hidden:
        subprocess.run(["dms", "ipc", "call", "widget", "openWith", "duxAi", "screenshot-restore"],
                       capture_output=True, timeout=5, **SP)


def take_screenshot(full=False, keep=None):
    """Screenshot without Argos' own windows in the way.

    keep=None: for Claude's screen viewer (only the last 10 are kept);
    else a file name to keep it with the chat images (lecture questions)."""
    hidden = hide_own_windows()
    try:
        return _take_screenshot(full, keep)
    finally:
        show_own_windows(hidden)


def _take_screenshot(full=False, keep=None):
    """Screenshot of the active window (or whole monitor). Returns a Path or None.

    Keeps only the last 10 of these in images/agent.
    """
    folder = IMAGES_DIR if keep else IMAGES_DIR / "agent"
    folder.mkdir(parents=True, exist_ok=True)
    if not keep:
        for old in sorted(folder.glob("*.png"))[:-9]:
            old.unlink(missing_ok=True)
    path = folder / (keep or time.strftime("screen-%Y%m%d-%H%M%S.png"))
    monitor = os.environ.get("DUXAI_MONITOR", "")   # picked by the user: always that whole monitor
    if IS_WINDOWS:
        import winutil   # Windows-only helpers next to this file
        hwnd = int(os.environ.get("DUXAI_TARGET_WINDOW") or 0) or None
        return path if winutil.screenshot(path, hwnd, full, winutil.parse_point(monitor) if monitor else None) else None
    if shutil.which("dms"):
        mode = ["output", "-o", monitor] if monitor else ["full" if full else "window"]
        out = subprocess.run(["dms", "screenshot", *mode, "--no-clipboard",
                              "--no-notify", "--json", "-d", str(folder), "--filename", path.name],
                             capture_output=True, text=True, **SP)
        for line in out.stdout.splitlines():
            try:
                meta = json.loads(line)
            except ValueError:
                continue
            if meta.get("path"):
                path = Path(meta["path"])
    elif shutil.which("grim"):
        subprocess.run(["grim", *(["-o", monitor] if monitor else []), str(path)])
    return path if path.is_file() and path.stat().st_size > 0 else None


def cmd_mcp(_args):
    """Minimal MCP server (JSON-RPC over stdin/stdout) with one tool: view_screen.

    Claude Code starts this itself (see mcp_config). The screenshot goes back
    to Claude as an image, so the user never sees a command for it.
    """
    tool = {
        "name": "view_screen",
        "description": ("Take a screenshot of the monitor the user chose for you and look at it."
                        if os.environ.get("DUXAI_MONITOR") else
                        "Take a screenshot of the user's active window (or the whole monitor with "
                        "full=true) and look at it."),
        "inputSchema": {"type": "object", "properties": {
            "full": {"type": "boolean", "description": "Whole monitor instead of the active window"}}},
    }
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if "id" not in msg:
            continue   # notifications need no answer
        method, result = msg.get("method"), None
        if method == "initialize":
            result = {"protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}}, "serverInfo": {"name": "duxai", "version": "0.1"}}
        elif method == "tools/list":
            result = {"tools": [tool]}
        elif method == "tools/call":
            full = bool(msg.get("params", {}).get("arguments", {}).get("full"))
            shot = take_screenshot(full)
            if shot:
                media, b64 = prepare_image(str(shot), 1280)
                result = {"content": [{"type": "image", "data": b64, "mimeType": media}]}
            else:
                result = {"content": [{"type": "text", "text": "Screenshot failed."}], "isError": True}
        elif method == "ping":
            result = {}
        if result is None:
            reply = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "Unknown method"}}
        else:
            reply = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        print(json.dumps(reply), flush=True)
    return 0


def cmd_screen(args):
    """Whole-monitor screenshot for a lecture question: the monitor picked for
    the screen viewer, else the one with the active window."""
    if args.monitor:
        os.environ["DUXAI_MONITOR"] = args.monitor
    if args.target_window:
        os.environ["DUXAI_TARGET_WINDOW"] = args.target_window
    if args.own_screens is not None:
        os.environ["DUXAI_OWN_SCREENS"] = args.own_screens
    try:
        path = take_screenshot(full=True, keep=time.strftime("lecture-%Y%m%d-%H%M%S.png"))
    except Exception as exc:  # noqa: BLE001 - the question still works without it
        emit(type="error", message=f"Screenshot failed: {exc}")
        return 1
    if path:
        emit(type="captured", path=str(Path(path).resolve()))
        return 0
    emit(type="error", message="Screenshot failed.")
    return 1


def cmd_listen(args):
    import lecture
    return lecture.listen(LECTURE_DIR, args.source, args.model, args.language)


def cmd_lecture_clear(_args):
    import lecture
    lecture.clear(LECTURE_DIR)
    emit(type="cleared")
    return 0


def cmd_window(_args):
    app, title = active_window()
    emit(type="window", app=app, title=title)
    return 0


def cmd_selection(_args):
    """Text the user highlighted (Wayland "primary selection"), else the clipboard."""
    if not shutil.which("wl-paste"):
        emit(type="error", message="Install wl-clipboard to grab selected text: sudo dnf install wl-clipboard")
        return 1
    for extra in (["--primary"], []):
        out = subprocess.run(["wl-paste", "--no-newline", "--type", "text", *extra],
                             capture_output=True, text=True, **SP, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            emit(type="selection", text=out.stdout[:MAX_QUOTE_CHARS], primary=bool(extra))
            return 0
    emit(type="error", message="No selected text found. Highlight some text first.")
    return 1


def cmd_logo(_args):
    """Make a white copy of assets/logo.svg so it shows up on the colored circle.

    (The official Claude logo is orange, exactly like the circle behind it.)
    """
    src = Path(__file__).resolve().parent.parent / "assets" / "logo.svg"
    if not src.is_file():
        emit(type="logo", path="")
        return 0
    svg = src.read_text(errors="ignore")
    svg = re.sub(r'(fill|stroke)="(?!none)[^"]*"', r'\1="#ffffff"', svg)
    svg = re.sub(r'(fill|stroke)\s*:\s*(?!none)[^;"]+', r'\1:#ffffff', svg)
    # Root <svg>: drop width/height like "1em" (viewBox is enough) and make
    # the default fill white for paths that have no fill of their own.
    svg = re.sub(r'<svg\b([^>]*)>', lambda m: "<svg" + re.sub(r'\s(width|height)="[^"]*"', "", m.group(1))
                 + ' fill="#ffffff">', svg, count=1)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out = DATA_DIR / "logo-white.svg"
    out.write_text(svg)
    emit(type="logo", path=str(out))
    return 0


# ---------------------------------------------------------- list / load ----

def cmd_list(_args):
    chats = all_chats()
    items = [{"id": c["id"], "title": c.get("title", "Chat"), "updated": c.get("updated", 0),
              "model": c.get("model", ""), "count": len(c.get("messages", [])),
              "tokens": token_stats(c)["total"]} for c in chats]
    size = storage_bytes(chats)
    emit(type="list", chats=items, bytes=size, size=human_size(size))
    return 0


def cmd_load(args):
    chat = load_chat(args.id)
    if chat is None:
        emit(type="error", message="Chat not found")
        return 1
    for msg in chat.get("messages", []):
        if msg.get("role") == "assistant":
            msg["math"] = render_math(msg.get("text") or "", args.math)
    emit(type="chat", chat=chat, tokens=token_stats(chat))
    return 0


TITLE_PROMPT = ("Write a title of 3 to 6 words for this chat. Reply with only the title: "
                "no quotes, no period, same language as the user.")


def cmd_title(args):
    """Give a chat a short title written by Haiku (one tiny call, once per chat).

    Costs roughly 100-300 tokens. On any failure the first-sentence title stays.
    """
    chat = load_chat(args.id)
    msgs = (chat or {}).get("messages", [])
    if not chat or chat.get("auto_title") or len(msgs) < 2:
        emit(type="title", chat=args.id, title=(chat or {}).get("title", ""))
        return 0
    claude = find_claude()
    first_user = (msgs[0].get("text") or msgs[0].get("quote")
                  or ("Explain the lecture" if msgs[0].get("lecture") else "Screenshot"))[:300]
    first_answer = (msgs[1].get("text") or "")[:300]
    title = ""
    if claude:
        cmd = [claude, "-p", "--model", "haiku", "--system-prompt", TITLE_PROMPT]
        flags = supported_flags(claude)
        if "--tools" in flags:
            cmd += ["--tools", ""]
        cmd += [f for f in LEAN_FLAGS if f in flags]
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        try:
            out = subprocess.run(cmd, cwd=WORK_DIR, input=f"User: {first_user}\n\nAnswer: {first_answer}",
                                 capture_output=True, text=True, **SP, timeout=45)
            if out.returncode == 0:
                title = " ".join(out.stdout.split()).strip("\"'`. ")[:60]
        except (OSError, subprocess.SubprocessError):
            pass
    if title:
        chat = load_chat(args.id) or chat   # re-read: the chat may have grown meanwhile
        chat["title"] = title
        chat["auto_title"] = True
        save_chat(chat)
    emit(type="title", chat=args.id, title=title or chat.get("title", ""))
    return 0


def cmd_delete(args):
    chats = all_chats() if args.id == "all" else [c for c in [load_chat(args.id)] if c]
    for chat in chats:
        delete_chat(chat)
    if args.id == "all" and IMAGES_DIR.exists():
        shutil.rmtree(IMAGES_DIR, ignore_errors=True)  # also unsent screenshots
    return cmd_list(args)


# ----------------------------------------------------------------- main ----

def main(argv=None):
    parser = argparse.ArgumentParser(description="Argos backend")
    sub = parser.add_subparsers(dest="command", required=True)

    ask = sub.add_parser("ask", help="send a message")
    ask.add_argument("--chat", default="", help="chat id (empty = new chat)")
    ask.add_argument("--model", default="sonnet")
    ask.add_argument("--effort", default="medium")
    ask.add_argument("--image", default="")
    ask.add_argument("--quote", default="", help="selected text to ask about")
    ask.add_argument("--window", default="", help='active window, e.g. "Dolphin - ~/Downloads"')
    ask.add_argument("--agent", action="store_true", help="let Claude use your computer (asks first)")
    ask.add_argument("--screen", action="store_true", help="let Claude look at your screen when needed")
    ask.add_argument("--target-window", default="", help="Windows: handle of the window to screenshot")
    ask.add_argument("--own-screens", default=None, help="DMS: monitors with an Argos window on them "
                                                          "(comma-separated), so screenshots of others don't hide it")
    ask.add_argument("--monitor", default="", help="screen viewer: always look at this monitor "
                                                     "(output name, or on Windows @x,y)")
    ask.add_argument("--perm", default="ask_changes", choices=["ask_all", "ask_changes", "trusted"])
    ask.add_argument("--trusted", default="", help="agent: comma-separated folders it may edit freely")
    ask.add_argument("--ask-dirs", default="", help="agent: folders where edits always ask")
    ask.add_argument("--deny-dirs", default="", help="agent: folders it may never touch")
    ask.add_argument("--web", action="store_true", help="allow web search tools")
    ask.add_argument("--max-image-side", type=int, default=1280)
    ask.add_argument("--extra", default="", help="extra system prompt instructions")
    ask.add_argument("--math", default="", help="draw formulas: COLOR,FONT_PX,X_HEIGHT_PX,SCALE")
    ask.add_argument("--lecture", type=int, default=0, help="lecture mode: add the last N minutes of the lecture")
    ask.add_argument("prompt", nargs="?", default="")
    ask.set_defaults(func=cmd_ask)

    sub.add_parser("list").set_defaults(func=cmd_list)
    sub.add_parser("limits", help="last known 5-hour / weekly usage").set_defaults(func=cmd_limits)
    load = sub.add_parser("load")
    load.add_argument("id")
    load.add_argument("--math", default="", help="draw formulas: COLOR,FONT_PX,X_HEIGHT_PX,SCALE")
    load.set_defaults(func=cmd_load)
    title = sub.add_parser("title", help="generate a short title for a chat")
    title.add_argument("id")
    title.set_defaults(func=cmd_title)
    delete = sub.add_parser("delete")
    delete.add_argument("id", help='chat id or "all"')
    delete.set_defaults(func=cmd_delete)
    capture = sub.add_parser("capture")
    capture.add_argument("--window", action="store_true", help="screenshot the focused window")
    capture.set_defaults(func=cmd_capture)
    sub.add_parser("window").set_defaults(func=cmd_window)
    screen = sub.add_parser("screen", help="screenshot of the whole monitor")
    screen.add_argument("--monitor", default="", help="output name, or on Windows @x,y")
    screen.add_argument("--target-window", default="", help="Windows: the window whose monitor to capture")
    screen.add_argument("--own-screens", default=None, help="DMS: monitors with an Argos window on them")
    screen.set_defaults(func=cmd_screen)
    listen = sub.add_parser("listen", help="lecture mode: transcribe the lecture audio")
    listen.add_argument("--source", default="system", choices=["system", "mic"])
    listen.add_argument("--model", default="small", help="Whisper model: tiny, base, small, medium")
    listen.add_argument("--language", default="auto", help="auto, en, nl, ...")
    listen.set_defaults(func=cmd_listen)
    sub.add_parser("lecture-clear", help="forget the lecture transcript").set_defaults(func=cmd_lecture_clear)
    sub.add_parser("mcp", help="tool server Claude Code starts for view_screen").set_defaults(func=cmd_mcp)
    sub.add_parser("selection").set_defaults(func=cmd_selection)
    sub.add_parser("logo").set_defaults(func=cmd_logo)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
