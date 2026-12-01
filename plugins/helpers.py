import asyncio
import logging
import random
import re
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import parse_qs, unquote, urlsplit

from pyrogram import filters
from pyrogram.errors import ChannelInvalid, ChannelPrivate, FloodWait, PeerIdInvalid
from pyrogram.types import Message

from config import ALLOWED_USER_IDS, MAX_FLOOD_SLEEP, OWNER_ID
from storage import get_target, list_allowed_users, load_guard_state, save_guard_state

logger = logging.getLogger(__name__)

# --- TRANSFER SAFETY SETTINGS ---
MIN_DELAY = 0.3
MAX_DELAY = 0.8
FLOOD_MULTIPLIER = 1.3
MAX_FLOODS_PER_DAY = 3

_LOG_BUFFER: deque[str] = deque(maxlen=250)


class RingBufferHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            _LOG_BUFFER.append(self.format(record))
        except Exception:
            pass


def get_recent_logs(lines: int = 80) -> str:
    return "\n".join(list(_LOG_BUFFER)[-max(1, lines):]) or "(no logs recorded yet)"


def is_authorized_user(user_id: int | None) -> bool:
    if not user_id:
        return False
    uid = int(user_id)
    if uid == int(OWNER_ID) or uid in ALLOWED_USER_IDS:
        return True
    try:
        return uid in set(list_allowed_users())
    except Exception:
        return False


def authorized_filter():
    async def _check(_flt, _client, update):
        user = getattr(update, "from_user", None)
        return is_authorized_user(getattr(user, "id", None))

    return filters.create(_check, name="AuthorizedUserFilter")


def get_actor_id(message_or_query) -> int:
    user = getattr(message_or_query, "from_user", None)
    uid = getattr(user, "id", None)
    return int(uid) if uid else int(OWNER_ID)


class SafetyGuard:
    def __init__(self):
        self.flood_count = 0
        self.flood_reset_time = datetime.now()
        self.circuit_open = False
        self.circuit_until = None
        self.delay_multiplier = 1.0
        self._loaded = False

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            state = load_guard_state()
            if state:
                self.flood_count = int(state.get("flood_count", 0) or 0)
                if state.get("flood_reset_ts"):
                    self.flood_reset_time = datetime.fromtimestamp(float(state["flood_reset_ts"]))
                self.circuit_open = bool(state.get("circuit_open", 0))
                if state.get("circuit_until_ts"):
                    self.circuit_until = datetime.fromtimestamp(float(state["circuit_until_ts"]))
        except Exception:
            pass

    def _persist(self) -> None:
        try:
            save_guard_state(
                self.flood_count,
                self.flood_reset_time.timestamp(),
                self.circuit_open,
                self.circuit_until.timestamp() if self.circuit_until else None,
            )
        except Exception:
            pass

    def record_flood(self, force_trip: bool = False):
        self._ensure_loaded()
        if datetime.now() > self.flood_reset_time + timedelta(hours=24):
            self.flood_count = 0
            self.flood_reset_time = datetime.now()
        self.flood_count += 1
        self.delay_multiplier = min(4.0, self.delay_multiplier * 1.5)
        if force_trip or self.flood_count >= MAX_FLOODS_PER_DAY:
            self.circuit_open = True
            self.circuit_until = datetime.now() + timedelta(hours=6)
            logger.critical("Circuit breaker OPEN. Pausing sending for 6 hours.")
        self._persist()

    def record_success(self) -> None:
        if self.delay_multiplier > 1.0:
            self.delay_multiplier = max(1.0, self.delay_multiplier * 0.95)

    def check_circuit(self):
        self._ensure_loaded()
        if self.circuit_open:
            if self.circuit_until and datetime.now() > self.circuit_until:
                self.circuit_open = False
                self.flood_count = 0
                self.circuit_until = None
                self.delay_multiplier = 1.0
                self._persist()
                logger.info("Circuit breaker RESET.")
            else:
                return False
        return True

    def reset(self) -> None:
        self._loaded = True
        self.circuit_open = False
        self.flood_count = 0
        self.circuit_until = None
        self.delay_multiplier = 1.0
        self.flood_reset_time = datetime.now()
        self._persist()
        logger.info("Safety circuit manually RESET.")


guard = SafetyGuard()


async def safe_delay():
    await asyncio.sleep(random.uniform(MIN_DELAY, MAX_DELAY) * guard.delay_multiplier)


async def safe_execute(func, *args, **kwargs):
    """Wrap Telegram API calls with FloodWait compliance, sleep cap, and a circuit breaker."""
    if not guard.check_circuit():
        raise RuntimeError("Safety circuit is open. Please wait before sending again.")

    for attempt in range(3):
        try:
            result = await func(*args, **kwargs)
            guard.record_success()
            await safe_delay()
            return result
        except FloodWait as e:
            wait_time = float(e.value) * FLOOD_MULTIPLIER
            if wait_time > MAX_FLOOD_SLEEP:
                guard.record_flood(force_trip=True)
                raise RuntimeError(
                    f"Telegram FloodWait ({e.value}s) exceeds MAX_FLOOD_SLEEP ({MAX_FLOOD_SLEEP}s). Safety circuit opened."
                ) from e
            logger.warning("FloodWait: sleeping for %ss (attempt %s)", wait_time, attempt + 1)
            await asyncio.sleep(wait_time)
            guard.record_flood()
            if not guard.check_circuit():
                raise RuntimeError("Safety circuit opened after repeated FloodWait.") from e
    raise RuntimeError("Telegram rate-limit retry failed. Try again later.")


@dataclass(frozen=True)
class TelegramMessageRef:
    chat_id: int | str
    message_id: int
    topic_id: int | None = None


def parse_telegram_message_link(link: str) -> TelegramMessageRef | None:
    if not link:
        return None
    candidate = str(link).strip().strip("<>[](){}.,;\"'")
    if not candidate:
        return None
    if not re.match(r"^https?://", candidate, re.IGNORECASE):
        candidate = "https://" + candidate
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None

    host = (parsed.hostname or "").lower()
    if host not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me", "telegram.dog", "www.telegram.dog"}:
        return None

    parts = [unquote(part) for part in parsed.path.split("/") if part]
    if not parts:
        return None

    if parts[0].lower() == "c":
        if len(parts) < 3 or not parts[1].isdigit():
            return None
        chat_id: int | str = int(f"-100{parts[1]}")
        tail = parts[2:]
    else:
        if parts[0].lower() == "s":
            parts = parts[1:]
        if len(parts) < 2:
            return None
        username = parts[0].lstrip("@")
        if not username or username.startswith("+") or username.lower() in {"joinchat", "addstickers"}:
            return None
        chat_id = username
        tail = parts[1:]

    if not tail or not tail[-1].isdigit():
        return None
    message_id = int(tail[-1])
    if message_id <= 0:
        return None

    topic_id = None
    query = parse_qs(parsed.query)
    if len(tail) >= 2 and tail[-2].isdigit():
        topic_id = int(tail[-2])
    for key in ("thread", "topic", "topic_id", "thread_id"):
        values = query.get(key)
        if values and str(values[0]).isdigit():
            topic_id = int(values[0])
            break

    return TelegramMessageRef(chat_id=chat_id, message_id=message_id, topic_id=topic_id)


def extract_chat_and_msg_id(link: str):
    parsed = parse_telegram_message_link(link)
    if not parsed:
        return None, None
    return parsed.chat_id, parsed.message_id


def get_message_topic_id(message) -> int | None:
    if message is None:
        return None
    for attribute in ("message_thread_id", "reply_to_top_message_id", "topic_id", "top_msg_id"):
        value = getattr(message, attribute, None)
        try:
            if value is not None and int(value) > 0:
                return int(value)
        except (TypeError, ValueError):
            continue

    reply_header = getattr(message, "reply_to", None)
    if reply_header is not None:
        for attribute in ("reply_to_top_id", "top_msg_id", "reply_to_top_message_id"):
            value = getattr(reply_header, attribute, None)
            try:
                if value is not None and int(value) > 0:
                    return int(value)
            except (TypeError, ValueError):
                continue

    topic = getattr(message, "topic", None)
    topic_id = getattr(topic, "id", None) if topic else None
    try:
        if topic_id is not None and int(topic_id) > 0:
            return int(topic_id)
    except (TypeError, ValueError):
        pass

    if getattr(message, "forum_topic_created", None) is not None:
        try:
            return int(message.id)
        except (TypeError, ValueError, AttributeError):
            pass
    return None


def message_belongs_to_topic(message, topic_id: int | None) -> bool:
    if topic_id is None:
        return True
    try:
        if int(getattr(message, "id", 0) or 0) == int(topic_id):
            return True
    except (TypeError, ValueError):
        pass
    actual_topic = get_message_topic_id(message)
    if actual_topic is not None:
        return int(actual_topic) == int(topic_id)
    return int(topic_id) == 1


def _chat_kind(chat):
    value = getattr(chat, "type", None)
    for candidate in (getattr(value, "value", None), getattr(value, "name", None), value):
        if candidate is None:
            continue
        text = re.sub(r"[^a-z]", "", str(candidate).lower().split(".")[-1])
        if "supergroup" in text:
            return "supergroup"
        if text == "group" or text.endswith("group"):
            return "group"
        if "channel" in text:
            return "channel"
        if "private" in text:
            return "private"
    return "unknown"


def is_group_chat(chat) -> bool:
    kind = _chat_kind(chat)
    if kind in {"group", "supergroup"}:
        return True
    return getattr(chat, "type", None) is None and int(getattr(chat, "id", 0) or 0) < 0


async def get_destination(message: Message, owner_id: int, client=None):
    chat = getattr(message, "chat", None)
    if chat and is_group_chat(chat):
        thread_id = getattr(message, "message_thread_id", None)
        return chat.id, (None if thread_id == 1 else thread_id)

    saved = get_target(owner_id)
    if not saved:
        bot_tag = ""
        me = getattr(client, "me", None) if client else None
        uname = getattr(me, "username", None) if me else None
        if uname:
            bot_tag = f"@{uname}"
        raise LookupError(
            "No destination group is set yet. Add the bot to your group as a regular member, "
            f"then run /settarget{bot_tag} in that group."
        )
    return saved["target_chat_id"], saved.get("target_thread_id")


_resolved_peers: set[tuple[int, int]] = set()


async def ensure_peer(client, chat_id, scan_limit: int = 300, timeout: int = 60) -> bool:
    cache_key = (id(client), chat_id)
    if isinstance(chat_id, int) and cache_key in _resolved_peers:
        return True
    try:
        await client.get_chat(chat_id)
        if isinstance(chat_id, int):
            if len(_resolved_peers) > 2000:
                _resolved_peers.clear()
            _resolved_peers.add(cache_key)
        return True
    except (KeyError, ValueError, PeerIdInvalid, ChannelInvalid, ChannelPrivate):
        pass

    if not isinstance(chat_id, int):
        return False

    async def _scan():
        async for dialog in client.get_dialogs(limit=scan_limit):
            if dialog.chat.id == chat_id:
                return True
        return False

    try:
        if await asyncio.wait_for(_scan(), timeout=timeout):
            _resolved_peers.add(cache_key)
            return True
    except asyncio.TimeoutError:
        logger.warning("Dialog scan timed out while looking for %s", chat_id)
    except FloodWait as e:
        logger.warning("FloodWait %ss during dialog scan", e.value)
    return False


async def prepare_chats(reader, source_chat, target_chat, sender=None):
    sender = sender or reader
    if not await ensure_peer(reader, source_chat):
        return (
            "The signed-in source account can't access the source chat. "
            "Join that source chat with the account used for SESSION_STRING."
        )
    if not await ensure_peer(sender, target_chat):
        return (
            "The bot account can't access the destination group. Add the bot to that group "
            "as a regular member; administrator privileges are not required."
        )
    return None
