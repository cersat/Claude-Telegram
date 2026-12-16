"""Хранилище: настройки, режимы тем, топики/сессии, история, offset."""

import os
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

def load_topics():
    """Загружает маппинг thread_id -> название темы."""
    if os.path.exists(consts.TOPICS_FILE):
        with open(consts.TOPICS_FILE) as f:
            return json.load(f)
    return {}

def save_topics(topics):
    with open(consts.TOPICS_FILE, "w") as f:
        json.dump(topics, f, ensure_ascii=False, indent=2)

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
}

def load_settings():
    try:
        return {**DEFAULT_SETTINGS, **json.load(open(consts.SETTINGS_FILE))}
    except:
        return dict(DEFAULT_SETTINGS)

def save_settings(s):
    with open(consts.SETTINGS_FILE, "w") as f:
        json.dump(s, f)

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
