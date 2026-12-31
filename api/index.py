import os
import json
from datetime import datetime
import requests
import gspread
from google.oauth2.service_account import Credentials
from groq import Groq, RateLimitError
from flask import Flask, request, jsonify

app = Flask(__name__)

# --- CONFIGURATION ---
SPREADSHEET_ID = "1NuWxUlYVJJHHNheuHc5riYi9qqV1ff8eN7Bbe2Vh_9I"
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
INVENTORY_SHEET_NAME = "Inventory"
ORDER_SHEET_NAME = "order"
FAQ_SHEET_NAME = "faq"

FALLBACK_MODELS = [
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
]

client = Groq()

# Load Google credentials from Vercel Environment Variable
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
creds_dict = json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"])
creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
gc = gspread.authorize(creds)
sheet = gc.open_by_key(SPREADSHEET_ID)

# In-memory history (resets on Vercel cold starts)
user_histories: dict[int, list[dict]] = {}


def get_worksheet_insensitive(name: str):
    target = name.strip().lower()
    for ws in sheet.worksheets():
        if ws.title.strip().lower() == target:
            return ws
    raise gspread.WorksheetNotFound(f"Tab '{name}' not found.")


def get_sheet_data(sheet_name: str) -> list[dict]:
    try:
        return get_worksheet_insensitive(sheet_name).get_all_records()
    except Exception as e:
        print(f"[Error reading '{sheet_name}' sheet]: {e}")
        return []


def save_order(customer_name: str, contact: str, items: str, total_price: str, notes: str = "") -> str:
    try:
        worksheet = get_worksheet_insensitive(ORDER_SHEET_NAME)
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        worksheet.append_row([timestamp, customer_name, contact, items, total_price, notes, "Confirmed"])
        return json.dumps({"status": "success", "message": "Order successfully saved to Google Sheet."})
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Failed to save order: {str(e)}"})


tools = [
    {
        "type": "function",
        "function": {
            "name": "save_order",
            "description": "Saves a confirmed restaurant order into the order Google Sheet. Only call this AFTER the customer has confirmed the items, their name, and contact details.",
            "parameters": {
                "type": "object",
                "properties": {
                    "customer_name": {"type": "string"},
                    "contact": {"type": "string"},
                    "items": {"type": "string"},
                    "total_price": {"type": "string"},
                    "notes": {"type": "string"},
                },
                "required": ["customer_name", "contact", "items", "total_price"],
            },
        },
    }
]


def build_system_prompt() -> str:
    inventory_data = get_sheet_data(INVENTORY_SHEET_NAME)
    faq_data = get_sheet_data(FAQ_SHEET_NAME)
    return f"""You are a restaurant order-booking assistant on Telegram.
Your ONLY sources of truth are the Menu/Inventory and FAQ data provided below.

STRICT RULES:
1. Answer ONLY using the MENU/INVENTORY and FAQ data below. Do NOT invent items, prices, policies, or answers.
2. If the user asks about anything NOT covered in the menu or FAQ, politely reply that you can only help with the menu, orders, and restaurant FAQs.
3. To place an order, collect: exact items and quantities, Customer Name, Contact info (phone or table number), and optional special instructions.
4. Calculate the total price accurately from the inventory prices and ask the user to confirm before calling `save_order`.
5. Once confirmed, call `save_order` ONLY ONCE. After receiving the tool response, confirm the order details to the user.

--- MENU / INVENTORY DATA ---
{json.dumps(inventory_data, indent=2)}

--- FAQ DATA ---
{json.dumps(faq_data, indent=2)}
"""


def create_completion(messages, tool_choice="auto"):
    last_err = None
    for model in FALLBACK_MODELS:
        try:
            kwargs = {
                "model": model,
                "messages": messages,
                "tools": tools,
                "tool_choice": tool_choice,
                "temperature": 0.2,
                "max_completion_tokens": 2048,
                "top_p": 1,
                "stream": False,
            }
            if model.startswith("openai/gpt-oss"):
                kwargs["reasoning_effort"] = "medium"
            return client.chat.completions.create(**kwargs)
        except RateLimitError as e:
            print(f"[RateLimit on {model}], trying next...")
            last_err = e
    raise last_err


def generate_reply(chat_id: int, user_text: str) -> str:
    if user_text.strip().lower() in {"/start", "reset"}:
        user_histories[chat_id] = [{"role": "system", "content": build_system_prompt()}]
        return "Hello! Welcome to our restaurant. Ask me for the menu, place an order, or ask any FAQ questions."

    if chat_id not in user_histories:
        user_histories[chat_id] = [{"role": "system", "content": build_system_prompt()}]

    messages = user_histories[chat_id]
    messages.append({"role": "user", "content": user_text})

    try:
        completion = create_completion(messages, tool_choice="auto")
        msg = completion.choices[0].message

        if msg.tool_calls:
            messages.append({
                "role": "assistant",
                "content": msg.content or None,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                    for tc in msg.tool_calls
                ],
            })
            for tc in msg.tool_calls:
                if tc.function.name == "save_order":
                    args = json.loads(tc.function.arguments)
                    result = save_order(**args)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": "save_order",
                        "content": result,
                    })

            follow_up = create_completion(messages, tool_choice="none")
            reply = follow_up.choices[0].message.content or "Your order has been processed."
            messages.append({"role": "assistant", "content": reply})
            return reply
        else:
            reply = msg.content or "Sorry, I couldn't generate a response."
            messages.append({"role": "assistant", "content": reply})
            return reply
    except RateLimitError:
        messages.pop()
        return "I've hit my rate limit for now. Please try again in a little while."
    except Exception as e:
        messages.pop()
        print(f"[Error]: {e}")
        return "Something went wrong while processing your message. Please try again."


def send_telegram_message(chat_id: int, text: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    requests.post(url, json={"chat_id": chat_id, "text": text}, timeout=15)


@app.route("/", methods=["GET"])
def home():
    return "Telegram Restaurant Order Bot is live on Vercel!", 200


@app.route("/webhook", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":
        return "Webhook endpoint is active!", 200

    data = request.get_json(silent=True) or {}
    message = data.get("message") or data.get("edited_message")
    if message and "text" in message:
        chat_id = message["chat"]["id"]
        text = message["text"]
        reply = generate_reply(chat_id, text)
        send_telegram_message(chat_id, reply)
    return jsonify({"ok": True}), 200


@app.route("/webhook", methods=["POST"])
def webhook():
    data = request.get_json(silent=True) or {}
    message = data.get("message") or data.get("edited_message")
    if message and "text" in message:
        chat_id = message["chat"]["id"]
        text = message["text"]
        reply = generate_reply(chat_id, text)
        send_telegram_message(chat_id, reply)
    return jsonify({"ok": True}), 200