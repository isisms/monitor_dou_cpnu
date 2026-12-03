import requests
import urllib3
from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

def enviar_mensagem_telegram(texto: str) -> dict:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("A variável TELEGRAM_BOT_TOKEN não está configurada.")

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"

    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": texto
    }

    resposta = requests.post(url, data=payload, timeout=30)
    resposta.raise_for_status()
    return resposta.json()
