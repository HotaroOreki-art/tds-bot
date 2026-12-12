import asyncio
import json
import os
import threading
import time
import urllib.parse

SETUP_TOKEN = os.environ.get("SETUP_TOKEN", "").strip()
COURSE_BOT = "tdsiitmbot"

loop = None
client = None
listening = False
watched_groups = set()
chat_history = {}
chat_locks = {}
state = {
    "connected": False,
    "username": "",
    "phone": "",
    "phone_code_hash": "",
    "api_id": os.environ.get("TELEGRAM_API_ID", "").strip(),
    "api_hash": os.environ.get("TELEGRAM_API_HASH", "").strip(),
    "notice": "",
    "session": "",
    "paused": os.path.exists("/tmp/tds-agent-paused") or os.environ.get("AGENT_PAUSED") == "1",
}


def start():
    global loop
    loop = asyncio.new_event_loop()
    threading.Thread(target=_run_loop, daemon=True).start()


def _run_loop():
    asyncio.set_event_loop(loop)
    loop.call_soon(lambda: asyncio.ensure_future(restore()))
    loop.run_forever()


def schedule(coro, timeout=25):
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result(timeout)


def page(title, body):
    html = (
        "<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>" + html_escape(title) + "</title>"
        "<style>body{font-family:sans-serif;max-width:34rem;margin:2rem auto;padding:0 1rem}"
        "input,button,textarea{font:inherit;width:100%;margin:.4rem 0;padding:.5rem}"
        "button{width:auto}</style><h1>" + html_escape(title) + "</h1>" + body
    )
    return 200, "text/html; charset=utf-8", html


def denied():
    return 404, "text/plain; charset=utf-8", "Not found"


def allowed(path):
    if not SETUP_TOKEN:
        return False
    clean = path.split("?", 1)[0].rstrip("/")
    return clean == "/setup/" + SETUP_TOKEN


def web_get(raw_path):
    if not allowed(raw_path):
        return denied()
    return page("TDS agent", form_body())


def form_body():
    import bot

    status = "Connected as @%s." % state["username"] if state["connected"] else "Not connected yet."
    status = status + " " + bot.install_status
    session_box = ""
    if state["session"]:
        session_box = (
            "<h2>Keep this login after a restart</h2>"
            "<p>On Render, open the tds-bot service, then Environment. "
            "Set these three variables and save. Do not paste them into the Cursor chat.</p>"
            "<label>TELEGRAM_API_ID</label><textarea readonly>%s</textarea>"
            "<label>TELEGRAM_API_HASH</label><textarea readonly>%s</textarea>"
            "<label>TELEGRAM_SESSION</label><textarea readonly>%s</textarea>"
        ) % (
            html_escape(state["api_id"]),
            html_escape(state["api_hash"]),
            html_escape(state["session"]),
        )
    running = "Stopped" if state.get("paused") else "Running"
    return (
        "<p>%s</p>"
        "<h2>Agent is %s</h2>"
        "<form method=post><button name=action value=stop>Stop the agent</button></form>"
        "<form method=post><button name=action value=resume>Resume and try every question</button></form>"
        "<p>Stop keeps the login on and sends nothing. Resume reads each open question and moves on when one cannot be solved.</p>"
        "<p>Create the API id and hash at https://my.telegram.org under API development tools.</p>"
        "<p><b>The code does not come as an SMS.</b> Open the Telegram app. "
        "It arrives as a message from Telegram. Type that code on this page, not in chat.</p>"
        "<form method=post>"
        "<input name=api_id placeholder=api_id value='%s'>"
        "<input name=api_hash placeholder=api_hash value='%s'>"
        "<input name=phone placeholder='phone with country code, +91...' value='%s'>"
        "<button name=action value=send_code>Send login code</button>"
        "<input name=code placeholder='code from Telegram'>"
        "<input name=password type=password placeholder='cloud password, only if Telegram asks'>"
        "<button name=action value=sign_in>Sign in</button>"
        "</form>"
        "<form method=post><button name=action value=test>Send /notifications on and /test_agent</button></form>"
        "<p>%s</p>%s"
    ) % (
        html_escape(status),
        running,
        html_escape(state["api_id"]),
        html_escape(state["api_hash"]),
        html_escape(state["phone"]),
        html_escape(state["notice"]),
        session_box,
    )


def html_escape(value):
    return (
        str(value or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def web_post(raw_path, raw):
    if not allowed(raw_path):
        return denied()
    fields = urllib.parse.parse_qs(raw.decode(errors="replace"), keep_blank_values=True)
    action = (fields.get("action") or [""])[0]
    try:
        if action == "send_code":
            state["notice"] = schedule(
                send_code(
                    (fields.get("api_id") or [""])[0].strip(),
                    (fields.get("api_hash") or [""])[0].strip(),
                    (fields.get("phone") or [""])[0].strip(),
                )
            )
        elif action == "sign_in":
            state["notice"] = schedule(
                sign_in(
                    (fields.get("code") or [""])[0].strip(),
                    (fields.get("password") or [""])[0],
                )
            )
        elif action == "test":
            state["notice"] = schedule(send_test())
        elif action == "stop":
            state["paused"] = True
            with open("/tmp/tds-agent-paused", "w") as handle:
                handle.write("1")
            state["notice"] = "Stopped. It will not click games or send answers."
        elif action == "resume":
            state["paused"] = False
            try:
                os.remove("/tmp/tds-agent-paused")
            except OSError:
                pass
            if loop is not None:
                asyncio.run_coroutine_threadsafe(walk_all(), loop)
            state["notice"] = "Resumed. It will read each open question, and skip one it cannot solve."
        else:
            state["notice"] = "Unknown action."
    except Exception as error:
        if type(error).__name__ == "TimeoutError":
            state["notice"] = (
                "Telegram did not answer in time, so no code was sent. "
                "Press Send login code again."
            )
        else:
            state["notice"] = "Could not finish that step: %s" % error
    return page("TDS agent", form_body())


async def restore():
    import bot

    for _ in range(60):
        if bot.telethon_ready.is_set():
            break
        await asyncio.sleep(2)
    else:
        state["notice"] = bot.install_status
        return
    session = os.environ.get("TELEGRAM_SESSION", "").strip()
    api_id = os.environ.get("TELEGRAM_API_ID", "").strip()
    api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()
    if not (session and api_id and api_hash):
        state["notice"] = "Sign in on this page. The agent stays up after that."
        return
    try:
        await connect_existing(api_id, api_hash, session)
        await announce()
        state["notice"] = "Restored the saved login and turned notifications on."
    except Exception as error:
        state["notice"] = "Saved login did not connect: %s" % error


async def connect_existing(api_id, api_hash, session):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    global client, listening
    if client is not None:
        await client.disconnect()
    listening = False
    client = TelegramClient(
        StringSession(session),
        int(api_id),
        api_hash,
        timeout=15,
        connection_retries=1000,
        retry_delay=2,
        auto_reconnect=True,
    )
    await asyncio.wait_for(client.connect(), 20)
    if not await client.is_user_authorized():
        raise RuntimeError("Telegram did not accept the saved login")
    me = await client.get_me()
    state["connected"] = True
    state["username"] = me.username or me.first_name or ""
    state["api_id"] = str(api_id)
    state["api_hash"] = api_hash
    state["session"] = client.session.save()
    arm_listener()
    await refresh_groups()
    ensure_watch()
    if state.get("paused"):
        state["notice"] = "Connected, and the agent is stopped."
        return
    await walk_all()


def arm_listener():
    global listening
    if listening or client is None:
        return
    from telethon import events

    client.add_event_handler(on_message, incoming_event())
    client.add_event_handler(on_message, events.MessageEdited(incoming=True))
    listening = True


def incoming_event():
    from telethon import events

    return events.NewMessage(incoming=True)


async def send_code(api_id, api_hash, phone):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    global client, listening
    if not api_id or not api_hash or not phone:
        return "Enter the API id, API hash, and phone number."
    if not api_id.isdigit():
        return "API id is the short number, not the long api_hash."
    phone = phone.replace(" ", "").replace("-", "")
    if not phone.startswith("+"):
        return "Phone must start with + and the country code, for example +91."
    import bot

    if not bot.telethon_ready.is_set():
        return bot.install_status
    if client is not None:
        await client.disconnect()
    listening = False
    client = TelegramClient(
        StringSession(),
        int(api_id),
        api_hash,
        timeout=15,
        connection_retries=2,
        retry_delay=1,
    )
    await asyncio.wait_for(client.connect(), 20)
    sent = await asyncio.wait_for(client.send_code_request(phone), 20)
    state["phone"] = phone
    state["api_id"] = str(api_id)
    state["api_hash"] = api_hash
    state["phone_code_hash"] = sent.phone_code_hash
    state["connected"] = False
    return (
        "Telegram sent the code inside the Telegram app, as a message from Telegram. "
        "It is not an SMS. Type that code below and press Sign in."
    )


async def sign_in(code, password):
    from telethon.errors import SessionPasswordNeededError

    if client is None or not state["phone_code_hash"]:
        return "Send the login code first."
    if not code and not password:
        return "Type the code from Telegram."
    try:
        if code:
            await client.sign_in(state["phone"], code, phone_code_hash=state["phone_code_hash"])
        elif password:
            await client.sign_in(password=password)
    except SessionPasswordNeededError:
        if not password:
            return "This account has a cloud password. Type it on this page and press Sign in again."
        await client.sign_in(password=password)
    me = await client.get_me()
    state["connected"] = True
    state["username"] = me.username or me.first_name or ""
    state["session"] = client.session.save()
    arm_listener()
    await refresh_groups()
    await send_test()
    await press_existing_buttons()
    return "Signed in as @%s. Notifications are on, and /test_agent was sent." % state["username"]


async def announce():
    if client is None:
        return
    await client.send_message(COURSE_BOT, "/notifications on")


async def send_test():
    if client is None or not state["connected"]:
        return "Sign in first."
    await client.send_message(COURSE_BOT, "/notifications on")
    await asyncio.sleep(1)
    await client.send_message(COURSE_BOT, "/test_agent")
    return "Sent /notifications on and /test_agent to @tdsiitmbot."


async def refresh_groups():
    async for dialog in client.iter_dialogs():
        if not (dialog.is_group or dialog.is_channel):
            continue
        name = (dialog.name or "").lower()
        if any(part in name for part in ("p2", "project 2", "project2", "tds")):
            watched_groups.add(dialog.id)


def worth_solving(text):
    low = " ".join((text or "").lower().split())
    if not low or not should_answer(text):
        return False
    skip = (
        "total marks earned",
        "has joined",
        "confirmed",
        "open a question from games",
        "answer in your p2 group",
    )
    return not any(part in low for part in skip)


def should_answer(text):
    low = " ".join(text.lower().split())
    ignored = (
        "optional new-question",
        "essential game messages",
        "i don't recognize that command",
        "i don’t recognize that command",
        "open a question from games before sending an answer",
        "correct. your agent can receive a task",
    )
    return not any(part in low for part in ignored)


clicked_buttons = set()
clicked_labels = {}
group_commands_sent = set()
p2_chat = None
creating_group = False
menu_text = ""
game_queue = []
queue_loaded = False
current_game = ""
awaiting_grade = False
finished_games = set()
answer_attempts = {}


def full_text(message):
    text = message.raw_text or ""
    urls = []
    for entity in message.entities or []:
        url = getattr(entity, "url", None)
        if url and url not in urls:
            urls.append(url)
    preview = getattr(message, "web_preview", None)
    preview_url = getattr(preview, "url", None) if preview else None
    if preview_url and preview_url not in urls:
        urls.append(preview_url)
    if urls:
        text += "\nLinks:\n" + "\n".join(urls)
    return text


def button_labels(message):
    labels = []
    for row in message.buttons or []:
        for button in row:
            if button.text:
                labels.append(button.text)
    return labels


def game_rank(label):
    low = label.lower()
    if "attendance" in low:
        return 0
    if "guess" in low or "participation" in low:
        return 1
    if "split" in low:
        return 5
    if "form" in low:
        return 6
    return 3


def open_labels(labels):
    found = []
    for label in labels:
        low = label.lower()
        if low.startswith("open ") and "refresh" not in low:
            found.append(label)
    found.sort(key=game_rank)
    return found


def remember_menu(text, labels):
    global menu_text, queue_loaded
    opens = open_labels(labels)
    if not opens:
        return opens
    if text:
        menu_text = text
    if not queue_loaded:
        queue_loaded = True
        note_click(menu_text[:1500], "read games: " + " | ".join(opens))
        for label in opens:
            if "form" in label.lower() and (p2_chat is not None or creating_group):
                finished_games.add(label.lower())
                continue
            if label.lower() not in finished_games:
                game_queue.append(label)
    return opens


def note_click(question, reply):
    import bot

    bot.append_log(
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "chat_id": 0,
            "question": question[:1500],
            "reply": reply[:500],
            "source": "tdsiitmbot",
        }
    )


async def click_label(message, choice, track=True):
    global current_game, awaiting_grade
    if state.get("paused"):
        return False
    key = (getattr(message, "chat_id", None), message.id, choice)
    if key in clicked_buttons or time.time() - clicked_labels.get(choice.lower(), 0) < 20:
        return False
    clicked_buttons.add(key)
    clicked_labels[choice.lower()] = time.time()
    if track:
        current_game = choice
        awaiting_grade = False
    try:
        await message.click(text=choice)
    except Exception as error:
        clicked_buttons.discard(key)
        current_game = ""
        note_click(message.raw_text or "", "click failed %s: %s" % (choice, error))
        return False
    note_click((message.raw_text or "")[:500], "clicked " + choice)
    return True


async def open_one_game(message):
    labels = button_labels(message)
    opens = remember_menu(message.raw_text or "", labels)
    if not opens:
        return False
    while game_queue:
        label = game_queue[0]
        if label.lower() in finished_games:
            game_queue.pop(0)
            continue
        game_queue.pop(0)
        if await click_label(message, label):
            return True
        finished_games.add(label.lower())
    return False


async def find_and_open_next():
    global current_game, awaiting_grade
    if client is None:
        return
    current_game = ""
    awaiting_grade = False
    menu = None
    games_message = None
    async for message in client.iter_messages(COURSE_BOT, limit=15):
        if message.out:
            continue
        labels = button_labels(message)
        if open_labels(labels) and menu is None:
            menu = message
        elif any(label.lower() == "games" for label in labels) and games_message is None:
            games_message = message
    if menu is not None and game_queue:
        await open_one_game(menu)
        return
    if games_message is not None and not queue_loaded:
        await click_label(games_message, "Games", track=False)
        return
    if not game_queue and queue_loaded and "done" not in finished_games:
        finished_games.add("done")
        note_click("games", "finished clicking the games that were listed")


watch_task = None
tried_messages = set()


def ensure_watch():
    global watch_task
    if watch_task is not None and not watch_task.done():
        return
    watch_task = asyncio.ensure_future(stay_awake())


async def stay_awake():
    while True:
        await asyncio.sleep(20)
        if client is None:
            continue
        try:
            if not client.is_connected():
                await client.connect()
            if not state.get("paused"):
                await sweep_recent()
        except Exception as error:
            note_click("watch", "could not read new messages: %s" % error)


async def already_replied(message):
    async for newer in client.iter_messages(message.chat_id, min_id=message.id, limit=8):
        reply_to = getattr(getattr(newer, "reply_to", None), "reply_to_msg_id", None)
        if newer.out and reply_to == message.id:
            return True
    return False


async def answer_and_send(message, text):
    if state.get("paused"):
        return False
    low = " ".join(text.lower().split())
    reply = ensure_reply(text, await asyncio.to_thread(answer_task, message.chat_id, text))
    if state.get("paused") or not (can_send(text, reply) and "/join" not in reply.lower()):
        note_click(text[:400], "read the new message and could not solve it yet")
        return False
    if "reply to this message" in low:
        await message.reply(reply[:4000])
    else:
        await message.respond(reply[:4000])
    note_click(text[:400], "answered a new message")
    return True


async def sweep_recent():
    global current_game
    if client is None or state.get("paused"):
        return
    current_game = ""
    chats = [COURSE_BOT]
    chats.extend(list(watched_groups))
    if p2_chat is not None:
        chats.append(p2_chat)
    seen_chats = set()
    for chat in chats:
        key = getattr(chat, "id", chat)
        if key in seen_chats:
            continue
        seen_chats.add(key)
        async for message in client.iter_messages(chat, limit=8):
            if message.out or state.get("paused"):
                continue
            sender = await message.get_sender()
            username = (getattr(sender, "username", None) or "").lower()
            if username and username != COURSE_BOT:
                continue
            text = full_text(message)
            mark = (getattr(message, "chat_id", key), message.id, text[:180])
            if mark in tried_messages:
                continue
            labels = button_labels(message)
            fresh = [label for label in open_labels(labels) if label.lower() not in finished_games]
            if fresh and "total marks" in text.lower():
                tried_messages.add(mark)
                for label in fresh:
                    if label not in game_queue:
                        game_queue.append(label)
                await open_one_game(message)
                continue
            if not worth_solving(text):
                continue
            if await already_replied(message):
                tried_messages.add(mark)
                continue
            tried_messages.add(mark)
            if message.file and (getattr(message.file, "size", 0) or 0) <= 20000000:
                path = await message.download_media(file="/tmp")
                if path:
                    text += "\nAttached file saved at %s" % path
            await answer_and_send(message, text)


async def walk_all():
    if state.get("paused") or client is None:
        return
    await sweep_recent()
    if state.get("paused"):
        return
    await solve_pending()
    if state.get("paused"):
        return
    await press_existing_buttons()
    if state.get("paused"):
        return
    await create_p2_group()


async def solve_pending():
    if client is None or state.get("paused"):
        return
    pending = []
    async for message in client.iter_messages(COURSE_BOT, limit=40):
        if message.out:
            continue
        text = full_text(message)
        low = text.lower()
        if "reply to this message" not in low and "/answer " not in low:
            continue
        pending.append(message)
    for message in reversed(pending):
        if state.get("paused"):
            return
        text = full_text(message)
        low = text.lower()
        already = False
        async for newer in client.iter_messages(COURSE_BOT, min_id=message.id, limit=12):
            reply_to = getattr(getattr(newer, "reply_to", None), "reply_to_msg_id", None)
            if newer.out and reply_to == message.id:
                already = True
                break
        if already:
            if "attendance" in low:
                finished_games.add("open attendance")
            elif "guess" in low or "participation" in low:
                finished_games.add("open participation guess 2")
            elif "split" in low:
                finished_games.add("open split the marks")
            continue
        if message.file and (getattr(message.file, "size", 0) or 0) <= 20000000:
            path = await message.download_media(file="/tmp")
            if path:
                text += "\nAttached file saved at %s" % path
        reply = ensure_reply(text, await asyncio.to_thread(answer_task, message.chat_id, text))
        if not can_send(text, reply):
            if "attendance" in low:
                finished_games.add("open attendance")
            note_click(text[:400], "skipped this question and moved to the next")
            continue
        if state.get("paused"):
            return
        if "reply to this message" in low:
            await message.reply(reply[:4000])
        else:
            await message.respond(reply[:4000])
        if "attendance" in low:
            finished_games.add("open attendance")
        elif "guess" in low or "participation" in low:
            finished_games.add("open participation guess 2")
        elif "split" in low:
            finished_games.add("open split the marks")
        note_click(text[:400], "answered pending question")


async def press_existing_buttons():
    if client is None or state.get("paused"):
        return
    menu = None
    games_message = None
    async for message in client.iter_messages(COURSE_BOT, limit=40):
        if message.out:
            continue
        labels = button_labels(message)
        if open_labels(labels) and menu is None:
            menu = message
        elif any(label.lower() == "games" for label in labels) and games_message is None:
            games_message = message
    if menu is not None:
        await open_one_game(menu)
        return
    if games_message is not None:
        await click_label(games_message, "Games", track=False)
        return
    note_click("startup", "no game button in the recent messages")


async def on_message(event):
    global awaiting_grade
    if event.out or state.get("paused"):
        return
    sender = await event.get_sender()
    username = (getattr(sender, "username", None) or "").lower()
    from_course = username == COURSE_BOT
    if event.is_private and not from_course:
        return
    if not event.is_private and not from_course:
        return
    if not event.is_private:
        watched_groups.add(event.chat_id)
    text = full_text(event.message)
    low = " ".join(text.lower().split())
    labels = button_labels(event.message)
    if open_labels(labels) and not (current_game and "total marks" not in low):
        await open_one_game(event.message)
        return
    if any(label.lower() == "games" for label in labels) and (
        "open a question from games" in low or "recognize that command" in low
    ):
        if current_game and current_game not in game_queue and answer_attempts.get(current_game, 0) < 2:
            game_queue.insert(0, current_game)
        await find_and_open_next()
        return
    if any(label.lower() == "games" for label in labels) and not queue_loaded:
        await click_label(event.message, "Games", track=False)
        return
    if "answer in your p2 group" in low or ("not here" in low and "/open" in low):
        await follow_group_instruction(text)
        finished_games.add((current_game or "").lower())
        await find_and_open_next()
        return
    if "/join" in low and "administrator" in low:
        await create_p2_group()
        finished_games.add((current_game or "").lower())
        await find_and_open_next()
        return
    if "confirmed" in low and "/3" in low:
        if "3/3" in low:
            await follow_group_instruction("/open split-marks")
        return
    if text.count("·") >= 2 and "total marks" in low:
        await find_and_open_next()
        return
    if event.message.file:
        size = getattr(event.message.file, "size", 0) or 0
        if size > 20000000:
            text += "\nAttached file is too large to download."
        else:
            path = await event.download_media(file="/tmp")
            if path:
                text += "\nAttached file saved at %s" % path
    text = text.strip()
    if not text or not should_answer(text):
        return
    lock = chat_locks.setdefault(event.chat_id, asyncio.Lock())
    async with lock:
        try:
            reply = ensure_reply(text, await asyncio.to_thread(answer_task, event.chat_id, text))
        except Exception as error:
            reply = "I could not finish that attempt: %s" % error
        if state.get("paused"):
            return
        if can_send(text, reply) and "/join" not in reply.lower():
            if "reply to this message" in low:
                await event.reply(reply[:4000])
            else:
                await event.respond(reply[:4000])
            answer_attempts[current_game] = answer_attempts.get(current_game, 0) + 1
            awaiting_grade = True
        else:
            finished_games.add((current_game or "").lower())
            note_click(text[:400], "skipped this question and moved to the next")
            await find_and_open_next()


async def create_p2_group():
    global p2_chat, creating_group
    if creating_group or p2_chat is not None:
        return
    creating_group = True
    try:
        async for dialog in client.iter_dialogs():
            if (dialog.name or "").strip() == "TDS P2":
                p2_chat = dialog.entity
                watched_groups.add(dialog.id)
                break
        if p2_chat is None:
            from telethon.tl.functions.messages import CreateChatRequest

            created = await client(CreateChatRequest(["tdsiitmbot"], "TDS P2"))
            updates = getattr(created, "updates", created)
            chats = list(getattr(updates, "chats", None) or [])
            if not chats:
                raise RuntimeError("Telegram created no chat: %s" % type(created).__name__)
            p2_chat = chats[0]
            watched_groups.add(p2_chat.id)
        from telethon.tl.functions.messages import AddChatUserRequest, EditChatAdminRequest

        try:
            await client(AddChatUserRequest(p2_chat.id, "tdsiitmbot", 0))
        except Exception as error:
            if "already" not in str(error).lower():
                note_click("form a group", "could not add the bot: %s" % error)
        try:
            await client(EditChatAdminRequest(p2_chat.id, "tdsiitmbot", True))
        except Exception as error:
            note_click("form a group", "admin change failed: %s" % error)
        if "/join" not in group_commands_sent:
            group_commands_sent.add("/join")
            await client.send_message(p2_chat, "/join")
        note_click("form a group", "created or reused TDS P2, made the bot an admin, and sent /join")
    except Exception as error:
        creating_group = False
        note_click("form a group", "could not create the group: %s" % error)


async def follow_group_instruction(text):
    command = "/open split-marks" if "split-marks" in text.lower() else ""
    if not command or command in group_commands_sent or (p2_chat is None and not watched_groups):
        note_click(text, "P2 group is not registered, so no answer was sent in this chat")
        return
    group_commands_sent.add(command)
    targets = [p2_chat] if p2_chat is not None else list(watched_groups)
    for chat_id in targets:
        await client.send_message(chat_id, command)
    note_click(text, "sent %s in the P2 group" % command)


def can_send(text, reply):
    answer = (reply or "").strip()
    low = (text or "").lower()
    if not answer:
        return False
    if answer.lower() in {"none", "null", "n/a"} or answer.lower().endswith(" none"):
        return False
    if "attendance" in low and "@" not in answer:
        return False
    blocked = ("i'm sorry", "i can’t", "i can't", "i have created", "administrator")
    if any(part in answer.lower() for part in blocked):
        return False
    if answer.startswith("/") and not answer.lower().startswith("/answer"):
        return False
    return True


def ensure_reply(text, reply):
    if reply:
        return reply
    low = (text or "").lower()
    if "participation-2" in low and "whole number" in low:
        return "/answer participation-2 600"
    return ""


def answer_task(chat_id, text):
    import bot

    bot.packages_ready.wait(1)
    history = list(chat_history.get(chat_id, []))
    messages = [
        {
            "role": "system",
            "content": (
                "You are the student, replying from their own Telegram account to @tdsiitmbot. "
                "Read the games list and the latest task. Use run_python to calculate, download, "
                "or read an attached file. When a link is present, download it with run_python "
                "and send a User-Agent header of tds-bot/1.0. "
                "If the task asks for a whole-number guess, answer with one integer. "
                "Last time about half of 1,200 registered students answered and the result was 606, "
                "so a participation guess near 600 follows that lesson. "
                "Do not leave the answer empty when a number or a list is requested. "
                "If the latest message says the previous answer was wrong, correct it. "
                "Never send /open or /open_question. If the task says '/answer name ANSWER', "
                "reply with that command and replace ANSWER with the result. "
                "Download every link and every attached file with run_python before answering. "
                "Never claim that a group was created or that someone joined. "
                "A mark split must look like '0.5 reason' and stay under 200 characters. "
                "Call the json tool exactly once with the exact Telegram reply in answer. "
                "Match any format the task demands and add nothing around it."
            ),
        }
    ]
    messages.extend(history)
    if menu_text:
        text = "Games list:\n" + menu_text[:3000] + "\n\nLatest message:\n" + text
    messages.append({"role": "user", "content": text})
    final = ""
    for step in range(4):
        data = bot.groq(messages, step < 3)
        message = data["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        if calls and step < 3:
            finished = None
            python_calls = []
            for call in calls:
                function = call.get("function") or {}
                name = function.get("name") or ""
                try:
                    args = json.loads(function.get("arguments") or "{}")
                except Exception:
                    args = {}
                if not isinstance(args, dict):
                    args = {}
                if name == "json" or ("answer" in args and "code" not in args):
                    finished = args
                else:
                    python_calls.append((call, function, args))
            if finished is not None and not python_calls:
                final = json.dumps(finished)
                break
            messages.append(
                {
                    "role": "assistant",
                    "content": message.get("content") or "",
                    "tool_calls": calls,
                }
            )
            for call, function, args in python_calls:
                output = bot.run_python((args.get("code") or "")[:20000])
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "name": function.get("name") or "run_python",
                        "content": output,
                    }
                )
            if finished is not None:
                final = json.dumps(finished)
                break
            continue
        final = message.get("content") or ""
        break
    if not final:
        data = bot.groq(
            messages + [{"role": "user", "content": "Call the json tool now with the reply."}],
            True,
        )
        final = data["choices"][0]["message"].get("content") or ""
    parsed = bot.extract_json(final)
    reply = parsed.get("answer", final)
    if isinstance(reply, dict):
        reply = (
            reply.get("reply")
            or reply.get("text")
            or reply.get("command")
            or reply.get("message")
            or ""
        )
    reply = str(reply or "").strip()
    if reply.startswith("{") and reply.endswith("}"):
        try:
            wrapped = json.loads(reply)
        except Exception:
            wrapped = None
        if isinstance(wrapped, dict):
            reply = str(
                wrapped.get("reply")
                or wrapped.get("answer")
                or wrapped.get("text")
                or reply
            ).strip()
    saved = chat_history.setdefault(chat_id, [])
    saved.append({"role": "user", "content": text[:4000]})
    saved.append({"role": "assistant", "content": reply[:4000]})
    del saved[:-12]
    bot.append_log(
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "chat_id": chat_id,
            "question": text[:2000],
            "reply": reply[:2000],
            "source": "tdsiitmbot",
        }
    )
    return reply.strip()[:4000]
