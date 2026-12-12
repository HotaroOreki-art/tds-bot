import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BOT = os.environ["TELEGRAM_BOT_TOKEN"]
KEY = os.environ["GROQ_API_KEY"]
PORT = int(os.environ.get("PORT", "8000"))
BASE = (
    os.environ.get("RENDER_EXTERNAL_URL")
    or os.environ.get("BASE_URL")
    or "https://tds-bot-16hk.onrender.com"
).rstrip("/")
LOG_URL = BASE + "/run.jsonl"
TG = "https://api.telegram.org/bot" + BOT
LOG_PATH = "/tmp/run.jsonl"

SYSTEM = (
    "You answer the latest Telegram message for a data-analysis grader. "
    "Earlier messages are context. Use run_python whenever a number, table, "
    "or file can be downloaded or calculated. Do not invent a figure you can compute. "
    "When the answer is ready, call the json tool once. "
    "Its answer field must match the shape the question asks for. "
    "Set log_url to an empty string. "
    "If the message is only setup, call json with answer set to ready."
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": "Run Python 3 and return stdout and stderr. Use print() to show the result.",
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string"}},
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "json",
            "description": "Submit the final answer. Call this once when you are done, instead of writing the answer as text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "answer": {"description": "The result, in the shape the question requested."},
                    "log_url": {"type": "string"},
                },
                "required": ["answer"],
            },
        },
    },
]

lock = threading.Lock()
chats = {}
packages_ready = threading.Event()
telethon_ready = threading.Event()
install_status = "Starting"
logs = []


def post(url, payload, headers=None, timeout=90):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "tds-bot/1.0",
            "Accept": "application/json",
            **(headers or {}),
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode())


def pip_install(packages, timeout):
    print("pip install " + " ".join(packages), flush=True)
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--timeout",
                "25",
                *packages,
            ],
            timeout=timeout,
            capture_output=True,
            text=True,
        )
    except subprocess.TimeoutExpired:
        return "timed out"
    if result.returncode != 0:
        return (result.stderr or result.stdout or "pip failed")[-500:]
    return ""


def install_packages():
    global install_status
    install_status = "Installing the Telegram library"
    print(install_status, flush=True)
    error = pip_install(["telethon"], 90)
    if error:
        install_status = "Telegram library failed: " + error.replace("\n", " ")
        print(install_status, flush=True)
        packages_ready.set()
        return
    telethon_ready.set()
    install_status = "Telegram library ready. Login works now."
    print(install_status, flush=True)
    data_error = pip_install(
        ["pandas", "numpy", "requests", "beautifulsoup4", "openpyxl"],
        180,
    )
    if data_error:
        install_status = "Login works. Data libraries failed: " + data_error.replace("\n", " ")
        print(install_status, flush=True)
    else:
        install_status = "Ready"
        print(install_status, flush=True)
    packages_ready.set()


def clean_env():
    env = os.environ.copy()
    for name in list(env):
        upper = name.upper()
        if any(part in upper for part in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
            env.pop(name, None)
    return env


def run_python(code):
    packages_ready.wait(timeout=90)
    handle, path = tempfile.mkstemp(suffix=".py", dir="/tmp")
    try:
        with os.fdopen(handle, "w") as script:
            script.write(code)
        try:
            proc = subprocess.run(
                [sys.executable, path],
                capture_output=True,
                timeout=30,
                env=clean_env(),
                cwd="/tmp",
            )
        except subprocess.TimeoutExpired:
            return "timed out after 30 seconds"
        out = proc.stdout.decode(errors="replace")
        err = proc.stderr.decode(errors="replace")
        text = out
        if err:
            text += ("\n" + err if text else err)
        if proc.returncode != 0:
            text = "exit %s\n%s" % (proc.returncode, text)
        text = text.strip() or "(no output)"
        return text[-4000:]
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def append_log(entry):
    line = json.dumps(entry, ensure_ascii=False)
    with lock:
        logs.append(line)
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def extract_json(text):
    raw = (text or "").strip()
    start = raw.find("{")
    if start < 0:
        return {"answer": raw[:500]}
    depth = 0
    for index, char in enumerate(raw[start:], start):
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                chunk = raw[start : index + 1]
                try:
                    parsed = json.loads(chunk)
                except Exception:
                    return {"answer": raw[:500]}
                if isinstance(parsed, dict) and "answer" in parsed:
                    return parsed
                return {"answer": parsed}
    return {"answer": raw[:500]}


def tool_failure_message(detail):
    try:
        data = json.loads(detail)
        failed = ((data.get("error") or {}).get("failed_generation")) or ""
    except Exception:
        failed = ""
    if not failed:
        return None
    try:
        generated = json.loads(failed)
    except Exception:
        return {"role": "assistant", "content": failed}
    arguments = generated.get("arguments") if isinstance(generated, dict) else None
    if isinstance(arguments, dict):
        return {"role": "assistant", "content": json.dumps(arguments)}
    return {"role": "assistant", "content": failed}


def groq(messages, use_tools):
    payload = {
        "model": "openai/gpt-oss-120b",
        "temperature": 0,
        "max_tokens": 1200,
        "messages": messages,
    }
    if use_tools:
        payload["tools"] = TOOLS
        payload["tool_choice"] = "auto"
    delay = 2
    for attempt in range(4):
        try:
            return post(
                "https://api.groq.com/openai/v1/chat/completions",
                payload,
                {"Authorization": "Bearer " + KEY},
            )
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")[:2000]
            if error.code == 429 and attempt < 3:
                time.sleep(delay)
                delay *= 2
                continue
            recovered = tool_failure_message(detail)
            if recovered:
                return {"choices": [{"message": recovered}]}
            raise RuntimeError("Groq HTTP %s %s" % (error.code, detail[:300])) from None


def solve(chat_id, text):
    deadline = time.time() + 200
    with lock:
        history = list(chats.get(chat_id, []))
    messages = [{"role": "system", "content": SYSTEM}] + history
    messages.append({"role": "user", "content": text})
    steps = []
    final = ""
    for step in range(6):
        use_tools = step < 5 and time.time() < deadline - 25
        data = groq(messages, use_tools)
        message = data["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        if calls and use_tools:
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
                if name == "json" or "answer" in args and "code" not in args:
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
                code = args.get("code") or ""
                output = run_python(code[:20000])
                steps.append({"code": code[:2000], "output": output[:2000]})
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
        data = groq(
            messages + [{"role": "user", "content": "Reply now with only the JSON object."}],
            False,
        )
        final = data["choices"][0]["message"].get("content") or ""
    obj = extract_json(final)
    obj["log_url"] = LOG_URL
    reply = json.dumps(obj, ensure_ascii=False)
    with lock:
        saved = chats.setdefault(chat_id, [])
        saved.append({"role": "user", "content": text})
        saved.append({"role": "assistant", "content": reply})
        del saved[:-16]
    append_log(
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "chat_id": chat_id,
            "question": text,
            "steps": steps,
            "reply": obj,
        }
    )
    return reply[:4000]


def respond(handler, status, content_type, body):
    if isinstance(body, str):
        body = body.encode()
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
    except Exception:
        return


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        import agent

        path = self.path.split("?", 1)[0]
        if path == "/setup" or path.startswith("/setup/"):
            status, content_type, body = agent.web_get(self.path)
            respond(self, status, content_type, body)
            return
        if path == "/run.jsonl":
            with lock:
                body = ("\n".join(logs) + ("\n" if logs else "")).encode()
            content_type = "application/x-ndjson"
        else:
            body = b'{"ok":true}'
            content_type = "application/json"
        respond(self, 200, content_type, body)

    def do_POST(self):
        import agent

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(min(length, 20000))
        status, content_type, body = agent.web_post(self.path, raw)
        respond(self, status, content_type, body)

    def log_message(self, format, *args):
        return


def serve():
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


def send(chat_id, text):
    post(TG + "/sendMessage", {"chat_id": chat_id, "text": text})


def poll():
    offset = None
    while True:
        try:
            updates = post(
                TG + "/getUpdates",
                {"timeout": 25, "offset": offset},
                timeout=40,
            ).get("result", [])
            for update in updates:
                offset = update["update_id"] + 1
                message = update.get("message") or update.get("edited_message") or {}
                chat = message.get("chat") or {}
                if "id" not in chat:
                    continue
                text = message.get("text") or message.get("caption") or ""
                try:
                    if not text:
                        reply = json.dumps(
                            {"answer": "no text in that message", "log_url": LOG_URL}
                        )
                    else:
                        reply = solve(chat["id"], text)
                except Exception as error:
                    reply = json.dumps(
                        {"answer": "internal error: %s" % error, "log_url": LOG_URL}
                    )
                try:
                    send(chat["id"], reply)
                except Exception:
                    time.sleep(2)
                    try:
                        send(chat["id"], reply[:3500])
                    except Exception:
                        pass
        except Exception:
            time.sleep(3)


def keepalive():
    url = BASE + "/health"
    while True:
        time.sleep(240)
        try:
            urllib.request.urlopen(url, timeout=30)
        except Exception:
            pass


if __name__ == "__main__":
    import agent

    threading.Thread(target=install_packages, daemon=True).start()
    threading.Thread(target=poll, daemon=True).start()
    threading.Thread(target=keepalive, daemon=True).start()
    agent.start()
    serve()
