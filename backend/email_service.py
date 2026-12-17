"""
email_service.py — Envío de emails transaccionales (facturas) por la API
HTTPS de Resend.

Por qué no SMTP: el plan Hobby de Railway bloquea el SMTP saliente, así que
Gmail o el buzón de Dondominio por SMTP no funcionan desde el servidor.

CONFIGURACIÓN (variables de entorno en Railway):
  RESEND_API_KEY   — clave de la API de Resend (re_...). Sin ella no se envía
                     nada y las facturas quedan guardadas en /data/invoices.
  EMAIL_FROM       — remitente, con el dominio verificado en Resend, p. ej.
                     "VETLLA <facturas@vetlla.es>". Resend NO permite enviar
                     desde @gmail.com.
  EMAIL_REPLY_TO   — (opcional) a dónde llegan las respuestas del cliente.
  EMAIL_BCC        — (opcional) copia oculta de cada factura enviada.
"""

import base64
import json
import logging
import os
import urllib.error
import urllib.request

logger = logging.getLogger("vetlla.email")

RESEND_URL = "https://api.resend.com/emails"
TIMEOUT_SECONDS = 20


class EmailError(Exception):
    """El envío ha fallado; la factura queda pendiente de reenviar."""


def _cfg(name: str) -> str:
    # Se lee en cada llamada para que un cambio de variable en Railway no
    # dependa del orden de importación.
    return os.getenv(name, "").strip()


def is_configured() -> bool:
    return bool(_cfg("RESEND_API_KEY") and _cfg("EMAIL_FROM"))


def send_email(
    *,
    to: str,
    subject: str,
    text: str,
    attachment_name: str | None = None,
    attachment_bytes: bytes | None = None,
    idempotency_key: str | None = None,
) -> str:
    """
    Envía un email y devuelve el ID de Resend. Lanza EmailError si falla.

    idempotency_key: si el mismo envío se reintenta (p. ej. tras un reinicio),
    Resend no manda un segundo email con la misma clave.
    """
    if not is_configured():
        raise EmailError("Resend no está configurado (faltan RESEND_API_KEY o EMAIL_FROM).")

    payload = {
        "from": _cfg("EMAIL_FROM"),
        "to": [to],
        "subject": subject,
        "text": text,
    }
    if _cfg("EMAIL_REPLY_TO"):
        payload["reply_to"] = _cfg("EMAIL_REPLY_TO")
    if _cfg("EMAIL_BCC"):
        payload["bcc"] = [_cfg("EMAIL_BCC")]
    if attachment_name and attachment_bytes:
        payload["attachments"] = [{
            "filename": attachment_name,
            "content": base64.b64encode(attachment_bytes).decode("ascii"),
        }]

    headers = {
        "Authorization": f"Bearer {_cfg('RESEND_API_KEY')}",
        "Content-Type": "application/json",
        "User-Agent": "vetlla-backend",
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key

    req = urllib.request.Request(
        RESEND_URL, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise EmailError(f"Resend respondió {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise EmailError(f"No se pudo conectar con Resend: {exc}") from exc

    email_id = body.get("id")
    if not email_id:
        raise EmailError(f"Respuesta inesperada de Resend: {str(body)[:300]}")
    return email_id
