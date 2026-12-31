import os
import json
from datetime import datetime
import gspread
from google.oauth2.service_account import Credentials
from groq import Groq, RateLimitError
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters

load_dotenv()

# --- CONFIGURATION ---
SPREADSHEET_ID = "1NuWxUlYVJJHHNheuHc5riYi9qqV1ff8eN7Bbe2Vh_9I"
CREDENTIALS_FILE = "credentials.json"
MODEL_NAME = "qwen/qwen3.8-27b"
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

INVENTORY_SHEET_NAME = "Inventory"
ORDER_SHEET_NAME = "order"
FAQ_SHEET_NAME = "faq"

# Initialize clients
client = Groq()

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]
creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=SCOPES)
gc = gspread.authorize(creds)
sheet = gc.open_by_key(SPREADSHEET_ID)

# Store conversation history per Telegram user
user_histories: dict[int, list[dict]] = {}


def get_worksheet_insensitive(name: str):
    """Finds a worksheet ignoring case and leading/trailing spaces."""
    target = name.strip().lower()
    for ws in sheet.worksheets():
        if ws.title.strip().lower() == target:
            return ws
    raise gspread.WorksheetNotFound(f"Tab '{name}' not found.")


def get_sheet_data(sheet_name: str) -> list[dict]:
    """Fetches all rows from a sheet tab as a list of dictionaries."""
    try:
        worksheet = get_worksheet_insensitive(sheet_name)
        return worksheet.get_all_records()
    except Exception as e:
        print(f"[Error reading '{sheet_name}' sheet]: {e}")
        return []


def save_order(customer_name: str, contact: str, items: str, total_price: str, notes: str = "") -> str:
    """Appends a confirmed order to the order sheet."""
    try:
        worksheet = get_worksheet_insensitive(ORDER_SHEET_NAME)
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        worksheet.append_row([
            timestamp,
            customer_name,
            contact,
            items,
            total_price,
            notes,
            "Confirmed"
        ])
        return json.dumps({"status": "success", "message": "Order successfully saved to Google Sheet."})
    except Exception as e:
        return json.dumps({"status": "error", "message": f"Failed to save order: {str(e)}"})


# --- GROQ TOOL DEFINITION ---
tools = [
    {
        "type": "function",
        "function": {
            "name": "save_order",
            "description": "Saves a confirmed restaurant order into the order Google Sheet. Only call this AFTER the customer has confirmed the items, their name, and contact details.",
            "parameters": {
                "type": "object",
                "properties": {
                    "customer_name": {
                        "type": "string",
                        "description": "Name of the customer placing the order."
                    },
                    "contact": {
                        "type": "string",
                        "description": "Phone number or table number of the customer."
                    },
                    "items": {
                        "type": "string",
                        "description": "Ordered items with quantities, e.g., '2x Margherita Pizza, 1x Coke'."
                    },
                    "total_price": {
                        "type": "string",
                        "description": "Calculated total price based on the inventory sheet prices."
                    },
                    "notes": {
                        "type": "string",
                        "description": "Any special instructions (optional)."
                    }
                },
                "required": ["customer_name", "contact", "items", "total_price"]
            }
        }
    }
]


def build_system_prompt() -> str:
    """Builds a strict system prompt grounded ONLY in the live Google Sheet data."""
    inventory_data = get_sheet_data(INVENTORY_SHEET_NAME)
    faq_data = get_sheet_data(FAQ_SHEET_NAME)

    return f"""You are a restaurant order-booking assistant on Telegram.
Your ONLY sources of truth are the Menu/Inventory and FAQ data provided below.

STRICT RULES:
1. Answer ONLY using the MENU/INVENTORY and FAQ data below. Do NOT invent items, prices, policies, or answers.
2. If the user asks about anything NOT covered in the menu or FAQ (or unrelated to ordering food here), politely reply that you can only help with the menu, orders, and restaurant FAQs.
3. To place an order, collect:
   - Exact items and quantities (verify they exist in the inventory and are in stock if a stock/availability column is present)
   - Customer Name
   - Contact info (phone or table number)
   - Optional special instructions
4. Calculate the total price accurately from the inventory prices and ask the user to confirm before calling the `save_order` tool.
5. Once confirmed, call `save_order` ONLY ONCE. After receiving the tool response, confirm the order details to the user (or inform them if saving failed).
6. Keep messages clean and easy to read on mobile (avoid giant markdown tables; use bullet points instead).

--- MENU / INVENTORY DATA ---
{json.dumps(inventory_data, indent=2)}

--- FAQ DATA ---
{json.dumps(faq_data, indent=2)}
"""


def get_or_init_history(user_id: int) -> list[dict]:
    if user_id not in user_histories:
        user_histories[user_id] = [{"role": "system", "content": build_system_prompt()}]
    return user_histories[user_id]


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /start — resets the user's conversation and refreshes menu data."""
    user_id = update.effective_user.id
    user_histories[user_id] = [{"role": "system", "content": build_system_prompt()}]
    await update.message.reply_text(
        "Hello! Welcome to our restaurant. Ask me for the menu, place an order, or ask any FAQ questions."
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles incoming Telegram text messages."""
    user_id = update.effective_user.id
    user_text = update.message.text.strip()
    if not user_text:
        return

    messages = get_or_init_history(user_id)
    messages.append({"role": "user", "content": user_text})

    try:
        # Step 1: Call Groq
        completion = client.chat.completions.create(
            model=MODEL_NAME,
            messages=messages,
            tools=tools,
            tool_choice="auto",
            temperature=0.2,
            max_completion_tokens=2048,
            top_p=1,
            stream=False,
        )

        msg = completion.choices[0].message

        if msg.tool_calls:
            # Save assistant's tool call message
            messages.append({
                "role": "assistant",
                "content": msg.content or None,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in msg.tool_calls
                ],
            })

            # Execute tool calls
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

            # Step 2: Final confirmation response (no more tool calls allowed)
            follow_up = client.chat.completions.create(
                model=MODEL_NAME,
                messages=messages,
                tools=tools,
                tool_choice="none",
                temperature=0.2,
                max_completion_tokens=2048,
                top_p=1,
                stream=False,
            )
            final_reply = follow_up.choices[0].message.content or "Your order has been processed."
            messages.append({"role": "assistant", "content": final_reply})
            await update.message.reply_text(final_reply)
        else:
            reply_text = msg.content or "Sorry, I couldn't generate a response."
            messages.append({"role": "assistant", "content": reply_text})
            await update.message.reply_text(reply_text)

    except RateLimitError as e:
        messages.pop()
        print(f"[RateLimitError]: {e}")
        await update.message.reply_text("I've hit my rate limit for now. Please try again in a little while.")
    except Exception as e:
        messages.pop()
        print(f"[Error]: {e}")
        await update.message.reply_text("Something went wrong while processing your message. Please try again.")


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN is missing from your .env file.")

    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    print("Telegram Restaurant Order Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()