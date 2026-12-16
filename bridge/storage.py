"""Хранилище: настройки, режимы тем, топики/сессии, история, offset."""

import os
import re
import json
from bridge import consts, core


def notify_claude_inbox(message: str):
    """Отправляет системное уведомление в Claude Code CLI через inbox."""
    try:
        with open(consts.INBOX_FILE, "w") as f:
            f.write(message)
        with open(consts.PENDING_FLAG, "w") as f:
            f.write("1")
    except Exception as e:
        print(f"[notify_claude_inbox] Ошибка: {e}")

# ── Группы: главная (GROUP_CHAT_ID) + дополнительные разрешённые (allowed_groups.json) ──
# topic_id: главная группа — "group_<тема>" / "group_general", личка с владельцем — "dm" (считается темой главной группы);
# дополнительная группа — "g<abs(chat_id)>_<тема>" / "g<abs(chat_id)>_general". Все настройки хранятся по группам.

def _main_chat():
    from secrets_local import GROUP_CHAT_ID
    return GROUP_CHAT_ID


def extra_groups():
    """Список chat_id дополнительных разрешённых групп."""
    try:
        with open(consts.ALLOWED_GROUPS_FILE) as f:
            return [int(x) for x in json.load(f)]
    except Exception:
        return []


def _save_extra_groups(lst):
    with open(consts.ALLOWED_GROUPS_FILE, "w") as f:
        json.dump(lst, f)


def add_extra_group(chat_id):
    lst = extra_groups()
    if chat_id != _main_chat() and chat_id not in lst:
        lst.append(int(chat_id))
        _save_extra_groups(lst)
        return True
    return False


def remove_extra_group(chat_id):
    lst = extra_groups()
    if chat_id in lst:
        lst.remove(chat_id)
        _save_extra_groups(lst)
        return True
    return False


def is_allowed_group(chat_id):
    return chat_id is not None and (chat_id == _main_chat() or chat_id in extra_groups())


def topic_id_for(chat_id, thread_id):
    """(chat_id, thread_id) → topic_id для истории/сессий/настроек."""
    main = _main_chat()
    if chat_id == main:
        return f"group_{thread_id}" if thread_id else "group_general"
    if chat_id in extra_groups():
        return f"g{abs(chat_id)}_{thread_id}" if thread_id else f"g{abs(chat_id)}_general"
    if chat_id is None:
        return None
    return "dm" if chat_id > 0 else f"chat_{abs(chat_id)}"


def parse_topic_id(topic_id):
    """topic_id → (chat_id, thread_id или None) для тем групп; 'dm' → None (там чат владельца), иное → None."""
    t = str(topic_id)
    m = re.match(r"^g(\d+)_(general|\d+)$", t)
    if m:
        return -int(m.group(1)), (None if m.group(2) == "general" else int(m.group(2)))
    if t == "group_general":
        return _main_chat(), None
    if t.startswith("group_") and t[6:].isdigit():
        return _main_chat(), int(t[6:])
    return None


def chat_for_topic(topic_id):
    """К какой группе относится тема (для настроек и области чтения истории): личка и неизвестное — главная."""
    parsed = parse_topic_id(topic_id) if topic_id is not None else None
    return parsed[0] if parsed else _main_chat()


def settings_chat(topic_id=None, chat_id=None):
    """Чья группа определяет настройки: по chat_id (личка/чужой чат → главная) или по topic_id."""
    if chat_id is not None:
        return chat_id if is_allowed_group(chat_id) else _main_chat()
    return chat_for_topic(topic_id)


def load_topics(chat_id=None):
    """Загружает маппинг thread_id -> название темы для группы (по умолчанию главной)."""
    data = {}
    if os.path.exists(consts.TOPICS_FILE):
        with open(consts.TOPICS_FILE) as f:
            data = json.load(f)
    if chat_id is None or chat_id == _main_chat():
        return {k: v for k, v in data.items() if ":" not in k}
    prefix = f"{chat_id}:"
    return {k[len(prefix):]: v for k, v in data.items() if k.startswith(prefix)}

def save_topics(topics, chat_id=None):
    data = {}
    if os.path.exists(consts.TOPICS_FILE):
        with open(consts.TOPICS_FILE) as f:
            data = json.load(f)
    if chat_id is None or chat_id == _main_chat():
        data = {**{k: v for k, v in data.items() if ":" in k}, **topics}
    else:
        prefix = f"{chat_id}:"
        data = {**{k: v for k, v in data.items() if not k.startswith(prefix)},
                **{f"{prefix}{k}": v for k, v in topics.items()}}
    with open(consts.TOPICS_FILE, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def load_topic_sessions():
    try:
        with open(consts.TOPIC_SESSIONS_FILE) as f:
            return json.load(f)
    except:
        return {}

def save_topic_sessions(sessions):
    with open(consts.TOPIC_SESSIONS_FILE, "w") as f:
        json.dump(sessions, f, indent=2)

def reset_topic_session(topic_id):
    """Удаляет сохранённую сессию для темы — следующий вызов создаст новую."""
    sessions = load_topic_sessions()
    key = str(topic_id)
    if key in sessions:
        del sessions[key]
        save_topic_sessions(sessions)

DEFAULT_SETTINGS = {
    "style": "brief",  # "brief" или "detailed"
    # "sonnet"/"opus"/"haiku"/"fable" — алиасы claude CLI, сами резолвятся в последнюю
    # версию модели (не нужно вручную обновлять при выходе новых версий).
    "model": "sonnet",
    # "allow_all" — claude запускается с --dangerously-skip-permissions (как раньше), "ask" — вызовы Bash/Write/Edit и т.п.
    # согласуются с владельцем кнопками в чате (см. permission_mcp_server.py). Меняется в ⚙️ Настройки, без перезапуска.
    "permissions": "allow_all",
    # topic_id тем ("group_1978", "group_general", "dm"), чья история закрыта для чтения коннектором history.
    # Меняется в ⚙️ Настройки → «Доступность тем», без перезапуска.
    "closed_topics": [],
    # «Работать только по упоминанию»: в группе бот запускает Claude, только если в сообщении есть @имя_бота,
    # «Клод»/«Claude» и т.п. (или это ответ на сообщение бота). По умолчанию выкл.
    "mention_only": False,
    # «Запрещать участникам менять настройки бота»: кнопки настроек/инфо/памяти/напоминаний и т.п. отвечают отказом
    # всем, кроме владельца бота (ALLOWED_USER_ID). По умолчанию вкл.
    "owner_only_settings": True,
    # «Показывать карточки»: карточки вызовов инструментов (💻 Bash, 📖 Read…) в чате. Выкл — только тексты и файлы.
    "show_cards": True,
}

# Дополнительные группы стартуют осторожнее главной: действия Claude согласуются с владельцем
EXTRA_GROUP_DEFAULTS = {"permissions": "ask"}


def _read_settings_file():
    try:
        with open(consts.SETTINGS_FILE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def load_settings(topic_id=None, chat_id=None):
    """Настройки группы: главной (верхний уровень settings.json; к ней же относятся личка и неизвестные чаты) или
    дополнительной (settings.json → "groups" → chat_id). Без аргументов — главная группа."""
    cid = settings_chat(topic_id, chat_id)
    data = _read_settings_file()
    if cid == _main_chat():
        return {**DEFAULT_SETTINGS, **{k: v for k, v in data.items() if k != "groups"}}
    return {**DEFAULT_SETTINGS, **EXTRA_GROUP_DEFAULTS, **(data.get("groups") or {}).get(str(cid), {})}


def save_settings(s, topic_id=None, chat_id=None):
    cid = settings_chat(topic_id, chat_id)
    data = _read_settings_file()
    if cid == _main_chat():
        data = {**{k: v for k, v in s.items() if k != "groups"}, "groups": data.get("groups") or {}}
        if not data["groups"]:
            data.pop("groups")
    else:
        data.setdefault("groups", {})[str(cid)] = {k: v for k, v in s.items() if k != "groups"}
    with open(consts.SETTINGS_FILE, "w") as f:
        json.dump(data, f)

bot_modes = {}  # topic_id -> "claude"/"passthrough"/"shell" — режим свой для каждой темы/ЛС

def get_bot_mode(topic_id):
    return bot_modes.get(topic_id, "claude")

def set_bot_mode(topic_id, mode):
    bot_modes[topic_id] = mode


# ── Offset ──────────────────────────────────────────────────────────────────

def get_offset():
    try:
        return int(open(consts.OFFSET_FILE).read().strip())
    except:
        return 0

def save_offset(offset):
    with open(consts.OFFSET_FILE, "w") as f:
        f.write(str(offset))


# ── History ───────────────────────────────────────────────────────────────────

def get_history_file(topic_id=None):
    """Возвращает путь к файлу истории: основной или для конкретной темы группы."""
    if topic_id is None:
        return consts.HISTORY_FILE
    return os.path.join(consts.TOPIC_HISTORY_DIR, f"history_{topic_id}.txt")

def _from_telegram(topic_id):
    """История этой темы берётся у Telegram? Темы группы и личный чат с владельцем — да (если настроено); иначе файл."""
    if not consts.HISTORY_FROM_TELEGRAM or topic_id is None:
        return False
    from bridge import tghistory
    return tghistory.resolve(topic_id) is not None


def load_history(topic_id=None, limit=None, exclude_id=None):
    """Загружает историю. limit=None — по умолчанию, limit=N — последние N записей.
    Если включена история из Telegram (consts.HISTORY_FROM_TELEGRAM) — читает её у Telegram (bridge/tghistory.py),
    иначе из файла на диске. exclude_id — id сообщения, которое сейчас обрабатывается (оно уже в промпте)."""
    if _from_telegram(topic_id):
        from bridge import tghistory
        return tghistory.get_lines(topic_id, limit or 60, exclude_id=exclude_id)
    try:
        lines = open(get_history_file(topic_id)).read().strip().split("\n")
        lines = [l for l in lines if l]
        if limit is not None:
            lines = lines[-limit:]
        return lines
    except:
        return []

def save_history(role, text, topic_id=None):
    """Дописывает сообщение в конец файла истории (при истории из Telegram ничего не пишет: она уже в Telegram)."""
    if _from_telegram(topic_id):
        return
    hfile = get_history_file(topic_id)
    ts = core.now_local().strftime("%Y-%m-%d %H:%M")
    safe = text.replace("\n", " ").strip()
    prefix = "U" if role == "Пользователь" else "C"
    with open(hfile, "a") as f:
        f.write(f"{prefix}|{ts}|{safe}\n")

def record_reaction(topic_id, text):
    """Кладёт реакцию владельца в историю темы (без запуска агента)."""
    if _from_telegram(topic_id):
        from bridge import tghistory
        tghistory.add_reaction(topic_id, text)
    else:
        save_history("Пользователь", f"[реакция] {text}", topic_id=topic_id)


def reset_history(topic_id=None):
    """«Очистить историю»: на диске — обнуляет файл; при истории из Telegram сообщения удалить нельзя, поэтому
    запоминается id, раньше которого история темы больше не читается."""
    if _from_telegram(topic_id):
        from bridge import tghistory
        tghistory.clear_reactions(topic_id)
        known = tghistory.index(topic_id)
        tghistory.set_cutoff(topic_id, max(known + [tghistory.newest_id(topic_id)]))
    else:
        with open(get_history_file(topic_id), "w") as f:
            f.write("")
    if topic_id is not None:
        reset_topic_session(topic_id)
