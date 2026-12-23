import os
import json
import logging
import httpx
import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import FastAPI, Request, Query, HTTPException
from fastapi.responses import PlainTextResponse
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="WhatsApp Debt Ledger Bot (Tajer Bot)")

# اعدادات المتغيرات من البيئة
VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN")
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN")
PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_ID")
DATABASE_URL = os.getenv("DATABASE_URL")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

genai_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

SYSTEM_PROMPT = """
انت محاسب ذكي لبوت دفتر ديون يمني. استخرج البيانات من رسالة التاجر (النصية او الصوتية) وارجع JSON فقط بدون اي نص اضافي:
{
  "intent": "DEBT" | "PAYMENT" | "STATEMENT" | "SUMMARY" | "UNKNOWN",
  "customer_name": "اسم الزبون ان وجد او null",
  "amount": 0.0,
  "currency": "YER" | "SAR" | "USD",
  "note": "ملاحظة قصيرة ان وجدت"
}
قواعد:
- اذا قال "سجل على فلان" او "عليه" او "اخذ" فالعملية DEBT.
- اذا قال "سدد" او "دفع" او "استلمت من" فالعملية PAYMENT.
- اذا قال "كشف فلان" او "كم على فلان" فالعملية STATEMENT.
- اذا قال "ملخص" او "كم لي في السوق" فالعملية SUMMARY.
- العملة الافتراضية YER الا اذا ذكر سعودي (SAR) او دولار (USD).
"""

CURRENCY_LABELS = {
    "YER": "ريال يمني",
    "SAR": "ريال سعودي",
    "USD": "دولار",
}


def get_db_connection():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured.")
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)


def init_db():
    if not DATABASE_URL:
        logger.warning("DATABASE_URL not set; skipping DB initialization.")
        return
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS transactions (
                    id SERIAL PRIMARY KEY,
                    merchant_phone VARCHAR(50) NOT NULL,
                    customer_name VARCHAR(255) NOT NULL,
                    tx_type VARCHAR(20) NOT NULL CHECK (tx_type IN ('DEBT', 'PAYMENT')),
                    amount NUMERIC(15, 2) NOT NULL,
                    currency VARCHAR(10) NOT NULL DEFAULT 'YER',
                    note TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_transactions_merchant_customer
                ON transactions (merchant_phone, customer_name);
                """
            )
        conn.commit()
    logger.info("Database initialized successfully.")


@app.on_event("startup")
def on_startup():
    init_db()


def add_transaction(
    merchant_phone: str,
    customer_name: str,
    tx_type: str,
    amount: float,
    currency: str,
    note: str = "",
):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO transactions (merchant_phone, customer_name, tx_type, amount, currency, note)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (merchant_phone, customer_name.strip(), tx_type, amount, currency, note or ""),
            )
        conn.commit()


def get_customer_balance(merchant_phone: str, customer_name: str):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    currency,
                    COALESCE(SUM(CASE WHEN tx_type = 'DEBT' THEN amount ELSE -amount END), 0) AS balance
                FROM transactions
                WHERE merchant_phone = %s AND customer_name ILIKE %s
                GROUP BY currency
                """,
                (merchant_phone, f"%{customer_name.strip()}%"),
            )
            balances = cur.fetchall()

            cur.execute(
                """
                SELECT customer_name, tx_type, amount, currency, note, created_at
                FROM transactions
                WHERE merchant_phone = %s AND customer_name ILIKE %s
                ORDER BY created_at DESC
                LIMIT 10
                """,
                (merchant_phone, f"%{customer_name.strip()}%"),
            )
            recent = cur.fetchall()
    return balances, recent


def get_market_summary(merchant_phone: str):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    currency,
                    COALESCE(SUM(CASE WHEN tx_type = 'DEBT' THEN amount ELSE -amount END), 0) AS total_balance
                FROM transactions
                WHERE merchant_phone = %s
                GROUP BY currency
                HAVING COALESCE(SUM(CASE WHEN tx_type = 'DEBT' THEN amount ELSE -amount END), 0) <> 0
                """,
                (merchant_phone,),
            )
            totals = cur.fetchall()

            cur.execute(
                """
                SELECT
                    customer_name,
                    currency,
                    COALESCE(SUM(CASE WHEN tx_type = 'DEBT' THEN amount ELSE -amount END), 0) AS balance
                FROM transactions
                WHERE merchant_phone = %s
                GROUP BY customer_name, currency
                HAVING COALESCE(SUM(CASE WHEN tx_type = 'DEBT' THEN amount ELSE -amount END), 0) > 0
                ORDER BY balance DESC
                LIMIT 20
                """,
                (merchant_phone,),
            )
            customers = cur.fetchall()
    return totals, customers


async def send_whatsapp_message(to_phone: str, text: str):
    url = f"https://graph.facebook.com/v21.0/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "text",
        "text": {"body": text},
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(url, headers=headers, json=payload)
        if res.status_code >= 400:
            logger.error("WhatsApp API error: %s %s", res.status_code, res.text)


async def download_whatsapp_audio(media_id: str) -> tuple[bytes, str]:
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.get(f"https://graph.facebook.com/v21.0/{media_id}", headers=headers)
        res.raise_for_status()
        meta = res.json()
        media_url = meta.get("url")
        mime_type = meta.get("mime_type", "audio/ogg")
        audio_res = await client.get(media_url, headers=headers)
        audio_res.raise_for_status()
        return audio_res.content, mime_type


def parse_message_with_ai(
    text: str = None,
    audio_bytes: bytes = None,
    mime_type: str = "audio/ogg",
) -> dict:
    if not genai_client:
        raise RuntimeError("GEMINI_API_KEY is not configured.")

    contents = []
    if audio_bytes:
        contents.append(types.Part.from_bytes(data=audio_bytes, mime_type=mime_type))
        contents.append("حلل هذه الرسالة الصوتية واستخرج بيانات العملية حسب التعليمات.")
    elif text:
        contents.append(text)
    else:
        return {"intent": "UNKNOWN"}

    response = genai_client.models.generate_content(
        model="gemini-2.5-flash",
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )

    try:
        data = json.loads(response.text)
    except Exception as exc:
        logger.error("Failed to parse Gemini JSON: %s | raw=%s", exc, response.text)
        return {"intent": "UNKNOWN"}

    return data


def format_amount(amount) -> str:
    val = float(amount)
    if val.is_integer():
        return f"{int(val):,}"
    return f"{val:,.2f}"


def handle_parsed_intent(merchant_phone: str, data: dict) -> str:
    intent = (data.get("intent") or "UNKNOWN").upper()
    customer_name = (data.get("customer_name") or "").strip()
    currency = (data.get("currency") or "YER").upper()
    if currency not in CURRENCY_LABELS:
        currency = "YER"
    currency_ar = CURRENCY_LABELS[currency]
    note = (data.get("note") or "").strip()

    try:
        amount = float(data.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0.0

    if intent == "DEBT":
        if not customer_name or amount <= 0:
            return "لم افهم اسم الزبون او المبلغ بشكل واضح. مثال: سجل على احمد 5000 يمني."
        add_transaction(merchant_phone, customer_name, "DEBT", amount, currency, note)
        balances, _ = get_customer_balance(merchant_phone, customer_name)
        bal_lines = [
            f"- {format_amount(b['balance'])} {CURRENCY_LABELS.get(b['currency'], b['currency'])}"
            for b in balances
            if float(b["balance"]) != 0
        ]
        bal_text = "\n".join(bal_lines) if bal_lines else "0"
        note_line = f"\nالملاحظة: {note}" if note else ""
        return (
            f"تم تسجيل دين جديد بنجاح:\n"
            f"الزبون: {customer_name}\n"
            f"المبلغ: {format_amount(amount)} {currency_ar}{note_line}\n"
            f"الرصيد الحالي عليه:\n{bal_text}"
        )

    if intent == "PAYMENT":
        if not customer_name or amount <= 0:
            return "لم افهم اسم الزبون او مبلغ السداد بشكل واضح. مثال: سدد احمد 3000 يمني."
        add_transaction(merchant_phone, customer_name, "PAYMENT", amount, currency, note)
        balances, _ = get_customer_balance(merchant_phone, customer_name)
        bal_lines = [
            f"- {format_amount(b['balance'])} {CURRENCY_LABELS.get(b['currency'], b['currency'])}"
            for b in balances
            if float(b["balance"]) != 0
        ]
        bal_text = "\n".join(bal_lines) if bal_lines else "تم السداد بالكامل (الرصيد 0)"
        note_line = f"\nالملاحظة: {note}" if note else ""
        return (
            f"تم تسجيل سداد بنجاح:\n"
            f"الزبون: {customer_name}\n"
            f"المبلغ المسدد: {format_amount(amount)} {currency_ar}{note_line}\n"
            f"الرصيد المتبقي:\n{bal_text}"
        )

    if intent == "STATEMENT":
        if not customer_name:
            return "اذكر اسم الزبون المطلوب كشف حسابه. مثال: كشف احمد."
        balances, recent = get_customer_balance(merchant_phone, customer_name)
        if not recent:
            return f"لا توجد حركات مسجلة للزبون: {customer_name}"
        lines = [f"كشف حساب الزبون: {customer_name}", ""]
        lines.append("الرصيد الصافي:")
        for b in balances:
            c_label = CURRENCY_LABELS.get(b["currency"], b["currency"])
            lines.append(f"- {format_amount(b['balance'])} {c_label}")
        lines.append("")
        lines.append("اخر العمليات:")
        for r in recent:
            t_label = "دين" if r["tx_type"] == "DEBT" else "سداد"
            c_label = CURRENCY_LABELS.get(r["currency"], r["currency"])
            dt = r["created_at"].strftime("%Y-%m-%d") if r["created_at"] else ""
            n_txt = f" ({r['note']})" if r["note"] else ""
            lines.append(f"- [{dt}] {t_label}: {format_amount(r['amount'])} {c_label}{n_txt}")
        return "\n".join(lines)

    if intent == "SUMMARY":
        totals, customers = get_market_summary(merchant_phone)
        if not totals:
            return "لا توجد ديون قائمة في السوق حاليا."
        lines = ["ملخص الديون في السوق:", ""]
        lines.append("الاجمالي حسب العملة:")
        for t in totals:
            c_label = CURRENCY_LABELS.get(t["currency"], t["currency"])
            lines.append(f"- {format_amount(t['total_balance'])} {c_label}")
        if customers:
            lines.append("")
            lines.append("اعلى الزبائن مديونية:")
            for c in customers:
                c_label = CURRENCY_LABELS.get(c["currency"], c["currency"])
                lines.append(f"- {c['customer_name']}: {format_amount(c['balance'])} {c_label}")
        return "\n".join(lines)

    return (
        "لم افهم طلبك. يمكنك ارسال نص او رسالة صوتية مثل:\n"
        "- سجل على محمد 15000 يمني\n"
        "- سدد محمد 5000\n"
        "- كشف محمد\n"
        "- ملخص السوق"
    )


@app.get("/")
def health_check():
    return {"status": "ok", "service": "tajer-bot"}


@app.get("/webhook")
def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    if hub_mode == "subscribe" and hub_verify_token == VERIFY_TOKEN:
        return PlainTextResponse(content=hub_challenge or "", status_code=200)
    raise HTTPException(status_code=403, detail="Verification token mismatch")


@app.post("/webhook")
async def receive_webhook(request: Request):
    body = await request.json()
    try:
        entries = body.get("entry", [])
        for entry in entries:
            for change in entry.get("changes", []):
                value = change.get("value", {})
                messages = value.get("messages", [])
                for msg in messages:
                    from_phone = msg.get("from")
                    msg_type = msg.get("type")

                    parsed = None
                    if msg_type == "text":
                        text_body = msg.get("text", {}).get("body", "")
                        parsed = parse_message_with_ai(text=text_body)
                    elif msg_type == "audio":
                        media_id = msg.get("audio", {}).get("id")
                        if media_id:
                            audio_bytes, mime_type = await download_whatsapp_audio(media_id)
                            parsed = parse_message_with_ai(
                                audio_bytes=audio_bytes, mime_type=mime_type
                            )
                    else:
                        await send_whatsapp_message(
                            from_phone,
                            "يرجى ارسال رسالة نصية او صوتية فقط.",
                        )
                        continue

                    if parsed:
                        reply = handle_parsed_intent(from_phone, parsed)
                        await send_whatsapp_message(from_phone, reply)
    except Exception as exc:
        logger.exception("Error processing webhook: %s", exc)

    return {"status": "received"}
