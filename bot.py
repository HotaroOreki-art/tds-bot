import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BOT = os.environ["TELEGRAM_BOT_TOKEN"]
KEY = os.environ["OPENAI_API_KEY"]
PORT = int(os.environ.get("PORT", "8000"))
TG = f"https://api.telegram.org/bot{BOT}"


def post(url, payload, headers=None):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    with urllib.request.urlopen(req, timeout=90) as response:
        return json.loads(response.read().decode())


def http_error_text(error):
    try:
        body = error.read().decode()
        data = json.loads(body)
        detail = data.get("error") or {}
        code = detail.get("code") or ""
        message = detail.get("message") or body
    except Exception:
        code = ""
        message = str(error)
    if code in {"credit_balance_exhausted", "insufficient_quota"} or "no credits" in message.lower():
        return (
            "OpenAI has no credits left on this key. "
            "Add credits at https://platform.openai.com/settings/organization/billing/ "
            "and send the question again."
        )
    return message


def answer(question):
    payload = {
        "model": "gpt-4o-mini",
        "messages": [
            {
                "role": "system",
                "content": "Answer the question directly. Put the final result first.",
            },
            {"role": "user", "content": question},
        ],
    }
    headers = {"Authorization": f"Bearer {KEY}"}
    delay = 2
    for attempt in range(4):
        try:
            data = post("https://api.openai.com/v1/chat/completions", payload, headers)
            return data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as error:
            text = http_error_text(error)
            if error.code == 429 and "no credits" not in text.lower() and attempt < 3:
                time.sleep(delay)
                delay *= 2
                continue
            return text
        except Exception as error:
            return f"Could not solve that: {error}"
    return "OpenAI is busy. Send the question again in a minute."


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def serve():
    ThreadingHTTPServer(("0.0.0.0", PORT), Health).serve_forever()


def poll():
    offset = None
    while True:
        try:
            updates = post(
                f"{TG}/getUpdates",
                {"timeout": 25, "offset": offset},
            ).get("result", [])
            for update in updates:
                offset = update["update_id"] + 1
                message = update.get("message") or {}
                text = message.get("text") or ""
                if not text or text.startswith("/"):
                    continue
                reply = answer(text)
                post(
                    f"{TG}/sendMessage",
                    {"chat_id": message["chat"]["id"], "text": reply[:4000]},
                )
        except Exception:
            time.sleep(3)


if __name__ == "__main__":
    threading.Thread(target=poll, daemon=True).start()
    serve()
