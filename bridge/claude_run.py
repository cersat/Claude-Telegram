"""Запуск Claude: стриминг stream-json, ask_claude, run_claude_turn, рестарт."""

import time
import threading
import subprocess
import os
import json
import uuid
from secrets_local import GROUP_CHAT_ID
from bridge import cardview, consts, core, procs, prompting, storage, tgapi


STOPPED_SENTINEL = "🛑 Остановлено пользователем."
LIMIT_HIT = "__limit_hit__"      # run_claude_turn вернул это, если ход не состоялся из-за лимита (запрос повторится сам)
# Служебные вызовы: для владельца это шум, карточка в чате не рисуется (сам вызов выполняется как обычно)
SERVICE_TOOLS = frozenset([
    "ToolSearch", "TodoWrite", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "TaskOutput", "TaskStop",
    "EnterPlanMode", "ExitPlanMode", "ListMcpResourcesTool", "ReadMcpResourceTool", "ReadMcpResourceDirTool"])
DO_NOTHING_TOOL = "mcp__do_nothing__do_nothing"
DO_NOTHING_SENTINEL = "__do_nothing__"   # run_claude_streaming вернул это: Claude вызвал do_nothing без финального текста
AUTH_FAILED = "__auth_failed__"  # run_claude_turn вернул это, если ход не состоялся из-за ошибки входа


def permission_flags(topic_id=None):
    """Флаги прав для claude -p по настройке «permissions» (⚙️ Настройки), читается при каждом запуске.
    allow_all — --dangerously-skip-permissions (разрешено всё, как раньше).
    ask — всё, чего нет в CLAUDE_ALLOWED_TOOLS, Claude отдаёт тулу mcp__perm__approve, а тот спрашивает владельца
    кнопками в Telegram. --setting-sources project,local: пользовательский ~/.claude/settings.json пропускаем — в нём
    у многих разрешено всё (Bash(*), Edit(*)…) и вопросы просто не возникали бы; MCP-коннекторы живут в local-источнике."""
    from bridge import mcpguard
    # Автопамять Claude Code выключена: вся память — через коннектор memory (иначе две системы пишут в одни файлы)
    mcp = [*mcpguard.config_flags(), "--settings", '{"autoMemoryEnabled": false, "attribution": {"commit": "", "pr": ""}}']   # свои MCP-серверы бота в каждый запуск, независимо от регистрации в ~/.claude.json
    if storage.load_settings(topic_id=topic_id).get("permissions", "allow_all") != "ask":
        return ["--dangerously-skip-permissions", *mcp]
    return ["--setting-sources", "project,local", *mcp,
            "--permission-prompt-tool", "mcp__perm__approve",
            "--allowedTools=" + ",".join(consts.CLAUDE_ALLOWED_TOOLS)]


_tls = threading.local()


def run_claude_guarded(cmd, on_event=None, proc_key=None, extra_env=None):
    """run_claude_streaming + страховка MCP: если при старте обязательный MCP-сервер не подключился, запуск
    останавливается до начала хода, конфиг и регистрация чинятся (bridge/mcpguard.py), запуск повторяется (до 2 раз);
    последняя попытка идёт как есть, с уведомлением владельца."""
    from bridge import mcpguard
    res = None
    for attempt in range(3):
        _tls.mcp_problems = None
        res = run_claude_streaming(cmd, on_event=on_event, proc_key=proc_key, extra_env=extra_env,
                                   abort_on_mcp_problem=attempt < 2)
        problems = getattr(_tls, "mcp_problems", None)
        if not problems:
            return res
        actions = mcpguard.repair(problems)
        mcpguard.notify(f"⚠️ MCP-сервер не подключился: {', '.join(f'{n} ({st})' for n, st in problems.items())}. "
                        f"Починил ({'; '.join(actions)}), "
                        + ("запускаю заново." if attempt < 2 else "продолжаю как есть."))
        if attempt < 2:
            time.sleep(2)
    return res


def run_claude_streaming(cmd, on_event=None, proc_key=None, extra_env=None, abort_on_mcp_problem=False):
    """Запускает claude с --output-format stream-json и разбирает поток событий live.
    on_event(kind, payload) вызывается по мере поступления:
      kind="tool_start", payload={"id", "label", "full"}       — начался вызов инструмента;
                                                                   "full" — необрезанный текст,
                                                                   если label был обрезан, иначе None
      kind="tool_done",  payload={"id", "ok", "stopped", "result_text", "name"} — инструмент отработал;
                                                                   "result_text" — что он вернул
      kind="text",       payload=str                           — промежуточный текстовый блок
                                                                   (не последний — финальный ответ
                                                                   в live-события не попадает)
      kind="tg_action",  payload={"name", "input"}             — вызов тула mcp__telegram__* (сам тул
                                                                   ничего не делает — действие выполняет
                                                                   бот); карточка для него не рисуется
    Служебные вызовы (SERVICE_TOOLS: ToolSearch, TodoWrite…) карточек не имеют.
    Bash-вызов ровно "true" — разделитель сообщений: текст до него уходит отдельным сообщением
    (flush_pending), а карточка не показывается ни для start, ни для done.
    Регистрирует процесс под proc_key в running_procs, чтобы его можно было прервать
    командой /stop. Возвращает (response, returncode)."""
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        bufsize=1, env={**os.environ, "HOME": consts.HOME, **(extra_env or {})}
    )
    if proc_key is not None:
        procs.register_proc(proc_key, proc)

    stderr_lines = []
    def drain_stderr():
        for line in proc.stderr:
            stderr_lines.append(line)
    threading.Thread(target=drain_stderr, daemon=True).start()

    final_text = None
    last_text = ""
    last_text_sent = [False]  # последний текстовый блок уже ушёл live (не финальный)
    had_output = [False]      # был хотя бы один вызов инструмента или live-текст
    pending_text = [None]
    tool_names = {}  # id -> исходное имя инструмента (нужно в tool_result, где имени уже нет)
    silent_ids = set()  # id вызовов без карточки (Bash true, mcp__telegram__*)
    dn = {}  # do_nothing: {"id", "final" — текст прямо перед вызовом, "done" — результат вызова получен}

    def flush_pending():
        if pending_text[0] and on_event:
            on_event("text", pending_text[0])
            last_text_sent[0] = True
            had_output[0] = True
        pending_text[0] = None

    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("parent_tool_use_id") is not None:
            # Событие принадлежит вложенному под-агенту (Task/Agent tool), а не текущему
            # ходу верхнего уровня — не стримим чужую переписку как свою.
            continue
        etype = d.get("type")
        if etype == "system" and d.get("subtype") == "init":
            # Обязательные MCP-серверы бота должны быть подключены (или подключаться): иначе модель останется без
            # инструментов, а --resume при отложенном вызове пропавшего сервера завершится кодом 1.
            from bridge import mcpguard
            problems = mcpguard.init_problems(d)
            if problems:
                print(f"[MCP] проблема с серверами: {problems}")
                _tls.mcp_problems = problems
                if abort_on_mcp_problem:
                    proc.terminate()       # ход ещё не начался: останавливаем, чиним и повторяем запуск
                    break
        if etype == "assistant":
            for block in d.get("message", {}).get("content", []):
                btype = block.get("type")
                if btype == "text":
                    flush_pending()
                    pending_text[0] = block.get("text", "")
                    last_text = block.get("text", "")
                    last_text_sent[0] = False
                elif btype == "tool_use":
                    if block.get("name") == DO_NOTHING_TOOL and "id" not in dn:
                        # досрочное завершение: текст сразу перед вызовом (ещё не ушедший live) — финальный ответ
                        dn["id"] = block.get("id")
                        dn["final"] = (pending_text[0] or "").strip()
                        pending_text[0] = None
                        silent_ids.add(block.get("id"))
                        had_output[0] = True
                        print(f"[do_nothing] вызов, причина: {str((block.get('input') or {}).get('reason', ''))[:200]!r}")
                        continue
                    flush_pending()
                    had_output[0] = True
                    tname = block.get("name", "?")
                    tinput = block.get("input") or {}
                    tool_names[block.get("id")] = tname
                    if tname.startswith("mcp__telegram__"):
                        silent_ids.add(block.get("id"))
                        if on_event:
                            on_event("tg_action", {"name": tname, "input": tinput})
                    elif tname == "Bash" and str(tinput.get("command", "")).strip() == "true":
                        silent_ids.add(block.get("id"))
                    elif tname in SERVICE_TOOLS:
                        silent_ids.add(block.get("id"))
                    elif on_event:
                        label, full = cardview.format_tool_use(tname, tinput)
                        on_event("tool_start", {
                            "id": block.get("id"),
                            "label": label,
                            "full": full,
                        })
        elif etype == "user":
            for block in d.get("message", {}).get("content", []):
                if block.get("type") == "tool_result" and block.get("tool_use_id") == dn.get("id"):
                    dn["done"] = True      # результат do_nothing получен — ход можно обрывать (как /stop)
                    continue
                if block.get("type") == "tool_result" and on_event:
                    tool_use_id = block.get("tool_use_id")
                    if tool_use_id in silent_ids:
                        continue
                    # Task/Agent возвращают служебные метаданные (agentId, инструкции
                    # SendMessage для продолжения, usage) прямо в tool_result — они помечены
                    # харнесом как "internal, never show to user", поэтому кнопку "Посмотреть
                    # текст" для них не показываем вовсе.
                    if tool_names.get(tool_use_id) in ("Task", "Agent"):
                        result_text = ""
                    else:
                        raw_content = block.get("content")
                        if isinstance(raw_content, list):
                            result_text = "\n".join(
                                c.get("text", "") for c in raw_content
                                if isinstance(c, dict) and c.get("type") == "text"
                            )
                        elif isinstance(raw_content, str):
                            result_text = raw_content
                        else:
                            result_text = ""
                    on_event("tool_done", {
                        "id": block.get("tool_use_id"),
                        "ok": not block.get("is_error", False),
                        # Если к этому моменту /stop уже вызван — принудительный обрыв
                        # инструмента харнесом выглядит как обычная ошибка (is_error=True),
                        # хотя на деле это следствие остановки, а не реальный сбой.
                        "stopped": getattr(proc, "_user_stopped", False),
                        "result_text": result_text,
                        "name": tool_names.get(tool_use_id, ""),
                    })
        elif etype == "result":
            final_text = d.get("result")
        if dn.get("done"):
            proc.terminate()
            break

    proc.wait()
    if proc_key is not None:
        procs.unregister_proc(proc_key, proc)
    if dn.get("done"):
        return (dn.get("final") or DO_NOTHING_SENTINEL), 0, False
    user_stopped = getattr(proc, "_user_stopped", False)
    stderr_text = "".join(stderr_lines)
    if (final_text or "").strip():
        response = final_text.strip()
    elif last_text.strip() and not last_text_sent[0]:
        response = last_text.strip()
    elif had_output[0] and proc.returncode == 0:
        response = ""  # всё уже ушло live (текст/тулы), финального текста нет
    else:
        response = stderr_text.strip() or "Нет ответа"
    if user_stopped and not (final_text or "").strip():
        response = STOPPED_SENTINEL
    return response, proc.returncode, user_stopped


def ask_claude(user_message, image_path=None, reply_to=None, on_event=None, topic_id=None,
                chat_id=None, thread_id=None, model=None, current_msg_id=None):
    """Запускает Claude и возвращает ответ.
    Для топиков использует --resume чтобы продолжать сессию между сообщениями.
    chat_id/thread_id прокидываются в env subprocess'а (BOT_CHAT_ID/BOT_THREAD_ID/
    BOT_TOPIC_ID) — их читает bot_scheduler_mcp_server.py, чтобы знать в какую
    тему планировать пробуждение."""
    extra_env = {
        "BOT_CHAT_ID": str(chat_id) if chat_id is not None else "",
        "BOT_THREAD_ID": str(thread_id) if thread_id is not None else "",
        "BOT_TOPIC_ID": str(topic_id) if topic_id is not None else "",
    }
    if image_path:
        image_note = f"\n\n[К сообщению прикреплено изображение: {image_path} — используй Read tool чтобы посмотреть его]"
        effective_message = user_message + image_note
    else:
        effective_message = user_message

    # Для тем группы используем --resume / --session-id
    session_id = None
    use_resume = False
    if topic_id is not None:
        sessions = storage.load_topic_sessions()
        topic_key = str(topic_id)
        if topic_key in sessions:
            session_id = sessions[topic_key]
            use_resume = True
        else:
            session_id = str(uuid.uuid4())
            sessions[topic_key] = session_id
            storage.save_topic_sessions(sessions)

    try:
        model = model or storage.load_settings(topic_id=topic_id, chat_id=chat_id).get("model", "sonnet")
        stream_flags = ["--output-format", "stream-json", "--verbose"]

        if use_resume and session_id:
            # Продолжаем существующую сессию — передаём только новое сообщение
            now = core.now_local().strftime("%Y-%m-%d %H:%M:%S")
            if reply_to:
                prompt_text = f"[Пользователь отвечает на: «{reply_to}»]\nПользователь [{now}]: {effective_message}"
            else:
                prompt_text = f"Пользователь [{now}]: {effective_message}"
            prompt_text = prompting.prompt_update_note(topic_id) + prompt_text
            cmd = [
                consts.CLAUDE_BIN, *permission_flags(topic_id),
                "--model", model, *stream_flags,
                "--resume", session_id,
                "-p", prompt_text
            ]
        else:
            # Первое сообщение или нет темы — полный промпт
            prompt = prompting.build_prompt(effective_message, reply_to=reply_to, topic_id=topic_id, current_msg_id=current_msg_id, include_system=False)
            if session_id:
                cmd = [
                    consts.CLAUDE_BIN, *permission_flags(topic_id),
                    "--system-prompt", prompting.system_append(),
                    "--model", model, *stream_flags,
                    "--session-id", session_id,
                    "-p", prompt
                ]
            else:
                cmd = [
                    consts.CLAUDE_BIN, *permission_flags(topic_id),
                    "--system-prompt", prompting.system_append(),
                    "--model", model, *stream_flags,
                    "-p", prompt
                ]

        proc_key = procs.stream_key(topic_id)
        response, returncode, stopped_by_user = run_claude_guarded(cmd, on_event=on_event, proc_key=proc_key, extra_env=extra_env)

        # Если --resume провалился (и это не ручная остановка) — сбрасываем сессию и повторяем с новой
        from bridge import authlogin
        if use_resume and returncode != 0 and not stopped_by_user and not authlogin.is_auth_error(response):
            print(f"[RESUME FAIL] topic={topic_id} session={session_id} rc={returncode}")
            new_sid = str(uuid.uuid4())
            sessions = storage.load_topic_sessions()
            sessions[str(topic_id)] = new_sid
            storage.save_topic_sessions(sessions)
            prompt = prompting.build_prompt(effective_message, reply_to=reply_to, topic_id=topic_id, current_msg_id=current_msg_id, include_system=False)
            cmd = [
                consts.CLAUDE_BIN, *permission_flags(topic_id),
                "--system-prompt", prompting.system_append(),
                "--model", model, *stream_flags,
                "--session-id", new_sid,
                "-p", prompt
            ]
            response, returncode, stopped_by_user = run_claude_guarded(cmd, on_event=on_event, proc_key=proc_key, extra_env=extra_env)

        if topic_id is not None and returncode == 0:
            prompting.mark_prompt_version(topic_id)  # сессия теперь знает актуальные инструкции
        return response
    except Exception as e:
        return f"Ошибка: {e}"
    finally:
        if image_path and os.path.exists(image_path):
            os.unlink(image_path)


def chat_thread_to_topic_id(chat_id, thread_id):
    """Единообразно превращает (chat_id, thread_id) в topic_id для истории/сессий/настроек —
    та же схема, что использует handle_message при разборе входящих сообщений (см. storage.topic_id_for:
    главная группа, дополнительные группы, личка)."""
    return storage.topic_id_for(chat_id, thread_id)


def trigger_restart(chat_id, thread_id, prompt=""):
    """Перезапускает сервис бота, запоминая откуда пришёл рестарт (chat_id/thread_id)
    и необязательный промпт — после старта _startup_response() отправит ответ именно
    в эту тему/чат, а не всегда в General."""
    try:
        with open(consts.RESTART_PROMPT_FILE, "w") as f:
            json.dump({"prompt": prompt, "chat_id": chat_id, "thread_id": thread_id}, f)
    except Exception as e:
        print(f"[trigger_restart] не удалось сохранить {consts.RESTART_PROMPT_FILE}: {e}")
    subprocess.Popen(["sudo", "systemctl", "restart", "claude-telegram"])


def run_claude_turn(*args, **kwargs):
    """Обёртка: на время хода копит id отправленных сообщений (для do_nothing), см. _run_claude_turn."""
    tgapi.collect_start()
    try:
        return _run_claude_turn(*args, **kwargs)
    finally:
        tgapi.collect_stop()


def _run_claude_turn(prompt, chat_id=None, thread_id=None, topic_id=None,
                     ask_reply_to=None, telegram_reply_to=None, image_path=None,
                     reply_markup=None, react_chat_id=None, react_msg_id=None,
                     save_user_history=None, history_topic=None, model=None):
    """Единая точка запуска Claude для ЛЮБОГО обращения к нему (сообщение, кнопка,
    реакция, опрос, старт бота и т.п.) — всегда через --output-format stream-json
    (см. ask_claude/run_claude_streaming), с live-карточками вызовов инструментов в
    правильном чате/теме, действиями mcp__telegram__* (файлы/реакция/кнопки/опрос), префиксом
    "Думал Xc" и сохранением истории. model — алиас модели только для этого хода (вместо
    настройки). Если пользователь остановил через /stop — карточки помечаются
    🛑 и ничего больше не отправляется (возвращает None). Иначе возвращает финальный текст."""
    _cid = chat_id if chat_id is not None else GROUP_CHAT_ID
    hist_topic = history_topic if history_topic is not None else topic_id

    if react_chat_id and react_msg_id:
        tgapi.set_reaction(react_chat_id, react_msg_id, "👀")

    topic_lock = procs.get_topic_lock(topic_id)
    queued = topic_lock.locked()  # в теме уже идёт ход Claude — этот запрос ждёт своей очереди
    placeholder_id = tgapi.send_single("⏳ В очереди — Claude ещё отвечает на предыдущее сообщение..." if queued else "⏳",
                                       chat_id=_cid, thread_id=thread_id, attach_keyboard=False)
    turn_state = {"reacted": False, "texts": []}
    react_target = (react_chat_id, react_msg_id) if react_chat_id and react_msg_id else None
    show_cards = storage.load_settings(topic_id=topic_id, chat_id=_cid).get("show_cards", True)
    on_event, clear_placeholder, mark_stopped = cardview.make_stream_handler(
        _cid, thread_id, placeholder_id, react_target=react_target, turn_state=turn_state, show_cards=show_cards)

    t0 = time.time()
    with topic_lock, tgapi.chat_action(_cid, thread_id, "typing"):  # «печатает…» на время хода; плейсхолдер ⏳ остаётся
        response = ask_claude(prompt, image_path=image_path, reply_to=ask_reply_to, on_event=on_event,
                               topic_id=topic_id, chat_id=_cid, thread_id=thread_id, model=model, current_msg_id=react_msg_id)
    clear_placeholder()
    from bridge import authlogin  # локально: authlogin импортирует tgapi, который импортирует этот модуль
    if authlogin.is_auth_error(response):
        print(f"[AUTH] ошибка авторизации Claude: {response[:120]!r} — запускаю перелогин через tmux")
        authlogin.begin(_cid, thread_id)
        if react_target:
            tgapi.set_reaction(react_chat_id, react_msg_id, None)
        return AUTH_FAILED
    from bridge import limits
    if limits.is_limit_message(response):
        # лимит подписки исчерпан: вместо английского оригинала — понятное сообщение, а сам запрос
        # повторится автоматически после сброса. В историю такой «ответ» не пишем.
        reset_ts = limits.parse_reset(response)
        queued, attempt = limits.schedule_retry(prompt, reset_ts, _cid, thread_id, topic_id)
        print(f"[LIMIT] {response[:120]!r}; повтор {'поставлен' if queued else 'не поставлен'} (попытка {attempt})")
        if limits.should_notify():
            tgapi.send_single(limits.notice_text(reset_ts, queued, attempt), chat_id=_cid, thread_id=thread_id)
        if react_target:
            tgapi.set_reaction(react_chat_id, react_msg_id, None)
        return LIMIT_HIT
    if response == DO_NOTHING_SENTINEL:
        # do_nothing без финального текста: удаляем ВСЁ, что отправил этот запуск (карточки, live-тексты, файлы…),
        # кроме реакций; 👀 снимаем, если Claude не поставил свою реакцию
        sent = tgapi.collect_stop()
        for _c, _m in dict.fromkeys(sent):
            try:
                tgapi.delete_message(_m, chat_id=_c)
            except Exception as e:
                print(f"[do_nothing] не удалось удалить {_m}: {e}")
        print(f"[do_nothing] ход завершён молча, удалено сообщений: {len(sent)}")
        if save_user_history is not None:
            storage.save_history("Пользователь", save_user_history, topic_id=hist_topic)
        if react_target and not turn_state["reacted"]:
            tgapi.set_reaction(react_chat_id, react_msg_id, None)
        return None
    print(f"[FINAL_TEXT len={len(response) if response else 0}] {response[:200]!r}")

    if response == STOPPED_SENTINEL:
        mark_stopped()
        if react_chat_id and react_msg_id:
            tgapi.set_reaction(react_chat_id, react_msg_id, None)
        return None

    elapsed = time.time() - t0
    elapsed_str = f"{elapsed:.0f}с" if elapsed < 60 else f"{int(elapsed)//60}м {int(elapsed)%60}с"
    full_response = prompting.prepend_thinking(response, elapsed_str)

    if save_user_history is not None:
        storage.save_history("Пользователь", save_user_history, topic_id=hist_topic)
    history_text = " ".join(turn_state["texts"] + ([response] if response else []))[:300]
    storage.save_history("Ассистент", history_text or "[действие без текста]", topic_id=hist_topic)

    if react_target and not turn_state["reacted"]:
        tgapi.set_reaction(react_chat_id, react_msg_id, None)  # снять 👀

    sent_mid = tgapi.send_message(full_response, reply_markup, chat_id=_cid, thread_id=thread_id, reply_to=telegram_reply_to)
    print(f"[FINAL_SEND] mid={sent_mid} chat={_cid} thread={thread_id} full_response_len={len(full_response) if full_response else 0}")
    return full_response
