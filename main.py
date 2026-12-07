import os
import logging
import asyncio
from fastapi import FastAPI, Request
from contextlib import asynccontextmanager
import httpx
from bot_handler import handle_update
from dashboard import router as dashboard_router
from database import init_db

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "")


async def set_webhook():
    if not TELEGRAM_TOKEN or not WEBHOOK_URL:
        logger.warning("TELEGRAM_TOKEN or WEBHOOK_URL not set — skipping webhook registration.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/setWebhook"
    async with httpx.AsyncClient() as client:
        r = await client.post(url, json={
            "url": f"{WEBHOOK_URL}/webhook",
            # callback_query = toques en los botones de las alertas
            "allowed_updates": ["message", "edited_message", "callback_query"],
        })
        logger.info(f"Webhook set: {r.json()}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        init_db()
    except Exception as e:
        logger.warning(f"DB init failed: {e}")
    await set_webhook()
    # Sin scheduler interno: el analisis diario corre en GitHub Actions
    # (ver scheduler.py y run_analisis.py), para que Render pueda dormir la app.
    yield


app = FastAPI(lifespan=lifespan)
app.include_router(dashboard_router)


@app.get("/")
async def root():
    return {"status": "FutGanza Bot running ⚽"}


@app.post("/webhook")
async def webhook(request: Request):
    data = await request.json()
    # Lanzamos el procesamiento en segundo plano y respondemos "ok" al instante.
    # Si esperasemos aqui a que termine (ej. un /picks que tarda varios minutos),
    # Telegram reintentaria el mismo mensaje por timeout, duplicando el analisis.
    asyncio.create_task(handle_update(data))
    return {"ok": True}
