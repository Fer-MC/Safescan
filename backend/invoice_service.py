"""
invoice_service.py — Factura en PDF del bono Easy y su envío por email.

Flujo (lo dispara el webhook de Stripe en segundo plano, y se reintenta al
arrancar la app para lo que quedara pendiente):
  1. Se asigna el número correlativo de la serie (solo una vez por compra).
  2. Se genera el PDF con ReportLab y se guarda en INVOICE_DIR.
  3. Si Resend está configurado, se envía al email del comprador.

Si algo falla, el crédito del cliente NO se toca: solo la factura queda
pendiente y se reintenta en el siguiente arranque.

Series:
  - Modo real (livemode): INVOICE_SERIES + contador, p. ej. 2026-001.
  - Modo test: TEST-001, con marca de agua «sin validez fiscal», para no
    gastar números de la serie real.

CONFIGURACIÓN (variables de entorno en Railway; el repositorio es público,
así que los datos del emisor NUNCA van en el código):
  INVOICE_ISSUER_NAME     — nombre y apellidos tal como constan en el alta
  INVOICE_ISSUER_NIF      — NIF del emisor
  INVOICE_ISSUER_ADDRESS  — domicilio fiscal completo
  INVOICE_SERIES          — prefijo de la serie real (por defecto "2026-")
  INVOICE_DIR             — carpeta de los PDF (por defecto, junto al
                            usage_store, es decir /data/invoices en Railway)

En modo real, si falta algún dato del emisor, la factura NO se emite (queda
pendiente, sin gastar número) y se registra un error en el log.

⚠️ Provisional: el formato debe validarlo el gestor, y desde julio de 2027
la emisión tendrá que cumplir Verifactu.
"""

import io
import logging
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

import email_service
import stripe_service
import usage_store

logger = logging.getLogger("vetlla.invoice")

TZ = ZoneInfo("Europe/Madrid")
TEST_SERIES = "TEST-"

NAVY = colors.HexColor("#1B2F4E")
ORANGE = colors.HexColor("#E8611A")
STEEL = colors.HexColor("#4A5568")
LIGHT = colors.HexColor("#F7F8FA")
WATERMARK = colors.Color(0.91, 0.38, 0.10, alpha=0.18)


def _cfg(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def invoice_dir() -> Path:
    custom = _cfg("INVOICE_DIR")
    if custom:
        return Path(custom)
    return usage_store.STORE_PATH.parent / "invoices"


def missing_issuer_fields() -> list[str]:
    return [n for n in ("INVOICE_ISSUER_NAME", "INVOICE_ISSUER_NIF", "INVOICE_ISSUER_ADDRESS") if not _cfg(n)]


def _issuer(livemode: bool) -> dict:
    if livemode:
        return {
            "name": _cfg("INVOICE_ISSUER_NAME"),
            "nif": _cfg("INVOICE_ISSUER_NIF"),
            "address": _cfg("INVOICE_ISSUER_ADDRESS"),
        }
    # En modo test se rellenan los huecos para poder probar sin el alta.
    return {
        "name": _cfg("INVOICE_ISSUER_NAME") or "Nombre Apellidos de Prueba",
        "nif": _cfg("INVOICE_ISSUER_NIF") or "00000000T",
        "address": _cfg("INVOICE_ISSUER_ADDRESS") or "Dirección de prueba",
    }


def _eur(cents: int) -> str:
    value = f"{cents / 100:,.2f}"  # 1,234.56
    return value.replace(",", "X").replace(".", ",").replace("X", ".") + " €"


def _fmt_date(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso).astimezone(TZ).strftime("%d/%m/%Y")
    except ValueError:
        return ""


def _pct(p: float | None) -> str:
    if p is None:
        return ""
    return (f"{p:.2f}".rstrip("0").rstrip(".")).replace(".", ",") + " %"


# --- PDF ---------------------------------------------------------------------
def render_pdf(record: dict, issuer: dict, *, test_mode: bool) -> bytes:
    """Dibuja la factura y devuelve los bytes del PDF."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setTitle(f"Factura {record['number']}")
    c.setAuthor(issuer["name"])
    W, H = A4
    left, right = 20 * mm, W - 20 * mm
    y = H - 25 * mm

    # Cabecera
    c.setFillColor(NAVY)
    c.setFont("Helvetica-Bold", 22)
    c.drawString(left, y, "VETLLA")
    c.setFont("Helvetica-Bold", 16)
    c.drawRightString(right, y + 4, "FACTURA")
    c.setFillColor(ORANGE)
    c.setFont("Helvetica-Bold", 11)
    c.drawRightString(right, y - 10, record["number"])
    y -= 22
    c.setStrokeColor(ORANGE)
    c.setLineWidth(1)
    c.line(left, y, right, y)

    # Fechas y referencia
    y -= 18
    c.setFont("Helvetica", 8)
    c.setFillColor(STEEL)
    c.drawString(left, y, "Fecha de factura")
    c.drawString(left + 120, y, "Fecha de operación")
    c.drawString(left + 240, y, "Referencia")
    y -= 12
    c.setFont("Helvetica", 9)
    c.setFillColor(colors.black)
    c.drawString(left, y, _fmt_date(record.get("issued_at")))
    c.drawString(left + 120, y, _fmt_date(record.get("paid_at")))
    c.drawString(left + 240, y, record.get("client_reference_id") or record.get("session_id", "")[:28])

    # Emisor / cliente
    y -= 28
    col2 = left + (right - left) / 2
    c.setFont("Helvetica-Bold", 8)
    c.setFillColor(ORANGE)
    c.drawString(left, y, "EMISOR")
    c.drawString(col2, y, "CLIENTE")
    c.setFont("Helvetica", 9)
    c.setFillColor(colors.black)

    billing = record.get("billing") or {}
    addr = billing.get("address") or {}
    tax_ids = ", ".join(t.get("value", "") for t in billing.get("tax_ids") or [] if t.get("value"))
    client_lines = [
        billing.get("name") or "",
        f"NIF/CIF: {tax_ids}" if tax_ids else "NIF/CIF: no aportado",
        " ".join(x for x in (addr.get("line1"), addr.get("line2")) if x),
        " ".join(x for x in (addr.get("postal_code"), addr.get("city")) if x),
        ", ".join(x for x in (addr.get("state"), addr.get("country")) if x),
        record.get("email") or "",
    ]
    issuer_lines = [issuer["name"], f"NIF: {issuer['nif']}", *_wrap(issuer["address"], 45)]

    for i, line in enumerate(issuer_lines):
        c.drawString(left, y - 13 - i * 11, line[:60])
    for i, line in enumerate([l for l in client_lines if l]):
        c.drawString(col2, y - 13 - i * 11, line[:60])
    y -= 13 + max(len(issuer_lines), len(client_lines)) * 11 + 18

    # Tabla de conceptos
    c.setFillColor(NAVY)
    c.rect(left, y - 6, right - left, 18, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(left + 6, y, "Descripción")
    c.drawRightString(right - 110, y, "Cant.")
    c.drawRightString(right - 6, y, "Base imponible")

    amounts = record.get("amounts") or {}
    y -= 24
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(left + 6, y, "VETLLA — Bono Easy")
    c.setFont("Helvetica", 9)
    c.drawRightString(right - 110, y, "1")
    c.drawRightString(right - 6, y, _eur(amounts.get("subtotal", 0)))
    y -= 12
    c.drawString(left + 6, y, f"{stripe_service.EASY_BUNDLE_CREDITS} informes de inspección de seguridad.")
    y -= 12
    c.drawString(left + 6, y, f"Válido hasta el {_fmt_date(record.get('valid_until'))}.")
    y -= 12
    c.setStrokeColor(colors.HexColor("#DDDDDD"))
    c.line(left, y, right, y)

    # Totales (importes tal cual los cobró Stripe)
    y -= 20
    c.drawRightString(right - 110, y, "Base imponible")
    c.drawRightString(right - 6, y, _eur(amounts.get("subtotal", 0)))
    y -= 14
    c.drawRightString(right - 110, y, f"IVA ({_pct(record.get('tax_percentage'))})".replace(" ()", ""))
    c.drawRightString(right - 6, y, _eur(amounts.get("tax", 0)))
    y -= 8
    c.setFillColor(LIGHT)
    c.rect(left + (right - left) / 2, y - 14, (right - left) / 2, 18, fill=1, stroke=0)
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 10)
    y -= 9
    c.drawRightString(right - 110, y, "TOTAL")
    c.drawRightString(right - 6, y, _eur(amounts.get("total", 0)))

    y -= 30
    c.setFont("Helvetica", 8)
    c.setFillColor(STEEL)
    c.drawString(left, y, "Pagado con tarjeta a través de Stripe.")

    # Pie
    c.drawString(left, 15 * mm, f"Factura {record['number']} · Generada con VETLLA · vetlla.es")

    if test_mode:
        c.saveState()
        c.setFillColor(WATERMARK)
        c.translate(W / 2, H / 2)
        c.rotate(35)
        c.setFont("Helvetica-Bold", 48)
        c.drawCentredString(0, 20, "DOCUMENTO DE PRUEBA")
        c.setFont("Helvetica-Bold", 26)
        c.drawCentredString(0, -20, "SIN VALIDEZ FISCAL")
        c.restoreState()

    c.showPage()
    c.save()
    return buf.getvalue()


def _wrap(text: str, width: int) -> list[str]:
    words, lines, cur = (text or "").split(), [], ""
    for w in words:
        if len(cur) + len(w) + 1 > width and cur:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        lines.append(cur)
    return lines or [""]


# --- Orquestación ------------------------------------------------------------
def process_invoice(session_id: str) -> str:
    """
    Lleva la factura de una compra tan lejos como se pueda: número → PDF →
    email. Es seguro llamarla varias veces (reintentos). Devuelve el estado
    final. Nunca lanza: los fallos quedan en el log y en el estado.
    """
    try:
        record = usage_store.get_invoice(session_id)
        if record is None:
            logger.error("Factura: no hay registro para la sesión %s", session_id)
            return "missing"
        if record.get("status") == "sent":
            return "sent"

        livemode = bool(record.get("livemode"))
        if livemode and missing_issuer_fields():
            logger.error(
                "FACTURA NO EMITIDA (%s): faltan %s en Railway. Se reintentará al arrancar.",
                session_id, ", ".join(missing_issuer_fields()),
            )
            return "pending"

        if record.get("tax_percentage") is None:
            pct = stripe_service.get_tax_percentage(session_id)
            if pct is not None:
                usage_store.set_invoice_status(session_id, record.get("status", "pending"), tax_percentage=pct)

        series = _cfg("INVOICE_SERIES", "2026-") if livemode else TEST_SERIES
        number = usage_store.allocate_invoice_number(session_id, series)
        record = usage_store.get_invoice(session_id) or record

        folder = invoice_dir()
        folder.mkdir(parents=True, exist_ok=True)
        pdf_path = folder / f"Factura_{number}.pdf"
        if not pdf_path.exists():
            pdf = render_pdf(record, _issuer(livemode), test_mode=not livemode)
            tmp = pdf_path.with_suffix(".tmp")
            tmp.write_bytes(pdf)
            tmp.replace(pdf_path)
            logger.info("Factura %s generada (%s)", number, session_id)
        usage_store.set_invoice_status(session_id, "generated", pdf=str(pdf_path))

        if not email_service.is_configured():
            logger.warning("Factura %s guardada pero NO enviada: Resend sin configurar.", number)
            return "generated"

        email_id = email_service.send_email(
            to=record["email"],
            subject=f"Tu factura {number} — VETLLA",
            text=(
                "Hola,\n\n"
                "Gracias por comprar el bono Easy de VETLLA. Te adjuntamos la factura "
                f"{number}.\n\n"
                f"Tu bono incluye {stripe_service.EASY_BUNDLE_CREDITS} informes, válidos hasta el "
                f"{_fmt_date(record.get('valid_until'))}. Para usarlos, entra en https://vetlla.es/app "
                "y descarga los informes con este mismo email.\n\n"
                "Un saludo,\nVETLLA"
            ),
            attachment_name=pdf_path.name,
            attachment_bytes=pdf_path.read_bytes(),
            idempotency_key=f"invoice-{number}",
        )
        usage_store.set_invoice_status(session_id, "sent", email_id=email_id)
        logger.info("Factura %s enviada a %s", number, record["email"])
        return "sent"
    except Exception:
        logger.exception("Error procesando la factura de la sesión %s (se reintentará al arrancar)", session_id)
        return "error"


def retry_unsent() -> None:
    """Al arrancar: reintenta las facturas que quedaron sin generar o sin enviar."""
    for session_id in usage_store.list_unsent_invoices():
        process_invoice(session_id)
