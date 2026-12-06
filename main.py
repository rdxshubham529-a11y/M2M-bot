import os
import re
import html
import json
import time
import random
import asyncio
import logging
import itertools
import inspect
import shutil
from collections import Counter

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, ErrorEvent
)
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest

from telethon import TelegramClient, utils
from telethon.tl.functions.messages import (
    ImportChatInviteRequest, CheckChatInviteRequest,
    SendReactionRequest, GetMessagesViewsRequest
)
from telethon.tl.functions.channels import JoinChannelRequest, LeaveChannelRequest
from telethon.tl.functions.photos import UploadProfilePhotoRequest, DeletePhotosRequest
from telethon.tl.functions.account import UpdateProfileRequest, UpdateStatusRequest
from telethon.tl.types import Channel, ReactionEmoji
from telethon.sessions import StringSession
from telethon.errors import (
    SessionPasswordNeededError, FloodWaitError, UserAlreadyParticipantError,
    PhoneCodeInvalidError, PhoneCodeExpiredError, PasswordHashInvalidError
)

from pytgcalls import PyTgCalls
from pytgcalls.types import MediaStream, GroupCallConfig

try:
    from pytgcalls.exceptions import NoActiveGroupCall, AlreadyJoinedError
except Exception:
    class NoActiveGroupCall(Exception):
        pass

    class AlreadyJoinedError(Exception):
        pass

# "Too many open files" fix: file-descriptor limit badha do (38+ accounts = bahut sockets/pipes)
try:
    import resource
    _soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    _target = 65535 if _hard == resource.RLIM_INFINITY else _hard
    if _soft < _target:
        resource.setrlimit(resource.RLIMIT_NOFILE, (_target, _hard))
except Exception:
    pass

logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("vcbot")

# ================= CONFIG =================
# NAYE VALUES YAHAN DAALO (purane leak ho chuke hain - BotFather se /revoke karo)
BOT_TOKEN = os.getenv("BOT_TOKEN", "9012263992:AAH7CzwNylP4eS6kfpwJv6oISkW1ZIY6vL8")
API_ID = int(os.getenv("API_ID", "38438132"))
API_HASH = os.getenv("API_HASH", "ac646fab0b3b0386eef893ada5fdbbc4")
OWNER_ID = int(os.getenv("OWNER_ID", "6951708653"))
ADMINS_FILE = "admins.json"
SESSIONS_FILE = "sessions.txt"
TMP_DIR = "tmp_media"
os.makedirs(TMP_DIR, exist_ok=True)

CONC_JOIN = 20
CONC_VC = 20
CONC_ACTION = 20
CONC_PROFILE = 3
OP_TIMEOUT = 60
ONLINE_EVERY = 25
VC_GUARD_EVERY = 10        # har 10 sec me check: koi account VC se gira to wapas join
LOOP_SECONDS = 3 * 3600    # recording ki loop-file kitni lambi banni hai (3 ghante)

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# ================= GLOBAL STATE =================
clients: dict = {}
client_locks: dict = {}
dead_sessions: set = set()
me_cache: dict = {}
calls: dict = {}
call_locks: dict = {}
vc_sessions: dict = {}
vc_targets: dict = {}      # (sess, chat_id) -> {path, fails, next}  (jab tak LEAVE VC na dabao)
vc_rejoin_locks: dict = {}
entity_cache: dict = {}
login_clients: dict = {}
bg_tasks: set = set()
jobs: dict = {}
_job_ids = itertools.count(1)
sessions_lock = asyncio.Lock()


class DeadSession(Exception):
    pass


class NotMember(Exception):
    pass


class Form(StatesGroup):
    phone = State()
    otp = State()
    password = State()
    invite_link = State()
    join_count = State()
    leave_channel = State()
    leave_count = State()
    vc_link = State()
    vc_recording = State()
    refill_link = State()
    refill_count = State()
    reset_confirm = State()
    reaction_data = State()
    views_data = State()
    delete_number = State()
    add_admin = State()
    remove_admin = State()
    dp_photo = State()
    profile_name = State()


# ================= HELPERS =================
def load_admins():
    if os.path.exists(ADMINS_FILE):
        try:
            with open(ADMINS_FILE, "r") as f:
                return [str(x) for x in json.load(f)]
        except Exception:
            return []
    return []


def save_admins(data):
    with open(ADMINS_FILE, "w") as f:
        json.dump(data, f, indent=4)


def is_admin(uid):
    return uid == OWNER_ID or str(uid) in load_admins()


def load_sessions():
    if not os.path.exists(SESSIONS_FILE):
        return []
    with open(SESSIONS_FILE, "r") as f:
        return [l.strip() for l in f if l.strip()]


def save_sessions(sessions):
    tmp = SESSIONS_FILE + ".tmp"
    with open(tmp, "w") as f:
        for s in sessions:
            f.write(f"{s}\n")
    os.replace(tmp, SESSIONS_FILE)


def btn(text, cb, style="primary", icon="✨"):
    kwargs = {"text": f"{icon} {text}", "callback_data": cb}
    if style:
        kwargs["style"] = style
    try:
        return InlineKeyboardButton(**kwargs)
    except Exception:
        kwargs.pop("style", None)
        return InlineKeyboardButton(**kwargs)


def back_btn(cb="main_menu"):
    try:
        return InlineKeyboardButton(text="🔙 BACK", callback_data=cb, style="danger")
    except Exception:
        return InlineKeyboardButton(text="🔙 BACK", callback_data=cb)


def back_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[back_btn()]])


async def safe_edit(m: Message, text: str, kb=None):
    try:
        await m.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return
        try:
            await m.answer(text, reply_markup=kb)
        except Exception:
            pass
    except Exception:
        pass


def spawn(coro):
    async def wrapper():
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Background job failed")
    t = asyncio.create_task(wrapper())
    bg_tasks.add(t)
    t.add_done_callback(bg_tasks.discard)
    return t


def fmt_errs(errs: Counter):
    if not errs:
        return ""
    top = ", ".join(f"{k}×{v}" for k, v in errs.most_common(3))
    return f"\n⚠️ <i>Reasons: {html.escape(top)}</i>"


def chunk_lines(lines, limit=3800):
    out, cur = [], ""
    for ln in lines:
        if len(cur) + len(ln) + 1 > limit:
            out.append(cur)
            cur = ""
        cur += ln + "\n"
    if cur:
        out.append(cur)
    return out


def pick(sessions, text):
    """'all' / number -> random subset of sessions. None = invalid."""
    t = (text or "").strip().lower()
    if t in ("all", "sab", "saare", "0", ""):
        return list(sessions)
    if t.isdigit():
        return random.sample(sessions, min(int(t), len(sessions)))
    return None


# ================= LINK PARSER =================
def parse_target(text: str):
    t = (text or "").strip()
    if not t:
        return None, None
    m = re.search(r"tg://join\?invite=([\w-]+)", t)
    if m:
        return "invite", m.group(1)
    m = re.search(r"(?:t\.me|telegram\.me|telegram\.dog)/(?:\+|joinchat/)([\w-]+)", t)
    if m:
        return "invite", m.group(1)
    m = re.search(r"(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,})", t)
    if m:
        return "public", m.group(1)
    if t.startswith("@") and re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,}", t):
        return "public", t[1:]
    if re.fullmatch(r"-?\d{5,}", t):
        return "id", int(t)
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,}", t):
        return "public", t
    return None, None


def parse_post(s: str):
    """Returns (kind, val, msg_id). Supports:
       https://t.me/username/123        (public)
       https://t.me/c/123456/78         (private, accounts must be members)
       https://t.me/+HASH#78            (private invite + msg id -> will join first)
       @username#78 / link (no msg id -> latest post)"""
    s = (s or "").strip()
    m = re.search(r"(?:t\.me|telegram\.me)/c/(\d+)/(\d+)", s)
    if m:
        return "id", int("-100" + m.group(1)), int(m.group(2))
    m = re.search(r"(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,})/(\d+)", s)
    if m and m.group(1).lower() not in ("joinchat", "c", "s"):
        return "public", m.group(1), int(m.group(2))
    mid = None
    m = re.search(r"#(\d+)\s*$", s)
    if m:
        mid = int(m.group(1))
        s = s[:m.start()]
    kind, val = parse_target(s)
    return kind, val, mid


# ================= JOB CONTROL =================
class JobCtl:
    def __init__(self):
        self.id = next(_job_ids)
        self.stopped = False
        self.tasks = []
        jobs[self.id] = self

    @property
    def kb(self):
        return InlineKeyboardMarkup(inline_keyboard=[
            [btn("STOP (RUKO)", f"stop_job:{self.id}", "danger", "🛑")]
        ])


class JobResult:
    def __init__(self, total):
        self.total = total
        self.ok = 0
        self.fail = 0
        self.skipped = 0
        self.errs = Counter()
        self.stopped = False

    def head(self):
        return "🛑 <b>STOP kiya gaya</b>\n" if self.stopped else ""

    def text(self, title):
        s = f"{self.head()}✅ <b>{title} complete</b>\n━━━━━━━━━━━━━━\n"
        s += f"📊 Total: {self.total}\n✅ Success: {self.ok}\n❌ Failed: {self.fail}\n"
        if self.skipped:
            s += f"⏭️ Skipped: {self.skipped}\n"
        return s + fmt_errs(self.errs)


@dp.callback_query(F.data.startswith("stop_job:"))
async def cb_stop_job(call: CallbackQuery):
    try:
        jid = int(call.data.split(":")[1])
    except Exception:
        return await call.answer()
    ctl = jobs.get(jid)
    if ctl is None:
        return await call.answer("Ye kaam pehle hi khatam ho chuka hai.", show_alert=True)
    ctl.stopped = True
    for t in ctl.tasks:
        if not t.done():
            t.cancel()
    await call.answer("🛑 Ruk raha hai...")


# ================= CLIENT POOL =================
async def get_client(sess: str) -> TelegramClient:
    if sess in dead_sessions:
        raise DeadSession("DeadSession")
    cl = clients.get(sess)
    if cl is not None and cl.is_connected():
        return cl
    lock = client_locks.setdefault(sess, asyncio.Lock())
    async with lock:
        cl = clients.get(sess)
        if cl is not None and cl.is_connected():
            return cl
        if cl is None:
            cl = TelegramClient(
                StringSession(sess), API_ID, API_HASH,
                connection_retries=3, retry_delay=1, request_retries=3,
                auto_reconnect=True, flood_sleep_threshold=30,
            )
        await asyncio.wait_for(cl.connect(), 25)
        if not await cl.is_user_authorized():
            try:
                await cl.disconnect()
            except Exception:
                pass
            clients.pop(sess, None)
            dead_sessions.add(sess)
            raise DeadSession("DeadSession")
        clients[sess] = cl
        return cl


async def get_me_cached(sess: str):
    if sess in me_cache:
        return me_cache[sess]
    cl = await get_client(sess)
    me = await asyncio.wait_for(cl.get_me(), 20)
    me_cache[sess] = me
    return me


async def set_online(cl):
    try:
        await asyncio.wait_for(cl(UpdateStatusRequest(offline=False)), 15)
        return True
    except Exception as e:
        log.warning("set_online fail: %r", e)
        return False


async def drop_session_runtime(sess: str):
    for k in [k for k in vc_targets if k[0] == sess]:
        vc_targets.pop(k, None)
    for chat_id, cp in list(vc_sessions.get(sess, {}).items()):
        try:
            await asyncio.wait_for(cp.leave_call(chat_id), 10)
        except Exception:
            pass
    vc_sessions.pop(sess, None)
    calls.pop(sess, None)
    cl = clients.pop(sess, None)
    if cl:
        try:
            await cl.disconnect()
        except Exception:
            pass
    me_cache.pop(sess, None)
    dead_sessions.discard(sess)
    for k in [k for k in entity_cache if k[0] == sess]:
        entity_cache.pop(k, None)


async def warmup():
    sem = asyncio.Semaphore(10)

    async def one(s):
        async with sem:
            try:
                cl = await get_client(s)
                await set_online(cl)
                try:
                    await asyncio.wait_for(get_call(s, cl), 40)
                except Exception as e:
                    log.warning("VC engine pre-start fail: %r", e)
            except Exception:
                pass

    sessions = load_sessions()
    if sessions:
        await asyncio.gather(*(one(s) for s in sessions))
        print(f"Warmup done: {len(clients)}/{len(sessions)} accounts connected, {len(calls)} VC ready")


async def monitor():
    while True:
        await asyncio.sleep(60)
        try:
            sem = asyncio.Semaphore(20)

            async def one(cl):
                async with sem:
                    if not cl.is_connected():
                        try:
                            await asyncio.wait_for(cl.connect(), 20)
                            await set_online(cl)
                        except Exception:
                            pass

            await asyncio.gather(*(one(c) for c in list(clients.values())), return_exceptions=True)
        except Exception:
            log.exception("monitor error")


async def keep_online():
    await asyncio.sleep(20)
    while True:
        try:
            sem = asyncio.Semaphore(20)

            async def one(cl):
                async with sem:
                    if cl.is_connected():
                        await set_online(cl)
                    else:
                        try:
                            await asyncio.wait_for(cl.connect(), 20)
                            await set_online(cl)
                        except Exception:
                            pass

            await asyncio.gather(*(one(c) for c in list(clients.values())))
        except Exception:
            log.exception("keep_online error")
        await asyncio.sleep(ONLINE_EVERY)


# ================= PARALLEL JOB RUNNER =================
async def run_job(status: Message, title: str, sessions, worker, ctl: JobCtl,
                  conc=8, timeout=OP_TIMEOUT) -> JobResult:
    total = len(sessions)
    res = JobResult(total)
    try:
        if total == 0:
            return res
        if ctl.stopped:
            res.stopped = True
            res.skipped = total
            return res

        sem = asyncio.Semaphore(conc)

        async def one(sess):
            async with sem:
                try:
                    cl = await get_client(sess)
                    await asyncio.wait_for(worker(cl, sess), timeout)
                    return True, None
                except FloodWaitError as e:
                    return False, f"FloodWait {e.seconds}s"
                except asyncio.TimeoutError:
                    return False, "Timeout"
                except Exception as e:
                    return False, type(e).__name__

        tasks = [asyncio.create_task(one(s)) for s in sessions]
        ctl.tasks = tasks
        if ctl.stopped:
            for t in tasks:
                t.cancel()

        last, done = 0.0, 0
        for fut in asyncio.as_completed(tasks):
            try:
                ok, err = await fut
            except asyncio.CancelledError:
                if ctl.stopped:
                    res.skipped += 1
                    done += 1
                    continue
                raise
            done += 1
            if ok:
                res.ok += 1
            else:
                res.fail += 1
                res.errs[err] += 1
            now = time.monotonic()
            if now - last > 2 and done < total and not ctl.stopped:
                last = now
                await safe_edit(status, f"⏳ <b>{title}</b>\n{done}/{total} • "
                                        f"✅ {res.ok} • ❌ {res.fail}", ctl.kb)
        res.stopped = ctl.stopped
        return res
    finally:
        for t in ctl.tasks:
            if not t.done():
                t.cancel()
        jobs.pop(ctl.id, None)


async def launch(msg: Message, title: str, sessions, worker, conc=8, timeout=OP_TIMEOUT):
    """Starts a background job and reports the result."""
    if not sessions:
        return await msg.answer("❌ Koi account nahi hai.", reply_markup=back_kb())
    ctl = JobCtl()
    status = await msg.answer(f"⏳ <b>{title}</b>\n0/{len(sessions)}", reply_markup=ctl.kb)

    async def go():
        res = await run_job(status, title, sessions, worker, ctl, conc, timeout)
        await safe_edit(status, res.text(title), back_kb())

    spawn(go())


# ================= TELEGRAM ACTIONS =================
async def resolve_entity(cl, sess, kind, val):
    key = (sess, kind, val)
    if key in entity_cache:
        return entity_cache[key]
    if kind == "public":
        ent = await cl.get_entity(val)
    elif kind == "id":
        try:
            ent = await cl.get_entity(val)
        except ValueError:
            await cl.get_dialogs(limit=300)
            ent = await cl.get_entity(val)
    elif kind == "invite":
        info = await cl(CheckChatInviteRequest(val))
        ent = getattr(info, "chat", None)
        if ent is None:
            raise NotMember("NotMember")
    else:
        raise ValueError("BadLink")
    entity_cache[key] = ent
    return ent


async def join_chat(cl, sess, kind, val):
    key = (sess, "joined", kind, val)
    if key in entity_cache:
        return entity_cache[key]
    if kind == "invite":
        try:
            upd = await cl(ImportChatInviteRequest(val))
            ent = upd.chats[0]
        except UserAlreadyParticipantError:
            ent = await resolve_entity(cl, sess, "invite", val)
    elif kind == "public":
        ent = await resolve_entity(cl, sess, "public", val)
        if isinstance(ent, Channel):
            try:
                await cl(JoinChannelRequest(ent))
            except UserAlreadyParticipantError:
                pass
    else:
        ent = await resolve_entity(cl, sess, kind, val)
    entity_cache[key] = ent
    return ent


async def access_chat(cl, sess, kind, val):
    """PUBLIC -> bina join kiye entity. PRIVATE invite -> pehle join. ID -> member hona chahiye."""
    if kind == "invite":
        return await join_chat(cl, sess, kind, val)
    return await resolve_entity(cl, sess, kind, val)


def clear_cache(sess, val):
    for k in [k for k in entity_cache if k[0] == sess and k[-1] == val]:
        entity_cache.pop(k, None)


async def is_member(cl, sess, kind, val) -> bool:
    try:
        if kind == "invite":
            info = await cl(CheckChatInviteRequest(val))
            return getattr(info, "chat", None) is not None
        ent = await resolve_entity(cl, sess, kind, val)
        await cl.get_permissions(ent, "me")
        return True
    except Exception:
        return False


async def leave_chat_entity(cl, ent):
    if isinstance(ent, Channel):
        await cl(LeaveChannelRequest(ent))
    else:
        await cl.delete_dialog(ent)


# ---------- VC engine ----------
PERMANENT_ERRS = {
    "DeadSession", "ChannelPrivateError", "UserBannedInChannelError",
    "InviteHashExpiredError", "InviteHashInvalidError", "ChatForbiddenError",
}


def make_stream(path):
    """Audio-only stream. Loop ffmpeg flag use nahi karte (wahi recording/auto-leave bug tha);
    loop ke liye lambi pre-built file + stream-end replay use hota hai."""
    if not path:
        return None
    try:
        return MediaStream(path, video_flags=MediaStream.Flags.IGNORE)
    except Exception:
        return MediaStream(path)


async def prep_loop_audio(src: str) -> str:
    """Recording ko ffmpeg se LOOP_SECONDS lambi file me repeat karke banata hai."""
    if not shutil.which("ffmpeg"):
        return src
    base = os.path.splitext(src)[0]
    for codec, ext in (("libopus", "ogg"), ("aac", "m4a"), ("libmp3lame", "mp3")):
        out = f"{base}_loop.{ext}"
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
               "-stream_loop", "-1", "-i", src, "-vn",
               "-c:a", codec, "-b:a", "48k", "-ar", "48000", "-ac", "2",
               "-t", str(LOOP_SECONDS), out]
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            rc = await asyncio.wait_for(proc.wait(), 600)
            if rc == 0 and os.path.exists(out) and os.path.getsize(out) > 1000:
                return out
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
        except Exception as e:
            log.warning("loop prep fail (%s): %r", codec, e)
    return src


async def in_call(cp, chat_id):
    """True = call me hai, False = nahi hai, None = pata nahi chala."""
    try:
        c = cp.calls
        if inspect.isawaitable(c):
            c = await c
        if isinstance(c, dict):
            return chat_id in c
    except Exception:
        pass
    try:
        await asyncio.wait_for(cp.played_time(chat_id), 10)
        return True
    except Exception as e:
        n = type(e).__name__
        if "NotInCall" in n or "NoActiveGroupCall" in n or "NoActive" in n:
            return False
    return None


def attach_handlers(sess, cp):
    """Stream khatam ho to turant dobara chala do (loop), call se bahar na jaye."""
    try:
        from pytgcalls import filters as fl

        @cp.on_update(fl.stream_end())
        async def _on_end(_, update):
            chat_id = getattr(update, "chat_id", None)
            if (sess, chat_id) in vc_targets:
                spawn(ensure_vc((sess, chat_id), force=True))
    except Exception as e:
        log.warning("stream_end handler attach fail: %r (guard loop phir bhi rejoin karega)", e)


async def get_call(sess, cl) -> PyTgCalls:
    cp = calls.get(sess)
    if cp is not None:
        return cp
    lock = call_locks.setdefault(sess, asyncio.Lock())
    async with lock:
        cp = calls.get(sess)
        if cp is None:
            cp = PyTgCalls(cl)
            attach_handlers(sess, cp)
            await cp.start()
            calls[sess] = cp
        return cp


async def vc_join_once(sess, cl, chat_id, path):
    cp = await get_call(sess, cl)
    stream = make_stream(path)
    try:
        await cp.play(chat_id, stream, GroupCallConfig(auto_start=False))
    except AlreadyJoinedError:
        if stream is not None:
            await cp.play(chat_id, stream)
    vc_sessions.setdefault(sess, {})[chat_id] = cp


async def ensure_vc(key, force=False):
    """Agar account VC se gir gaya (ya stream khatam hui) to wapas join + play."""
    tgt = vc_targets.get(key)
    if tgt is None:
        return
    sess, chat_id = key
    lock = vc_rejoin_locks.setdefault(key, asyncio.Lock())
    if lock.locked():
        return
    async with lock:
        if key not in vc_targets:
            return
        if not force and time.monotonic() < tgt.get("next", 0):
            return
        try:
            cl = await get_client(sess)
            cp = calls.get(sess) or await get_call(sess, cl)
            if not force:
                state = await in_call(cp, chat_id)
                if state is True:
                    tgt["fails"] = 0
                    vc_sessions.setdefault(sess, {})[chat_id] = cp
                    return
                if state is None:
                    return
                vc_sessions.get(sess, {}).pop(chat_id, None)
            await asyncio.wait_for(vc_join_once(sess, cl, chat_id, tgt.get("path")), 60)
            tgt["fails"] = 0
            if key not in vc_targets:  # rejoin ke dauran LEAVE dabaya gaya
                try:
                    await asyncio.wait_for(cp.leave_call(chat_id), 10)
                except Exception:
                    pass
                vc_sessions.get(sess, {}).pop(chat_id, None)
        except FloodWaitError as e:
            tgt["next"] = time.monotonic() + e.seconds + 1
        except asyncio.CancelledError:
            raise
        except Exception as e:
            name = type(e).__name__
            if name in PERMANENT_ERRS:
                vc_targets.pop(key, None)
                vc_sessions.get(sess, {}).pop(chat_id, None)
                log.warning("VC target hata diya %s: %s", key, name)
                return
            tgt["fails"] = tgt.get("fails", 0) + 1
            tgt["next"] = time.monotonic() + min(60, 5 * tgt["fails"])


async def vc_guard():
    """Background watchdog: jab tak LEAVE VC na dabao, har account VC me bana rahe."""
    await asyncio.sleep(15)
    while True:
        try:
            keys = list(vc_targets.keys())
            if keys:
                sem = asyncio.Semaphore(CONC_VC)

                async def one(k):
                    async with sem:
                        await ensure_vc(k)

                await asyncio.gather(*(one(k) for k in keys), return_exceptions=True)
        except Exception:
            log.exception("vc_guard error")
        await asyncio.sleep(VC_GUARD_EVERY)


async def leave_all_vc():
    keys = set(vc_targets.keys())
    keys |= {(s, cid) for s, d in vc_sessions.items() for cid in d}
    vc_targets.clear()  # PEHLE targets hatao taaki guard wapas join na kare
    if not keys:
        return 0

    async def one(sess, cid):
        cp = calls.get(sess)
        if cp is None:
            return 0
        try:
            await asyncio.wait_for(cp.leave_call(cid), 15)
            return 1
        except Exception:
            return 0

    res = await asyncio.gather(*(one(s, c) for s, c in keys))
    vc_sessions.clear()
    return sum(res)


# ================= MIDDLEWARE =================
class AdminOnly(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user is not None and is_admin(user.id):
            return await handler(event, data)
        try:
            if isinstance(event, CallbackQuery):
                await event.answer("🚫 Not authorized", show_alert=True)
            elif isinstance(event, Message):
                await event.answer("🚫 You are not authorized.")
        except Exception:
            pass


dp.message.outer_middleware(AdminOnly())
dp.callback_query.outer_middleware(AdminOnly())


@dp.errors()
async def on_error(event: ErrorEvent):
    log.error("Handler error: %r", event.exception)
    return True


# ================= MAIN PANEL =================
def build_panel():
    sessions = load_sessions()
    active_vc = sum(len(d) for d in vc_sessions.values())
    text = (
        f"🤖 <b>JOIN / LEAVE & VC PRO</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 <b>Accounts:</b> {len(sessions)} (🟢 {len(clients)} online)\n"
        f"🎙️ <b>Active VC:</b> {active_vc}\n"
        f"⚡ <b>Auto Monitor:</b> Active 🟢\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 <b>SELECT AN OPTION:</b>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn("ADD ACCOUNT", "add_account", "primary", "➕")],
        [btn("JOIN CHANNEL", "join_channel", "success", "🚀"),
         btn("LEAVE CHAT", "leave_chat", "danger", "🪂")],
        [btn("JOIN VC", "join_vc", "success", "🎙️"),
         btn("LEAVE VC", "leave_vc", "danger", "🔴")],
        [btn("REFILL LINK", "refill", "primary", "🔗")],
        [btn("DP + NAAM CHANGE", "change_dp", "primary", "🖼️"),
         btn("DP RESET", "reset_dp", "danger", "🔁")],
        [btn("REACTION", "reaction", "success", "👍"),
         btn("VIEWS", "views", "primary", "👁️")],
        [btn("SAARE ACCOUNTS", "list_all", "primary", "📋"),
         btn("DELETE ACCOUNT", "delete_acc", "danger", "🗑️")],
        [btn("ADD ADMIN", "add_admin", None, "👑"),
         btn("REMOVE ADMIN", "remove_admin", None, "❌")],
        [btn("ADMIN LIST", "admin_list", "primary", "📋")],
    ])
    return text, kb


async def drop_login(uid):
    item = login_clients.pop(uid, None)
    if item:
        try:
            await item[0].disconnect()
        except Exception:
            pass


@dp.message(CommandStart())
@dp.message(Command("admin"))
async def cmd_start(msg: Message, state: FSMContext):
    await state.clear()
    await drop_login(msg.from_user.id)
    text, kb = build_panel()
    await msg.answer(text, reply_markup=kb)


@dp.callback_query(F.data == "main_menu")
async def cb_main_menu(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.clear()
    await drop_login(call.from_user.id)
    text, kb = build_panel()
    await safe_edit(call.message, text, kb)


async def ask(call: CallbackQuery, state: FSMContext, st, text):
    await call.answer()
    await state.clear()
    await state.set_state(st)
    await safe_edit(call.message, text, back_kb())


# ================= ADD ACCOUNT =================
@dp.callback_query(F.data == "add_account")
async def cb_add_account(call: CallbackQuery, state: FSMContext):
    await ask(call, state, Form.phone,
              "📱 <b>Phone number bhejo</b> (country code ke saath)\nExample: <code>+919876543210</code>")


@dp.message(StateFilter(Form.phone))
async def h_phone(msg: Message, state: FSMContext):
    phone = "+" + re.sub(r"\D", "", msg.text or "")
    if len(phone) < 8:
        return await msg.answer("❌ Galat number. Dobara bhejo.", reply_markup=back_kb())
    await drop_login(msg.from_user.id)
    cl = TelegramClient(StringSession(), API_ID, API_HASH)
    try:
        await asyncio.wait_for(cl.connect(), 25)
        sent = await cl.send_code_request(phone)
    except Exception as e:
        try:
            await cl.disconnect()
        except Exception:
            pass
        return await msg.answer(f"❌ Code nahi bhej paya: <code>{html.escape(type(e).__name__)}</code>",
                                reply_markup=back_kb())
    login_clients[msg.from_user.id] = (cl, phone, sent.phone_code_hash)
    await state.set_state(Form.otp)
    await msg.answer("🔑 <b>OTP bhejo</b>\nSpace ke saath likho taaki Telegram block na kare: "
                     "<code>1 2 3 4 5</code>", reply_markup=back_kb())


async def finish_login(uid, cl, msg: Message, state: FSMContext):
    sess = cl.session.save()
    async with sessions_lock:
        sessions = load_sessions()
        if sess not in sessions:
            sessions.append(sess)
            save_sessions(sessions)
    login_clients.pop(uid, None)
    clients[sess] = cl
    dead_sessions.discard(sess)
    try:
        me = await cl.get_me()
        me_cache[sess] = me
        name = html.escape(utils.get_display_name(me))
    except Exception:
        name = "Account"
    await set_online(cl)
    spawn(get_call(sess, cl))
    await state.clear()
    await msg.answer(f"✅ <b>{name}</b> add ho gaya!\nTotal accounts: {len(load_sessions())}",
                     reply_markup=back_kb())


@dp.message(StateFilter(Form.otp))
async def h_otp(msg: Message, state: FSMContext):
    item = login_clients.get(msg.from_user.id)
    if not item:
        await state.clear()
        return await msg.answer("❌ Session expire. /start se dobara karo.")
    cl, phone, hsh = item
    code = re.sub(r"\D", "", msg.text or "")
    try:
        await cl.sign_in(phone, code, phone_code_hash=hsh)
    except SessionPasswordNeededError:
        await state.set_state(Form.password)
        return await msg.answer("🔒 <b>2-Step password bhejo</b>", reply_markup=back_kb())
    except PhoneCodeInvalidError:
        return await msg.answer("❌ OTP galat. Dobara bhejo.", reply_markup=back_kb())
    except PhoneCodeExpiredError:
        await drop_login(msg.from_user.id)
        await state.clear()
        return await msg.answer("⌛ OTP expire ho gaya. /start se dobara karo.")
    except Exception as e:
        await drop_login(msg.from_user.id)
        await state.clear()
        return await msg.answer(f"❌ Login fail: <code>{html.escape(type(e).__name__)}</code>")
    await finish_login(msg.from_user.id, cl, msg, state)


@dp.message(StateFilter(Form.password))
async def h_password(msg: Message, state: FSMContext):
    item = login_clients.get(msg.from_user.id)
    if not item:
        await state.clear()
        return await msg.answer("❌ Session expire. /start se dobara karo.")
    cl = item[0]
    try:
        await cl.sign_in(password=msg.text or "")
    except PasswordHashInvalidError:
        return await msg.answer("❌ Password galat. Dobara bhejo.", reply_markup=back_kb())
    except Exception as e:
        await drop_login(msg.from_user.id)
        await state.clear()
        return await msg.answer(f"❌ Login fail: <code>{html.escape(type(e).__name__)}</code>")
    try:
        await msg.delete()
    except Exception:
        pass
    await finish_login(msg.from_user.id, cl, msg, state)


# ================= JOIN CHANNEL =================
@dp.callback_query(F.data == "join_channel")
async def cb_join(call: CallbackQuery, state: FSMContext):
    await ask(call, state, Form.invite_link,
              "🚀 <b>Channel / Group link bhejo</b>\nPublic (@user / t.me/user) ya private invite (t.me/+xxxx)")


@dp.message(StateFilter(Form.invite_link))
async def h_join_link(msg: Message, state: FSMContext):
    kind, val = parse_target(msg.text)
    if not kind:
        return await msg.answer("❌ Link samajh nahi aaya. Dobara bhejo.", reply_markup=back_kb())
    await state.update_data(kind=kind, val=val)
    await state.set_state(Form.join_count)
    await msg.answer(f"👥 Kitne accounts join karein? (total {len(load_sessions())})\n"
                     f"Number bhejo ya <code>all</code>", reply_markup=back_kb())


@dp.message(StateFilter(Form.join_count))
async def h_join_count(msg: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    sel = pick(load_sessions(), msg.text)
    if sel is None:
        return await msg.answer("❌ Number ya 'all' bhejo.", reply_markup=back_kb())
    kind, val = d["kind"], d["val"]

    async def worker(cl, sess):
        await join_chat(cl, sess, kind, val)

    await launch(msg, "Joining", sel, worker, CONC_JOIN)


# ================= LEAVE CHAT =================
@dp.callback_query(F.data == "leave_chat")
async def cb_leave(call: CallbackQuery, state: FSMContext):
    await ask(call, state, Form.leave_channel, "🪂 <b>Kis chat ka link/@username/ID bhejo jisse leave karna hai</b>")


@dp.message(StateFilter(Form.leave_channel))
async def h_leave_link(msg: Message, state: FSMContext):
    kind, val = parse_target(msg.text)
    if not kind:
        return await msg.answer("❌ Link samajh nahi aaya.", reply_markup=back_kb())
    await state.update_data(kind=kind, val=val)
    await state.set_state(Form.leave_count)
    await msg.answer("👥 Kitne accounts leave karein? Number ya <code>all</code>", reply_markup=back_kb())


@dp.message(StateFilter(Form.leave_count))
async def h_leave_count(msg: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    sel = pick(load_sessions(), msg.text)
    if sel is None:
        return await msg.answer("❌ Number ya 'all' bhejo.", reply_markup=back_kb())
    kind, val = d["kind"], d["val"]

    async def worker(cl, sess):
        ent = await resolve_entity(cl, sess, kind, val)
        await leave_chat_entity(cl, ent)
        clear_cache(sess, val)

    await launch(msg, "Leaving", sel, worker, CONC_JOIN)


# ================= JOIN VC =================
@dp.callback_query(F.data == "join_vc")
async def cb_join_vc(call: CallbackQuery, state: FSMContext):
    await ask(call, state, Form.vc_link,
              "🎙️ <b>Group/Channel link bhejo jiska VC join karna hai</b>\n"
              "Public = bina join, Private invite = pehle join phir VC.")


@dp.message(StateFilter(Form.vc_link))
async def h_vc_link(msg: Message, state: FSMContext):
    kind, val = parse_target(msg.text)
    if not kind:
        return await msg.answer("❌ Link samajh nahi aaya.", reply_markup=back_kb())
    await state.update_data(kind=kind, val=val)
    await state.set_state(Form.vc_recording)
    await msg.answer("🎧 <b>Voice / audio file bhejo</b> jo VC me loop me chalegi.\n"
                     "Recording nahi dena to <code>skip</code> likho: accounts bina audio ke VC me aa jayenge.",
                     reply_markup=back_kb())


async def start_vc(msg: Message, d: dict, path):
    kind, val = d["kind"], d["val"]

    async def worker(cl, sess):
        ent = await access_chat(cl, sess, kind, val)  # public = bina join, private = pehle join
        chat_id = utils.get_peer_id(ent)
        key = (sess, chat_id)
        # pehle hi target bana do: join fail bhi ho (timeout/flood) to guard baad me join karwa dega
        vc_targets[key] = {"path": path, "fails": 0, "next": 0}
        try:
            await vc_join_once(sess, cl, chat_id, path)
        except Exception as e:
            if type(e).__name__ in PERMANENT_ERRS or isinstance(e, NoActiveGroupCall):
                vc_targets.pop(key, None)
            raise

    await launch(msg, "Joining VC", load_sessions(), worker, CONC_VC, timeout=90)


@dp.message(StateFilter(Form.vc_recording), F.voice | F.audio | F.document | F.video)
async def h_vc_audio(msg: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    media = msg.voice or msg.audio or msg.video or msg.document
    ext = os.path.splitext(getattr(media, "file_name", "") or "")[1] or (".ogg" if msg.voice else ".mp3")
    path = os.path.abspath(os.path.join(TMP_DIR, f"vc_{int(time.time())}{ext}"))
    try:
        await bot.download(media, destination=path)
    except Exception as e:
        return await msg.answer(f"❌ File download fail: {html.escape(type(e).__name__)}", reply_markup=back_kb())
    wait = await msg.answer("⏳ Recording ko loop ke liye taiyaar kar raha hoon...")
    path = await prep_loop_audio(path)
    try:
        await wait.delete()
    except Exception:
        pass
    await start_vc(msg, d, path)


@dp.message(StateFilter(Form.vc_recording))
async def h_vc_skip(msg: Message, state: FSMContext):
    if (msg.text or "").strip().lower() not in ("skip", "no", "nahi", "na", "-"):
        return await msg.answer("❌ Audio file bhejo ya <code>skip</code> likho.", reply_markup=back_kb())
    d = await state.get_data()
    await state.clear()
    await start_vc(msg, d, None)


@dp.callback_query(F.data == "leave_vc")
async def cb_leave_vc(call: CallbackQuery):
    await call.answer("Leaving...")
    n = await leave_all_vc()
    await safe_edit(call.message, f"🔴 <b>{n}</b> account(s) VC se nikal gaye.", back_kb())


# ================= REFILL =================
@dp.callback_query(F.data == "refill")
async def cb_refill(call: CallbackQuery, state: FSMContext):
    await ask(call, state, Form.refill_link,
              "🔗 <b>Refill:</b> jo link doge usi link se accounts join honge\n"
              "(public @user / t.me/user ya private t.me/+xxxx)")


@dp.message(StateFilter(Form.refill_link))
async def h_refill_link(msg: Message, state: FSMContext):
    kind, val = parse_target(msg.text)
    if not kind:
        return await msg.answer("❌ Link samajh nahi aaya.", reply_markup=back_kb())
    await state.update_data(kind=kind, val=val)
    await state.set_state(Form.refill_count)
    await msg.answer("🎯 Is link se kitne <b>naye</b> accounts join karwane hain? Number ya <code>all</code>\n"
                     "(jo pehle se member hain unhe skip kiya jayega)", reply_markup=back_kb())


@dp.message(StateFilter(Form.refill_count))
async def h_refill_count(msg: Message, state: FSMContext):
    d = await state.get_data()
    t = (msg.text or "").strip().lower()
    if not (t.isdigit() or t in ("all", "sab", "saare")):
        return await msg.answer("❌ Number ya 'all' bhejo.", reply_markup=back_kb())
    await state.clear()
    kind, val = d["kind"], d["val"]
    sessions = load_sessions()
    status = await msg.answer("🔍 Members check ho rahe hain...")

    async def go():
        sem = asyncio.Semaphore(CONC_ACTION)

        async def chk(s):
            async with sem:
                try:
                    cl = await get_client(s)
                    return s, await asyncio.wait_for(is_member(cl, s, kind, val), 30)
                except Exception:
                    return s, None

        results = await asyncio.gather(*(chk(s) for s in sessions))
        members = [s for s, r in results if r is True]
        outside = [s for s, r in results if r is False]
        sel = pick(outside, t)
        if not sel:
            return await safe_edit(status, f"⚠️ Koi naya account nahi mila. Pehle se {len(members)} member hain.",
                                   back_kb())

        async def worker(cl, sess):
            await join_chat(cl, sess, kind, val)

        ctl = JobCtl()
        await safe_edit(status, f"⏳ Refill: {len(sel)} accounts join ho rahe hain...", ctl.kb)
        res = await run_job(status, "Refill", sel, worker, ctl, CONC_JOIN)
        await safe_edit(status, res.text("Refill") + f"\n👥 Pehle member: {len(members)}", back_kb())

    spawn(go())


# ================= DP + NAME =================
@dp.callback_query(F.data == "change_dp")
async def cb_change_dp(call: CallbackQuery, state: FSMContext):
    await ask(call, state, Form.dp_photo, "🖼️ <b>Nayi DP (photo) bhejo</b>")


@dp.message(StateFilter(Form.dp_photo), F.photo)
async def h_dp_photo(msg: Message, state: FSMContext):
    path = os.path.abspath(os.path.join(TMP_DIR, f"dp_{int(time.time())}.jpg"))
    await bot.download(msg.photo[-1], destination=path)
    await state.update_data(path=path)
    await state.set_state(Form.profile_name)
    await msg.answer("✏️ <b>Naya naam bhejo</b> (naam nahi badalna to <code>-</code> bhejo)",
                     reply_markup=back_kb())


@dp.message(StateFilter(Form.dp_photo))
async def h_dp_bad(msg: Message):
    await msg.answer("❌ Photo bhejo.", reply_markup=back_kb())


@dp.message(StateFilter(Form.profile_name))
async def h_profile_name(msg: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    path = d["path"]
    name = (msg.text or "").strip()
    name = "" if name == "-" else name[:64]

    async def worker(cl, sess):
        f = await cl.upload_file(path)
        await cl(UploadProfilePhotoRequest(file=f))
        if name:
            await cl(UpdateProfileRequest(first_name=name, last_name=""))
        me_cache.pop(sess, None)

    await launch(msg, "DP + Naam", load_sessions(), worker, CONC_PROFILE, timeout=90)


@dp.callback_query(F.data == "reset_dp")
async def cb_reset_dp(call: CallbackQuery, state: FSMContext):
    await ask(call, state, Form.reset_confirm,
              "⚠️ Saare accounts ki <b>sab DP delete</b> ho jayengi.\nConfirm karne ke liye <code>YES</code> bhejo.")


@dp.message(StateFilter(Form.reset_confirm))
async def h_reset_confirm(msg: Message, state: FSMContext):
    await state.clear()
    if (msg.text or "").strip().upper() != "YES":
        return await msg.answer("❎ Cancel kiya.", reply_markup=back_kb())

    async def worker(cl, sess):
        photos = await cl.get_profile_photos("me")
        if photos:
            await cl(DeletePhotosRequest([utils.get_input_photo(p) for p in photos]))

    await launch(msg, "DP Reset", load_sessions(), worker, CONC_PROFILE)


# ================= REACTION =================
@dp.callback_query(F.data == "reaction")
async def cb_reaction(call: CallbackQuery, state: FSMContext):
    await ask(call, state, Form.reaction_data,
              "👍 <b>Format:</b> <code>POST_LINK | EMOJI | COUNT</code>\n\n"
              "Public: <code>https://t.me/channel/123 | 👍 | 50</code> (bina join)\n"
              "Private: <code>https://t.me/+AbCd#123 | ❤️ | all</code> (pehle join hoga)\n"
              "Private (already member): <code>https://t.me/c/12345/67 | 🔥 | 20</code>")


@dp.message(StateFilter(Form.reaction_data))
async def h_reaction(msg: Message, state: FSMContext):
    parts = [p.strip() for p in (msg.text or "").split("|")]
    if len(parts) < 2:
        return await msg.answer("❌ Format: <code>LINK | EMOJI | COUNT</code>", reply_markup=back_kb())
    kind, val, mid = parse_post(parts[0])
    emoji = parts[1]
    if not kind or not mid or not emoji:
        return await msg.answer("❌ Link me message ID chahiye (t.me/channel/123 ya invite#123).",
                                reply_markup=back_kb())
    sel = pick(load_sessions(), parts[2] if len(parts) > 2 else "all")
    if sel is None:
        return await msg.answer("❌ COUNT number ya 'all' hona chahiye.", reply_markup=back_kb())
    await state.clear()

    async def worker(cl, sess):
        ent = await access_chat(cl, sess, kind, val)
        await cl(SendReactionRequest(peer=ent, msg_id=mid, reaction=[ReactionEmoji(emoticon=emoji)]))

    await launch(msg, "Reaction", sel, worker, CONC_ACTION)


# ================= VIEWS =================
@dp.callback_query(F.data == "views")
async def cb_views(call: CallbackQuery, state: FSMContext):
    await ask(call, state, Form.views_data,
              "👁️ <b>Format:</b> <code>POST_LINK | COUNT</code>\n\n"
              "Public: <code>https://t.me/channel/123 | 100</code> (bina join)\n"
              "Latest post: <code>@channel | all</code>\n"
              "Private: <code>https://t.me/+AbCd#123 | all</code> (pehle join hoga)")


@dp.message(StateFilter(Form.views_data))
async def h_views(msg: Message, state: FSMContext):
    parts = [p.strip() for p in (msg.text or "").split("|")]
    kind, val, mid = parse_post(parts[0])
    if not kind:
        return await msg.answer("❌ Link samajh nahi aaya.", reply_markup=back_kb())
    sel = pick(load_sessions(), parts[1] if len(parts) > 1 else "all")
    if sel is None:
        return await msg.answer("❌ COUNT number ya 'all' hona chahiye.", reply_markup=back_kb())
    await state.clear()

    async def worker(cl, sess):
        ent = await access_chat(cl, sess, kind, val)
        ids = [mid]
        if mid is None:
            last = await cl.get_messages(ent, limit=1)
            if not last:
                raise ValueError("NoPosts")
            ids = [last[0].id]
        await cl(GetMessagesViewsRequest(peer=ent, id=ids, increment=True))

    await launch(msg, "Views", sel, worker, CONC_ACTION)


# ================= ACCOUNT LIST / DELETE =================
async def fetch_mes(sessions):
    sem = asyncio.Semaphore(15)

    async def one(s):
        async with sem:
            try:
                return await asyncio.wait_for(get_me_cached(s), 30)
            except Exception:
                return None

    return await asyncio.gather(*(one(s) for s in sessions))


@dp.callback_query(F.data == "list_all")
async def cb_list_all(call: CallbackQuery):
    await call.answer()
    sessions = load_sessions()
    if not sessions:
        return await safe_edit(call.message, "❌ Koi account nahi hai.", back_kb())
    await safe_edit(call.message, "⏳ List load ho rahi hai...")
    mes = await fetch_mes(sessions)
    lines = []
    for i, (s, me) in enumerate(zip(sessions, mes), 1):
        if me is None:
            lines.append(f"{i}. 🔴 <i>Dead / unreachable</i>")
        else:
            ph = f"+{me.phone}" if getattr(me, "phone", None) else "-"
            on = "🟢" if s in clients and clients[s].is_connected() else "🟡"
            lines.append(f"{i}. {on} {html.escape(utils.get_display_name(me))} • <code>{ph}</code>")
    chunks = chunk_lines(lines)
    for c in chunks[:-1]:
        await call.message.answer(c)
    await call.message.answer(chunks[-1], reply_markup=back_kb())


@dp.callback_query(F.data == "delete_acc")
async def cb_delete_acc(call: CallbackQuery, state: FSMContext):
    await ask(call, state, Form.delete_number,
              "🗑️ Account ka <b>phone number</b> ya <b>list number</b> bhejo (ya <code>dead</code> = saare dead accounts)")


@dp.message(StateFilter(Form.delete_number))
async def h_delete(msg: Message, state: FSMContext):
    await state.clear()
    t = (msg.text or "").strip().lower()
    sessions = load_sessions()
    mes = await fetch_mes(sessions)
    targets = []
    if t == "dead":
        targets = [s for s, me in zip(sessions, mes) if me is None]
    elif t.isdigit() and len(t) <= 4:
        i = int(t) - 1
        if 0 <= i < len(sessions):
            targets = [sessions[i]]
    else:
        digits = re.sub(r"\D", "", t)
        if digits:
            targets = [s for s, me in zip(sessions, mes) if me and getattr(me, "phone", None) == digits]
    if not targets:
        return await msg.answer("❌ Account nahi mila.", reply_markup=back_kb())
    async with sessions_lock:
        left = [s for s in load_sessions() if s not in targets]
        save_sessions(left)
    for s in targets:
        await drop_session_runtime(s)
    await msg.answer(f"🗑️ {len(targets)} account delete hua. Bache: {len(left)}", reply_markup=back_kb())


# ================= ADMIN MGMT =================
@dp.callback_query(F.data == "add_admin")
async def cb_add_admin(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        return await call.answer("Sirf owner kar sakta hai.", show_alert=True)
    await ask(call, state, Form.add_admin, "👑 Naye admin ki <b>numeric Telegram ID</b> bhejo")


@dp.message(StateFilter(Form.add_admin))
async def h_add_admin(msg: Message, state: FSMContext):
    await state.clear()
    t = (msg.text or "").strip()
    if not t.isdigit():
        return await msg.answer("❌ Sirf numeric ID.", reply_markup=back_kb())
    admins = load_admins()
    if t not in admins:
        admins.append(t)
        save_admins(admins)
    await msg.answer(f"✅ Admin added: <code>{t}</code>", reply_markup=back_kb())


@dp.callback_query(F.data == "remove_admin")
async def cb_remove_admin(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        return await call.answer("Sirf owner kar sakta hai.", show_alert=True)
    await ask(call, state, Form.remove_admin, "❌ Hatane wale admin ki <b>ID</b> bhejo")


@dp.message(StateFilter(Form.remove_admin))
async def h_remove_admin(msg: Message, state: FSMContext):
    await state.clear()
    t = (msg.text or "").strip()
    admins = load_admins()
    if t in admins:
        admins.remove(t)
        save_admins(admins)
        return await msg.answer(f"✅ Removed: <code>{t}</code>", reply_markup=back_kb())
    await msg.answer("❌ Ye ID admin list me nahi hai.", reply_markup=back_kb())


@dp.callback_query(F.data == "admin_list")
async def cb_admin_list(call: CallbackQuery):
    await call.answer()
    admins = load_admins()
    text = f"👑 <b>Owner:</b> <code>{OWNER_ID}</code>\n\n" + (
        "\n".join(f"• <code>{a}</code>" for a in admins) if admins else "Koi extra admin nahi.")
    await safe_edit(call.message, text, back_kb())


# ================= MAIN =================
async def main():
    if "PASTE" in BOT_TOKEN or not API_ID or not OWNER_ID:
        raise SystemExit("CONFIG me BOT_TOKEN, API_ID, API_HASH, OWNER_ID daalo.")
    asyncio.get_running_loop().set_exception_handler(
        lambda loop, ctx: log.error("Loop error: %s", ctx.get("message") or ctx.get("exception")))
    for f in os.listdir(TMP_DIR):  # purani temp files saaf
        try:
            os.remove(os.path.join(TMP_DIR, f))
        except Exception:
            pass
    await bot.delete_webhook(drop_pending_updates=True)
    spawn(warmup())
    spawn(monitor())
    spawn(keep_online())
    spawn(vc_guard())
    print("Bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
