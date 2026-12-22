#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AURA REMOTE RUNNER  v3  (single file, Telegram remote terminal + live mirror)

Ek hi file me:  real bash shell  ->  Telegram  (live mirror)
                file upload  /  file download (bade file ke parts bhi)
                multi session, ctrl-c / ctrl-d, auto restart friendly

ENV (sab optional, sirf pehle do zaroori):
  BOT_TOKEN     BotFather ka token                (required)
  OWNER_ID      123456789   ya   111,222           (required)
  WORKDIR       sessions ka ghar (default: /data agar hai, warna ~/aura)
  SHELL_BIN     default /bin/bash
  SANDBOX       1 = file transfer sirf WORKDIR ke andar (default 0 = full)
  MAX_UPLOAD_MB default 20   (Telegram bot download limit)
  SPLIT_MB      default 45   (isse bada file parts me jayega)
  FLUSH_SEC     default 1.2  (live mirror update interval)

Run:  pip install -r requirements.txt   &&   python3 remot_bot_v3.py
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import html
import logging
import os
import pty
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import zipfile
from pathlib import Path
from typing import Optional

from telegram import BotCommand, KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, RetryAfter
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ===============================================================
# CONFIG
# ===============================================================

BOT_TOKEN = (os.environ.get("BOT_TOKEN") or "9034993002:AAFJcKz_QEkiGXPLUnpDUlfl5eanojXihyQ").strip()

_owners = re.split(r"[,;\s]+", (os.environ.get("OWNER_ID") or "8047797327").strip())
OWNER_IDS = sorted({int(x) for x in _owners if x.isdigit()})

_default_work = "/data" if Path("/data").is_dir() else str(Path.home() / "aura")
WORKDIR = Path(os.environ.get("WORKDIR") or _default_work).expanduser().resolve()
SHELL_BIN = os.environ.get("SHELL_BIN") or "/bin/bash"
SANDBOX = (os.environ.get("SANDBOX") or "0").strip().lower() in {"1", "true", "yes", "on"}
MAX_UPLOAD = int(float(os.environ.get("MAX_UPLOAD_MB") or 20) * 1024 * 1024)
SPLIT_BYTES = int(float(os.environ.get("SPLIT_MB") or 45) * 1024 * 1024)
FLUSH_SEC = float(os.environ.get("FLUSH_SEC") or 1.2)

MAX_SESSIONS = 6
TAIL_CHARS = 200_000          # /screen isse padhta hai
PENDING_CHARS = 80_000        # buffer jo telegram bhejne se pehle jama hota hai
TG_LIMIT = 3500               # ek telegram message me itne chars
LOG_DIR = WORKDIR / ".aura" / "logs"

WORKDIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("aura")

BOT = None                    # type: ignore[assignment]  # global Bot instance

# ===============================================================
# ANSI / text helpers
# ===============================================================

_RE_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_RE_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_RE_ESC = re.compile(r"\x1b[()][0-9A-Za-z]|\x1b[@-Z\\-_]")
_CTRL = re.compile(r"[\x00\x07\x0b\x0c\x1a]")


def clean_output(raw: str) -> str:
    """pty se aaya kachra saaf: ANSI colors, \r progress bars, control chars."""
    if not raw:
        return ""
    t = raw.replace("\r\n", "\n")
    t = _RE_OSC.sub("", t)
    t = _RE_CSI.sub("", t)
    t = _RE_ESC.sub("", t)
    t = _CTRL.sub("", t)
    t = t.replace("\x08", "")
    if "\r" in t:
        fixed = []
        for line in t.split("\n"):
            if "\r" in line:
                line = line.split("\r")[-1]
            fixed.append(line)
        t = "\n".join(fixed)
    return t


def esc(text: str) -> str:
    return html.escape(text, quote=False)


def human(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024.0
    return f"{size:.1f}TB"


def split_text(text: str, limit: int = TG_LIMIT) -> list:
    if not text:
        return [""]
    parts, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) > limit:
            parts.append(cur)
            cur = line
        else:
            cur += line
    if cur:
        parts.append(cur)
    return parts or [text[:limit]]


def pre(text: str) -> str:
    return "<pre>" + esc(text) + "</pre>"


async def tg(factory, tries: int = 4):
    """Telegram call + flood-wait retry. factory = async callable."""
    last = None
    for _ in range(tries):
        try:
            return await factory()
        except RetryAfter as e:
            wait = getattr(e, "retry_after", 3)
            wait = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
            log.warning("flood wait %.1fs", wait)
            await asyncio.sleep(wait + 1.0)
            last = e
        except BadRequest:
            raise
    if last:
        raise last
    return None


async def send_block(chat_id: int, text: str) -> list:
    text = text if text.strip() else "(no output)"
    ids = []
    for part in split_text(text):
        msg = await tg(lambda p=part: BOT.send_message(
            chat_id,
            pre(p),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        ))
        if msg:
            ids.append(msg.message_id)
    return ids


async def reply(update: Update, text: str, keyboard: bool = False):
    kwargs = {}
    if keyboard:
        kwargs["reply_markup"] = KEYBOARD
    msg = await tg(lambda: update.effective_message.reply_text(text, **kwargs))
    return msg


async def reply_block(update: Update, text: str):
    await send_block(update.effective_chat.id, text)


# ===============================================================
# SESSION (pty backed real shell)
# ===============================================================

SESSIONS: dict = {}
ACTIVE: dict = {}
_name_seq = 0


class TermSession:
    def __init__(self, name: str, chat_id: int, cwd: Path):
        self.name = name
        self.chat_id = chat_id
        self.cwd = cwd
        self.proc: Optional[subprocess.Popen] = None
        self.fd: Optional[int] = None
        self.alive = False
        self.tail = ""
        self.pending = ""
        self.mirror_id: Optional[int] = None
        self.started = time.time()
        self.tasks: list = []
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:40]
        self.log_path = LOG_DIR / f"{safe}.log"
        self.exit_code: Optional[int] = None

    # ---------- io ----------
    def write(self, data: str):
        if not self.alive or self.fd is None:
            raise RuntimeError("session is not running")
        os.write(self.fd, data.encode("utf-8", "replace"))

    def run_line(self, line: str):
        self.write(line.rstrip("\n") + "\n")

    def push(self, text: str):
        self.tail = (self.tail + text)[-TAIL_CHARS:]
        self.pending = (self.pending + text)[-PENDING_CHARS:]
        try:
            with open(self.log_path, "a", encoding="utf-8", errors="replace") as f:
                f.write(text)
        except OSError:
            pass

    def cwd_now(self) -> Path:
        """/proc se live cwd (cd karne ke baad bhi sahi)."""
        if self.proc and self.proc.poll() is None:
            try:
                return Path(os.readlink(f"/proc/{self.proc.pid}/cwd")).resolve()
            except OSError:
                pass
        return self.cwd


def _child_setup():
    """Child ko apna session + controlling tty do -> job control / ctrl-c kaam karega."""
    os.setsid()
    try:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    except OSError:
        pass


def create_session(chat_id: int, cwd: Optional[Path] = None, name: Optional[str] = None) -> TermSession:
    global _name_seq

    alive_for_chat = [s for s in SESSIONS.values() if s.alive]
    if len(alive_for_chat) >= MAX_SESSIONS:
        raise RuntimeError(f"max {MAX_SESSIONS} sessions already running")

    _name_seq += 1
    name = (name or f"t{_name_seq}").strip()[:20]
    while name in SESSIONS:
        _name_seq += 1
        name = f"t{_name_seq}"

    sess = TermSession(name, chat_id, (cwd or WORKDIR))

    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 200, 0, 0))
    except OSError:
        pass

    env = os.environ.copy()
    env.update({
        "TERM": "xterm-256color",
        "PS1": "\\u@\\h:\\w\\$ ",
        "PROMPT_COMMAND": "",
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
        "COLUMNS": "200",
        "LINES": "50",
    })

    try:
        proc = subprocess.Popen(
            [SHELL_BIN, "-i"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=str(sess.cwd),
            env=env,
            preexec_fn=_child_setup,
            close_fds=True,
        )
    finally:
        os.close(slave)

    sess.proc = proc
    sess.fd = master
    sess.alive = True

    sess.tasks = [
        asyncio.create_task(read_loop(sess)),
        asyncio.create_task(flush_loop(sess)),
    ]
    SESSIONS[name] = sess
    ACTIVE[chat_id] = name
    log.info("session %s started pid=%s", name, proc.pid)
    return sess


async def read_loop(sess: TermSession):
    while True:
        try:
            data = await asyncio.to_thread(os.read, sess.fd, 8192)
        except OSError as e:
            if e.errno in (errno.EIO, errno.EBADF):
                break
            log.exception("read error on %s", sess.name)
            break
        if not data:
            break
        text = clean_output(data.decode("utf-8", "replace"))
        if text:
            sess.push(text)

    sess.alive = False
    code = sess.proc.returncode if sess.proc else None
    sess.exit_code = code
    sess.push(f"\n\n🏁 shell '{sess.name}' band ho gaya (exit {code})\n")
    try:
        if sess.fd is not None:
            os.close(sess.fd)
    except OSError:
        pass
    sess.fd = None


async def flush_loop(sess: TermSession):
    """Jama hue output ko 'mirror' message me edit karta hai (spam nahi)."""
    while True:
        if not sess.alive and not sess.pending:
            break
        await asyncio.sleep(FLUSH_SEC)
        if not sess.pending:
            continue
        chunk, sess.pending = sess.pending, ""
        try:
            await push_chunk(sess, chunk)
        except Exception as e:  # noqa: BLE001
            log.warning("push failed on %s: %s", sess.name, e)


async def push_chunk(sess: TermSession, chunk: str):
    chunk = chunk.rstrip("\n")
    if not chunk:
        return

    if sess.mirror_id and len(chunk) + 20 <= 4096:
        try:
            await tg(lambda: BOT.edit_message_text(
                chat_id=sess.chat_id,
                message_id=sess.mirror_id,
                text=pre(chunk),
                parse_mode=ParseMode.HTML,
            ))
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
        sess.mirror_id = None
    elif sess.mirror_id and len(chunk) + 20 > 4096:
        sess.mirror_id = None

    ids = await send_block(sess.chat_id, chunk)
    if ids:
        sess.mirror_id = ids[-1]


async def kill_session(sess: TermSession) -> bool:
    sess.alive = False
    if sess.proc and sess.proc.poll() is None:
        try:
            os.killpg(os.getpgid(sess.proc.pid), signal.SIGTERM)
        except OSError:
            pass
        for _ in range(20):
            if sess.proc.poll() is not None:
                break
            await asyncio.sleep(0.1)
        if sess.proc.poll() is None:
            try:
                os.killpg(os.getpgid(sess.proc.pid), signal.SIGKILL)
            except OSError:
                pass
    try:
        if sess.fd is not None:
            os.close(sess.fd)
    except OSError:
        pass
    sess.fd = None
    SESSIONS.pop(sess.name, None)
    for chat, nm in list(ACTIVE.items()):
        if nm == sess.name:
            ACTIVE.pop(chat, None)
    for t in sess.tasks:
        t.cancel()
    return True


def ensure_session(chat_id: int) -> TermSession:
    name = ACTIVE.get(chat_id)
    sess = SESSIONS.get(name) if name else None
    if sess and sess.alive:
        return sess
    for s in SESSIONS.values():
        if s.chat_id == chat_id and s.alive:
            ACTIVE[chat_id] = s.name
            return s
    for old in [s for s in SESSIONS.values() if not s.alive]:
        SESSIONS.pop(old.name, None)
    return create_session(chat_id)


def active_or_none(chat_id: int) -> Optional[TermSession]:
    name = ACTIVE.get(chat_id)
    sess = SESSIONS.get(name) if name else None
    if sess and sess.alive:
        return sess
    for s in SESSIONS.values():
        if s.chat_id == chat_id and s.alive:
            ACTIVE[chat_id] = s.name
            return s
    return None


# ===============================================================
# PATH / FILE helpers
# ===============================================================

def resolve_path(raw: str, base: Path) -> Path:
    raw = (raw or "").strip().strip('"').strip("'")
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        p = base / p
    p = p.resolve()
    if SANDBOX:
        root = WORKDIR.resolve()
        if p != root and root not in p.parents:
            raise ValueError("SANDBOX=1 hai -> sirf WORKDIR ke andar ka path allowed")
    return p


def zip_target(path: Path) -> Path:
    tmp_dir = Path(tempfile.mkdtemp(prefix="aura-zip-"))
    if path.is_file():
        out = tmp_dir / (path.name + ".zip")
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(path, path.name)
        return out

    out = tmp_dir / ((path.name or "folder") + ".zip")
    count = 0
    total = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(path.rglob("*")):
            if p.is_file() and not p.is_symlink():
                count += 1
                total += p.stat().st_size
                if count > 5000 or total > 600 * 1024 * 1024:
                    raise ValueError("folder bahut bada hai (5000 files / 600MB limit) — pehle tar kar lo")
                z.write(p, p.relative_to(path.parent))
    return out


def split_file(path: Path, part_size: int) -> list:
    tmp_dir = Path(tempfile.mkdtemp(prefix="aura-part-"))
    parts = []
    with open(path, "rb") as f:
        i = 1
        while True:
            chunk = f.read(part_size)
            if not chunk:
                break
            if i > 40:
                raise ValueError("file bahut badi (40 parts limit)")
            p = tmp_dir / f"{path.name}.part{i:02d}"
            p.write_bytes(chunk)
            parts.append(p)
            i += 1
    return parts


async def send_file(chat_id: int, path: Path):
    size = path.stat().st_size
    if size == 0:
        await BOT.send_message(chat_id, f"{path.name} — file khali hai (0 bytes)")
        return

    if size <= SPLIT_BYTES:
        with open(path, "rb") as f:
            await tg(lambda: BOT.send_document(
                chat_id,
                document=f,
                filename=path.name,
                caption=f"{path.name}  •  {human(size)}",
            ))
        return

    parts = split_file(path, SPLIT_BYTES)
    await BOT.send_message(
        chat_id,
        f"{path.name}  •  {human(size)} — Telegram bot limit "
        f"{human(SPLIT_BYTES)} hai, isliye {len(parts)} parts me bhej raha hoon. "
        f"Download ke baad:  cat {path.name}.part* > {path.name}",
    )
    for p in parts:
        with open(p, "rb") as f:
            await tg(lambda f=f, p=p: BOT.send_document(
                chat_id, document=f, filename=p.name,
                caption=p.name,
            ))


def safe_extract(zip_path: Path, dest: Path):
    total = 0
    with zipfile.ZipFile(zip_path) as z:
        members = z.infolist()
        if len(members) > 2000:
            raise ValueError("zip me 2000 se zyada files hain")
        for m in members:
            name = m.filename
            if "\\" in name:
                raise ValueError("zip me galat path")
            target = (dest / name).resolve()
            if not str(target).startswith(str(dest.resolve())):
                raise ValueError("zip me unsafe path (zip-slip)")
            total += m.file_size
            if total > 300 * 1024 * 1024:
                raise ValueError("zip extract 300MB se bada hoga")
        z.extractall(dest)


# ===============================================================
# HELP / KEYBOARD
# ===============================================================

HELP = (
    "🚀 AURA REMOTE RUNNER v3\n"
    "Telegram se seedha apni machine ka terminal.\n"
    "\n"
    "▸ SHELL (sab chalta hai, koi whitelist nahi)\n"
    "  • Normal text bhejo → wahi command chal jaayega\n"
    "  • /sh <command>  → ek line chalane ke liye\n"
    "  • /ctrlc  → Ctrl+C   |  /ctrld → Ctrl+D (EOF)  |  /enter → Enter\n"
    "  • /screen [n]  → pichli n lines dobara dekho (default 60)\n"
    "  • /clear  → screen view reset\n"
    "\n"
    "▸ SESSIONS (multi terminal)\n"
    "  • /new [name]  → naya shell\n"
    "  • /sessions    → list + kaunsa active\n"
    "  • /use <name>  → switch\n"
    "  • /kill <name> → band karo    /killall → sab band\n"
    "\n"
    "▸ FILES\n"
    "  • Koi bhi file/document bhejo → current folder me aa jaayegi\n"
    "  • Photo bhejo → photo_<time>.jpg ban jaata hai\n"
    "  • /get <path>   → file YA poora folder (zip) wapas Telegram pe\n"
    "  • /ls [path]    → list  |  /pwd  |  /cd <path>\n"
    "  • /tail <file> [n] → last n lines\n"
    "  • /logs  → is session ka poora log file bhejo\n"
    "\n"
    "▸ PYTHON / PIP\n"
    "  • /py <file> [args]   → python3 file\n"
    "  • /pip <package>      → pip install\n"
    "  • /pipreq              → pip install -r requirements.txt\n"
    "\n"
    "▸ SYSTEM\n"
    "  • /ping  /sysinfo  /restart  /id\n"
    "\n"
    "💡 Long job: shell me `nohup python3 x.py > x.log 2>&1 &` chala do — bot restart "
    "ho jaye tab bhi job chalta rahega, phir /tail x.log se dekho."
)

KEYBOARD = ReplyKeyboardMarkup(
    [
        [KeyboardButton("/new"), KeyboardButton("/sessions"), KeyboardButton("/screen")],
        [KeyboardButton("/ctrlc"), KeyboardButton("/ctrld"), KeyboardButton("/clear")],
        [KeyboardButton("/pwd"), KeyboardButton("/ls"), KeyboardButton("/get")],
        [KeyboardButton("/logs"), KeyboardButton("/sysinfo"), KeyboardButton("/help")],
    ],
    resize_keyboard=True,
    is_persistent=True,
)

BOT_COMMANDS = [
    BotCommand("new", "naya shell session"),
    BotCommand("sessions", "sab sessions"),
    BotCommand("use", "session switch karo"),
    BotCommand("kill", "session band karo"),
    BotCommand("sh", "command chalao"),
    BotCommand("screen", "pichla output dekho"),
    BotCommand("get", "file/folder download"),
    BotCommand("ls", "folder list"),
    BotCommand("cd", "folder change"),
    BotCommand("pwd", "kahan ho"),
    BotCommand("py", "python file chalao"),
    BotCommand("pip", "package install"),
    BotCommand("tail", "log ka end"),
    BotCommand("logs", "log file bhejo"),
    BotCommand("sysinfo", "system info"),
    BotCommand("help", "poori list"),
]


# ===============================================================
# GUARD
# ===============================================================

def authorized(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in OWNER_IDS)


def deny(update: Update, msg: str = "Aap owner nahi ho."):
    return reply(update, f"⛔ {msg}")


def join_args(args) -> str:
    return " ".join(args) if args else ""


# ===============================================================
# COMMANDS — basics
# ===============================================================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update, "Sirf owner chalata hai. /id se apna id le lo.")
    await reply(update, HELP, keyboard=True)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_start(update, context)


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    await reply(
        update,
        f"🆔 aapka user id: {u.id if u else '?'}\n"
        f"💬 chat id: {update.effective_chat.id}\n"
        f"ini OWNER_ID me daal do.",
    )


async def cmd_ping(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t0 = time.time()
    msg = await reply(update, "🏓 …")
    if msg:
        ms = int((time.time() - t0) * 1000)
        await tg(lambda: msg.edit_text(f"🏓 pong  •  {ms} ms  •  v3"))


# ===============================================================
# COMMANDS — sessions
# ===============================================================

async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    try:
        sess = create_session(update.effective_chat.id, name=join_args(context.args) or None)
    except Exception as e:  # noqa: BLE001
        return await reply(update, f"❌ {e}")
    await reply(
        update,
        f"✅ session '{sess.name}' chalu\n"
        f"PID: {sess.proc.pid}\n"
        f"cwd: {sess.cwd}\n\n"
        f"ab normal text bhejo = command chala",
        keyboard=True,
    )


async def cmd_sessions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    if not SESSIONS:
        return await reply(update, "koi session nahi — /new se banao")
    lines = ["🗂 SESSIONS"]
    active = ACTIVE.get(update.effective_chat.id)
    for s in SESSIONS.values():
        mark = "▶️" if s.name == active else ("🟢" if s.alive else "🔴")
        mins = int((time.time() - s.started) / 60)
        lines.append(
            f"{mark} {s.name}  pid={s.proc.pid if s.proc else '-'}  "
            f"{'live' if s.alive else 'dead'}  {mins}m  {s.cwd_now()}"
        )
    await reply_block(update, "\n".join(lines))


async def cmd_use(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    name = join_args(context.args).strip()
    sess = SESSIONS.get(name)
    if not sess:
        return await reply(update, f"❌ '{name}' naam ka session nahi. /sessions dekho")
    ACTIVE[update.effective_chat.id] = name
    await reply(update, f"▶️ ab active: {name}\n{sess.cwd_now()}")


async def cmd_kill(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    name = join_args(context.args).strip()
    sess = SESSIONS.get(name)
    if not sess:
        return await reply(update, f"❌ '{name}' nahi mila")
    await kill_session(sess)
    await reply(update, f"🛑 band: {name}")


async def cmd_killall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    names = list(SESSIONS.keys())
    for n in names:
        await kill_session(SESSIONS[n])
    await reply(update, "🛑 sab sessions band" if names else "koi session nahi tha")


# ===============================================================
# COMMANDS — shell
# ===============================================================

async def cmd_sh(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    line = join_args(context.args)
    if not line.strip():
        return await reply(update, "usage: /sh ls -la")
    try:
        sess = ensure_session(update.effective_chat.id)
        sess.run_line(line)
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ {e}")


async def cmd_ctrlc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    sess = active_or_none(update.effective_chat.id)
    if not sess:
        return await reply(update, "koi live session nahi")
    try:
        sess.write("\x03")
    except Exception as e:  # noqa: BLE001
        return await reply(update, f"❌ {e}")
    await reply(update, "⌨️ Ctrl+C bheja")


async def cmd_ctrld(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    sess = active_or_none(update.effective_chat.id)
    if not sess:
        return await reply(update, "koi live session nahi")
    try:
        sess.write("\x04")
    except Exception as e:  # noqa: BLE001
        return await reply(update, f"❌ {e}")
    await reply(update, "⌨️ Ctrl+D bheja")


async def cmd_enter(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    sess = active_or_none(update.effective_chat.id)
    if not sess:
        return await reply(update, "koi live session nahi")
    sess.write("\n")


async def cmd_screen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    sess = active_or_none(update.effective_chat.id)
    if not sess:
        return await reply(update, "koi live session nahi")
    try:
        n = int(join_args(context.args) or 60)
    except ValueError:
        n = 60
    n = max(5, min(n, 800))
    if not sess.tail.strip():
        return await reply(update, "(screen khali hai)")
    tail = sess.tail[-20000:]
    lines = tail.splitlines()[-n:]
    await reply_block(update, "\n".join(lines))
    sess.mirror_id = None


async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    sess = active_or_none(update.effective_chat.id)
    if not sess:
        return await reply(update, "koi live session nahi")
    sess.tail = ""
    sess.pending = ""
    sess.mirror_id = None
    await reply(update, "🧹 screen clear")


# ===============================================================
# COMMANDS — files
# ===============================================================

async def cmd_get(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """<-- yahi 'file download option' hai."""
    if not authorized(update):
        return await deny(update)
    raw = join_args(context.args)
    if not raw.strip():
        return await reply(
            update,
            "usage: /get <path>\n"
            "examples:\n"
            "  /get bot.log\n"
            "  /get /root/project        (poora folder zip hoke aayega)\n"
            "  /get .                    (current folder)",
        )
    sess = active_or_none(update.effective_chat.id)
    base = sess.cwd_now() if sess else WORKDIR
    try:
        target = resolve_path(raw, base)
    except Exception as e:  # noqa: BLE001
        return await reply(update, f"❌ {e}")

    if not target.exists():
        alt = base / raw.split()[0]
        if alt.exists():
            target = alt
        else:
            return await reply(update, f"❌ path nahi mila:\n{target}")

    try:
        await BOT.send_chat_action(update.effective_chat.id, ChatAction.UPLOAD_DOCUMENT)
        if target.is_dir():
            zipped = zip_target(target)
            await reply(update, f"📦 folder zip kar raha: {target.name} → {human(zipped.stat().st_size)}")
            await send_file(update.effective_chat.id, zipped)
        else:
            await send_file(update.effective_chat.id, target)
    except ValueError as e:
        await reply(update, f"❌ {e}")
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ send error: {e}")


async def cmd_ls(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    sess = ensure_session(update.effective_chat.id)
    target = join_args(context.args)
    try:
        sess.run_line(("ls -lah " + target).strip())
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ {e}")


async def cmd_pwd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    sess = ensure_session(update.effective_chat.id)
    await reply(update, f"📂 {sess.cwd_now()}")
    try:
        sess.run_line("pwd")
    except Exception:  # noqa: BLE001
        pass


async def cmd_cd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    target = join_args(context.args)
    if not target.strip():
        target = str(WORKDIR)
    sess = ensure_session(update.effective_chat.id)
    try:
        sess.run_line(f"cd {target}")
    except Exception as e:  # noqa: BLE001
        return await reply(update, f"❌ {e}")
    await asyncio.sleep(0.5)
    await reply(update, f"📂 {sess.cwd_now()}")


async def cmd_tail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    if not context.args:
        return await reply(update, "usage: /tail <file> [lines]")
    sess = active_or_none(update.effective_chat.id)
    base = sess.cwd_now() if sess else WORKDIR
    raw = context.args[0]
    try:
        n = int(context.args[1]) if len(context.args) > 1 else 80
    except ValueError:
        n = 80
    n = max(5, min(n, 800))
    try:
        path = resolve_path(raw, base)
    except Exception as e:  # noqa: BLE001
        return await reply(update, f"❌ {e}")
    if not path.is_file():
        return await reply(update, f"❌ file nahi mili: {path}")
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 400_000))
            data = f.read().decode("utf-8", "replace")
        lines = data.splitlines()[-n:]
        await reply_block(update, f"{path.name} (last {n} lines)\n\n" + "\n".join(lines))
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ {e}")


async def cmd_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    sess = active_or_none(update.effective_chat.id)
    if not sess or not sess.log_path.exists():
        return await reply(update, "log file nahi hai abhi")
    try:
        await send_file(update.effective_chat.id, sess.log_path)
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ {e}")


async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    raw = join_args(context.args)
    if not raw.strip():
        return await reply(update, "usage: /rm <path>   (delete file/folder)")
    sess = active_or_none(update.effective_chat.id)
    base = sess.cwd_now() if sess else WORKDIR
    try:
        target = resolve_path(raw, base)
    except Exception as e:  # noqa: BLE001
        return await reply(update, f"❌ {e}")
    if not target.exists():
        return await reply(update, f"❌ nahi mila: {target}")
    try:
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        await reply(update, f"🗑 delete: {target}")
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ {e}")


async def cmd_mkdir(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    raw = join_args(context.args)
    if not raw.strip():
        return await reply(update, "usage: /mkdir folder")
    sess = active_or_none(update.effective_chat.id)
    base = sess.cwd_now() if sess else WORKDIR
    try:
        target = resolve_path(raw, base)
        target.mkdir(parents=True, exist_ok=True)
        await reply(update, f"📂 bana: {target}")
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ {e}")


# ===============================================================
# COMMANDS — python / pip
# ===============================================================

async def cmd_py(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    if not context.args:
        return await reply(update, "usage: /py file.py [args]")
    sess = ensure_session(update.effective_chat.id)
    cmd = "python3 " + " ".join(context.args)
    try:
        sess.mirror_id = None
        sess.run_line(cmd)
        await reply(update, f"🚀 chalaya: {cmd}")
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ {e}")


async def cmd_pip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    pkg = join_args(context.args).strip()
    if not pkg:
        return await reply(update, "usage: /pip requests  (ya /pip -r requirements.txt)")
    if not re.fullmatch(r"[A-Za-z0-9._/<>=\-\[\] ,]+", pkg):
        return await reply(update, "❌ package naam me galat character")
    sess = ensure_session(update.effective_chat.id)
    try:
        sess.mirror_id = None
        sess.run_line(f"python3 -m pip install --disable-pip-version-check {pkg}")
        await reply(update, f"📦 install: {pkg}")
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ {e}")


async def cmd_pipreq(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    sess = ensure_session(update.effective_chat.id)
    try:
        sess.mirror_id = None
        sess.run_line("python3 -m pip install --disable-pip-version-check -r requirements.txt")
        await reply(update, "📦 requirements install ho raha hai")
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ {e}")


# ===============================================================
# COMMANDS — system
# ===============================================================

async def cmd_sysinfo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    sess = active_or_none(update.effective_chat.id)
    cwd = sess.cwd_now() if sess else WORKDIR
    try:
        usage = shutil.disk_usage(cwd)
        disk = f"{human(usage.free)} free / {human(usage.total)}"
    except OSError:
        disk = "?"
    cpu = os.cpu_count() or 0
    try:
        up = int(float(Path("/proc/uptime").read_text().split()[0]))
        uptime = f"{up // 3600}h {(up % 3600) // 60}m"
    except Exception:  # noqa: BLE001
        uptime = "?"
    text = (
        f"🖥 SYSTEM\n"
        f"host: {os.uname().nodename}\n"
        f"os: {os.uname().sysname} {os.uname().release}\n"
        f"python: {sys.version.split()[0]}\n"
        f"cpu: {cpu} core\n"
        f"disk (cwd): {disk}\n"
        f"uptime: {uptime}\n"
        f"cwd: {cwd}\n"
        f"sessions live: {sum(1 for s in SESSIONS.values() if s.alive)}/{len(SESSIONS)}"
    )
    await reply_block(update, text)


async def cmd_restart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return await deny(update)
    await reply(update, "♻️ bot restart ho raha hai (5-10 sec)…")
    await asyncio.sleep(0.7)
    try:
        os.execv(sys.executable, [sys.executable] + sys.argv)
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ restart fail: {e}  (systemd ho to khud restart ho jaayega)")


# ===============================================================
# TEXT / FILES handlers
# ===============================================================

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    text = (update.message.text or "").strip()
    if not text:
        return
    try:
        sess = ensure_session(update.effective_chat.id)
        sess.run_line(text)
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ {e}")


async def on_unknown_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Bot command nahi mila -> seedha shell line maan lo.
    (Linux me har path / se shuru hota hai, isliye /home/x.py bhi chalna chahiye.)"""
    if not authorized(update):
        return
    text = (update.message.text or "").strip()
    if not text:
        return
    try:
        sess = ensure_session(update.effective_chat.id)
        sess.run_line(text)
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ {e}")


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    doc = update.message.document
    if not doc:
        return
    if doc.file_size and doc.file_size > MAX_UPLOAD:
        return await reply(
            update,
            f"❌ {human(doc.file_size)} — Telegram bot sirf {human(MAX_UPLOAD)} tak "
            f"download kar sakta hai. Bada file wget/curl se machine pe lo.",
        )
    sess = ensure_session(update.effective_chat.id)
    base = sess.cwd_now()
    name = Path(doc.file_name or f"file_{int(time.time())}").name
    try:
        dest = resolve_path(name, base)
    except Exception as e:  # noqa: BLE001
        return await reply(update, f"❌ {e}")

    try:
        await reply(update, f"⏳ aa raha: {name}")
        tg_file = await doc.get_file()
        await tg_file.download_to_drive(custom_path=str(dest))
    except Exception as e:  # noqa: BLE001
        return await reply(update, f"❌ upload error: {e}")

    msg = f"✅ saved: {dest}\n({human(dest.stat().st_size)})"
    if name.lower().endswith(".zip"):
        target_dir = dest.with_suffix("")
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            safe_extract(dest, target_dir)
            msg += f"\n📦 unzip: {target_dir}"
        except Exception as e:  # noqa: BLE001
            msg += f"\n⚠️ unzip nahi hua: {e}"
    await reply(update, msg + "\n\nwapas lene ke liye: /get " + str(dest))


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    sess = ensure_session(update.effective_chat.id)
    base = sess.cwd_now()
    name = f"photo_{int(time.time())}.jpg"
    try:
        dest = resolve_path(name, base)
        tg_file = await update.message.photo[-1].get_file()
        await tg_file.download_to_drive(custom_path=str(dest))
        await reply(update, f"🖼 saved: {dest}\n/get {dest} se wapas mil jaayega")
    except Exception as e:  # noqa: BLE001
        await reply(update, f"❌ {e}")


# ===============================================================
# MAIN
# ===============================================================

async def post_init(app: Application):
    global BOT
    BOT = app.bot
    try:
        await BOT.set_my_commands(BOT_COMMANDS)
    except Exception as e:  # noqa: BLE001
        log.warning("set_my_commands: %s", e)
    me = await BOT.get_me()
    log.info("bot @%s ready | workdir=%s sandbox=%s owners=%s",
             me.username, WORKDIR, SANDBOX, OWNER_IDS)


async def post_shutdown(app: Application):
    for sess in list(SESSIONS.values()):
        try:
            await kill_session(sess)
        except Exception:  # noqa: BLE001
            pass


def main():
    if not BOT_TOKEN:
        print("BOT_TOKEN env var missing. Example:")
        print("  export BOT_TOKEN='123456:ABC...'")
        print("  export OWNER_ID='123456789'")
        print("  python3 remot_bot_v3.py")
        sys.exit(1)
    if not OWNER_IDS:
        print("OWNER_ID env var missing (apna numeric telegram id). /id se pata chalega.")
        print("  export OWNER_ID='123456789'")
        sys.exit(1)

    log.info("WORKDIR=%s  SHELL=%s  SANDBOX=%s", WORKDIR, SHELL_BIN, SANDBOX)

    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .concurrent_updates(True)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("ping", cmd_ping))

    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("sessions", cmd_sessions))
    app.add_handler(CommandHandler("processes", cmd_sessions))
    app.add_handler(CommandHandler("use", cmd_use))
    app.add_handler(CommandHandler("kill", cmd_kill))
    app.add_handler(CommandHandler("stop", cmd_kill))
    app.add_handler(CommandHandler("killall", cmd_killall))
    app.add_handler(CommandHandler("stopall", cmd_killall))

    app.add_handler(CommandHandler("sh", cmd_sh))
    app.add_handler(CommandHandler("input", cmd_sh))
    app.add_handler(CommandHandler("ctrlc", cmd_ctrlc))
    app.add_handler(CommandHandler("ctrld", cmd_ctrld))
    app.add_handler(CommandHandler("enter", cmd_enter))
    app.add_handler(CommandHandler("screen", cmd_screen))
    app.add_handler(CommandHandler("clear", cmd_clear))

    app.add_handler(CommandHandler("get", cmd_get))
    app.add_handler(CommandHandler("download", cmd_get))
    app.add_handler(CommandHandler("ls", cmd_ls))
    app.add_handler(CommandHandler("files", cmd_ls))
    app.add_handler(CommandHandler("pwd", cmd_pwd))
    app.add_handler(CommandHandler("cd", cmd_cd))
    app.add_handler(CommandHandler("tail", cmd_tail))
    app.add_handler(CommandHandler("logs", cmd_logs))
    app.add_handler(CommandHandler("rm", cmd_delete))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(CommandHandler("mkdir", cmd_mkdir))

    app.add_handler(CommandHandler("py", cmd_py))
    app.add_handler(CommandHandler("run", cmd_py))
    app.add_handler(CommandHandler("pip", cmd_pip))
    app.add_handler(CommandHandler("install", cmd_pip))
    app.add_handler(CommandHandler("pipreq", cmd_pipreq))
    app.add_handler(CommandHandler("installreq", cmd_pipreq))

    app.add_handler(CommandHandler("sysinfo", cmd_sysinfo))
    app.add_handler(CommandHandler("status", cmd_sysinfo))
    app.add_handler(CommandHandler("restart", cmd_restart))

    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.COMMAND, on_unknown_cmd))

    log.info("AURA Remote Runner v3 polling…")
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
