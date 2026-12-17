"""
main.py — Aplicación FastAPI de VETLLA.

RUTAS:
  GET  /                    -> landing.html (página comercial)
  GET  /app                 -> index.html (la app: foto -> análisis -> informe)
  GET  /aviso-legal         -> aviso-legal.html (placeholder, pendiente de contenido legal)
  GET  /privacidad          -> privacidad.html (placeholder, pendiente de contenido legal)
  GET  /faq                 -> faq.html
  GET  /como-funciona       -> como-funciona.html
  GET  /api/health          -> estado del servicio
  POST /api/analyze         -> analiza imagen con Claude Vision (param: lang)
  POST /api/report          -> genera informe Word (param: lang, email, incluye la foto)
  POST /api/checkout/easy   -> crea una Stripe Checkout Session para el bono Easy
  POST /api/stripe/webhook  -> recibe confirmaciones de pago de Stripe (carga créditos)

CÓMO PROBAR LOCALMENTE:
  pip install -r requirements.txt
  echo "ANTHROPIC_API_KEY=sk-ant-xxxxxxx" > .env
  uvicorn main:app --reload --port 8000
"""

# CRÍTICO: Cargar .env PRIMERO, antes de importar config
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    env_file = Path(__file__).parent / ".env"
    if env_file.exists():
        load_dotenv(dotenv_path=str(env_file), override=False)
        print(f"✅ .env cargado desde {env_file}")
    else:
        print(f"⚠️  No encontré {env_file} — intentando variables de entorno del sistema")
except ImportError:
    print("⚠️  python-dotenv no instalado, intentando variables de entorno")

import json
import logging

from fastapi import BackgroundTasks, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse as _RedirectResponse  # usado en el middleware de dominio
from fastapi.responses import JSONResponse, FileResponse, StreamingResponse

from config import settings, validate_runtime
from claude_service import analizar_imagen, AnalysisError
from report_service import generar_informe
from i18n import normalize_lang
from usage_store import (
    is_valid_email, normalize_email,
    consume_if_allowed, refund_consumption, apply_paid_checkout, mark_event_processed,
)
import stripe_service
import invoice_service

logging.basicConfig(level=logging.INFO if not settings.debug else logging.DEBUG)
logger = logging.getLogger("vetlla")

app = FastAPI(title=settings.app_name)

# --- Redirección de dominios secundarios al dominio principal ------------
# vetya.es cubre la confusión ll/y del castellano pero no debe servir
# contenido propio: cualquier visita ahí (o a www.vetya.es) se redirige con
# un 301 permanente a vetlla.es, conservando ruta y query string.
#
# Se hace a nivel de aplicación (no solo de DNS/registrador) para que
# vetya.es tenga también un certificado SSL válido -- si el redirect fuera
# solo del registrador y ese dominio no tuviera su propio certificado,
# entrar por https://vetya.es podría dar un aviso de seguridad antes de
# llegar siquiera a redirigir.
PRIMARY_DOMAIN = os.getenv("PRIMARY_DOMAIN", "vetlla.es").strip().lower()
SECONDARY_DOMAINS = {
    d.strip().lower()
    for d in os.getenv("SECONDARY_DOMAINS", "vetya.es,www.vetya.es").split(",")
    if d.strip()
}


@app.middleware("http")
async def redirect_secondary_domains(request: Request, call_next):
    host = request.headers.get("host", "").split(":")[0].lower()
    if host in SECONDARY_DOMAINS:
        target = f"https://{PRIMARY_DOMAIN}{request.url.path}"
        if request.url.query:
            target += f"?{request.url.query}"
        return _RedirectResponse(url=target, status_code=301)
    return await call_next(request)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

# URL pública del sitio. Detrás del proxy de Railway el TLS se termina fuera
# del contenedor, así que request.base_url puede devolver http:// y Stripe
# rechazaría esa URL de retorno. Se configura explícitamente por entorno:
#   PUBLIC_BASE_URL=https://web-production-8ad37.up.railway.app
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")


def _public_base_url(request: Request) -> str:
    """URL pública fiable. Si no está configurada, deduce y fuerza https."""
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL
    base = str(request.base_url).rstrip("/")
    if base.startswith("http://") and "localhost" not in base and "127.0.0.1" not in base:
        base = "https://" + base[len("http://"):]
    return base


@app.on_event("startup")
async def _startup():
    for problem in validate_runtime():
        logger.warning("CONFIG: %s", problem)
    if not stripe_service.is_configured():
        logger.warning("CONFIG: Stripe sin configurar: %s", ", ".join(stripe_service.missing_config()))
    # Facturas que quedaron pendientes (fallo, reinicio, Resend sin configurar).
    # En un hilo aparte para no retrasar el arranque si Stripe o Resend tardan.
    import threading
    threading.Thread(target=invoice_service.retry_unsent, daemon=True).start()


# --- Landing (página comercial) --------------------------------------------
@app.get("/")
async def landing():
    return FileResponse(FRONTEND_DIR / "landing.html")


# --- App (herramienta de análisis) -----------------------------------------
@app.get("/app")
async def app_page():
    return FileResponse(FRONTEND_DIR / "index.html")


# --- Páginas legales -------------------------------------------------------
# Placeholders: el contenido definitivo depende de datos fiscales pendientes.
@app.get("/aviso-legal")
async def aviso_legal():
    return FileResponse(FRONTEND_DIR / "aviso-legal.html")


@app.get("/privacidad")
async def privacidad():
    return FileResponse(FRONTEND_DIR / "privacidad.html")


# --- Páginas de contenido ----------------------------------------------
@app.get("/faq")
async def faq_page():
    return FileResponse(FRONTEND_DIR / "faq.html")


@app.get("/como-funciona")
async def como_funciona_page():
    return FileResponse(FRONTEND_DIR / "como-funciona.html")


# --- Salud -----------------------------------------------------------------
@app.get("/api/health")
async def health():
    problems = validate_runtime()
    return {"status": "ok" if not problems else "config_error", "issues": problems}


# --- Análisis --------------------------------------------------------------
@app.post("/api/analyze")
async def analyze(
    request: Request,
    file: UploadFile = File(...),
    lang: str = Form("es"),
):
    if file.content_type not in settings.allowed_mime:
        return JSONResponse(
            status_code=415,
            content={"error": "bad_type", "message": "Sube una imagen JPG, PNG o WEBP."},
        )

    image_bytes = await file.read()
    if not image_bytes:
        return JSONResponse(
            status_code=400,
            content={"error": "empty", "message": "El archivo está vacío."},
        )
    if len(image_bytes) > settings.max_image_bytes:
        return JSONResponse(
            status_code=413,
            content={"error": "too_large", "message": "La imagen supera el tamaño máximo (5 MB)."},
        )

    try:
        resultado = analizar_imagen(image_bytes, file.content_type, lang=normalize_lang(lang))
    except AnalysisError as exc:
        return JSONResponse(status_code=exc.status, content={"error": "analysis", "message": exc.message})
    except Exception:
        logger.exception("Error inesperado en /api/analyze")
        return JSONResponse(
            status_code=500,
            content={"error": "internal", "message": "Error inesperado al analizar la imagen."},
        )

    return JSONResponse(content={"data": resultado})


# --- Informe Word ----------------------------------------------------------
@app.post("/api/report")
async def report(
    payload: str = Form(...),
    empresa: str = Form(""),
    centro: str = Form(""),
    responsable: str = Form(""),
    resp_zona: str = Form(""),
    supervisor: str = Form(""),
    lang: str = Form("es"),
    email: str = Form(...),
    image: UploadFile | None = File(None),
):
    # --- Gate de email + tope de 1 informe gratuito (whitelist exenta) ---
    email_norm = normalize_email(email)
    if not is_valid_email(email_norm):
        return JSONResponse(
            status_code=400,
            content={"error": "bad_email", "message": "Introduce un email válido para descargar el informe."},
        )

    try:
        analisis = json.loads(payload)
    except json.JSONDecodeError:
        return JSONResponse(status_code=400, content={"error": "bad_payload", "message": "Datos de análisis inválidos."})

    image_bytes = None
    if image is not None:
        image_bytes = await image.read()
        if image_bytes and len(image_bytes) > settings.max_image_bytes:
            image_bytes = None

    # Comprobar permiso Y consumir en una sola operación atómica: evita que
    # dos descargas simultáneas del mismo email se cuelen las dos.
    # Se consume ANTES de generar; si la generación falla, se devuelve el
    # crédito más abajo para no cobrarle un informe que nunca recibió.
    consumed = consume_if_allowed(email_norm)
    if not consumed:
        return JSONResponse(
            status_code=403,
            content={
                "error": "limit_reached",
                "message": "Has usado tu análisis gratuito. Contacta con nosotros para seguir.",
            },
        )

    lang = normalize_lang(lang)
    try:
        buffer = generar_informe(
            analisis,
            empresa=empresa.strip()[:120],
            centro=centro.strip()[:120],
            responsable=responsable.strip()[:120],
            resp_zona=resp_zona.strip()[:120],
            supervisor=supervisor.strip()[:120],
            lang=lang,
            image_bytes=image_bytes,
        )
    except Exception:
        # El informe no se ha llegado a generar: se devuelve lo consumido
        # para no cobrarle al usuario un informe que nunca recibió.
        logger.exception("Error generando el informe — devolviendo lo consumido")
        refund_consumption(email_norm, consumed)
        return JSONResponse(
            status_code=500,
            content={"error": "report_failed", "message": "No se pudo generar el informe. Inténtalo de nuevo."},
        )

    from i18n import report_strings
    filename = report_strings(lang)["filename"]
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --- Stripe: compra del bono Easy (5 informes, pago único) -----------------
@app.post("/api/checkout/easy")
async def checkout_easy(request: Request):
    """
    Crea una Stripe Checkout Session para el bono Easy y devuelve su URL.
    El frontend redirige el navegador a esa URL. No se crea ninguna cuenta
    ni se pide contraseña — Stripe pide el email dentro de su propio
    formulario de pago (modo invitado).
    """
    base_url = _public_base_url(request)
    try:
        checkout_url = stripe_service.create_easy_checkout_session(
            success_url=f"{base_url}/app?checkout=success",
            cancel_url=f"{base_url}/?checkout=cancelled",
        )
    except stripe_service.StripeConfigError as exc:
        logger.warning("Stripe no configurado: %s", exc)
        return JSONResponse(status_code=503, content={"error": "stripe_not_configured", "message": str(exc)})
    except Exception:
        logger.exception("Error creando la sesión de Stripe Checkout")
        return JSONResponse(
            status_code=502,
            content={"error": "stripe_error", "message": "No se pudo iniciar el pago. Inténtalo de nuevo."},
        )

    return JSONResponse(content={"checkout_url": checkout_url})


# --- Stripe: webhook (fuente de verdad de los pagos) ------------------------
@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request, background_tasks: BackgroundTasks):
    """
    Recibe los eventos de Stripe. Cuando se confirma el pago del bono Easy
    (checkout.session.completed con payment_status 'paid'):
      1. Si la dirección está fuera de península y Baleares, reembolsa y no
         acredita nada.
      2. En una sola escritura atómica: carga los créditos al email del
         Checkout, registra la factura pendiente y marca el evento como
         procesado. Si esa escritura falla se responde 500 y Stripe reintenta.
      3. Responde 200 y genera y envía la factura en segundo plano. Si la
         factura falla, el crédito no se toca: se reintenta al arrancar.

    El endpoint hay que darlo de alta en Stripe (Workbench -> Webhooks) con
    el evento checkout.session.completed, y su "Signing secret" va en
    STRIPE_WEBHOOK_SECRET.
    """
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    try:
        event = stripe_service.verify_webhook(payload, sig_header)
    except stripe_service.StripeConfigError as exc:
        logger.warning("Webhook de Stripe recibido pero no configurado: %s", exc)
        return JSONResponse(status_code=503, content={"error": "stripe_not_configured"})
    except Exception:
        logger.warning("Webhook de Stripe con firma inválida — descartado.")
        return JSONResponse(status_code=400, content={"error": "invalid_signature"})

    event_type = stripe_service.get_event_type(event)
    if event_type != "checkout.session.completed":
        # Otros eventos: 200 para que Stripe no los reintente en bucle.
        return JSONResponse(content={"received": True, "ignored": event_type})

    event_id = stripe_service.get_event_id(event)
    session = stripe_service.get_session(event)
    session_id = session.get("id") or ""

    # Solo pagos realmente cobrados (no 'unpaid' ni 'no_payment_required').
    if not stripe_service.is_paid_session(event):
        logger.warning("Sesión %s completada pero NO pagada (%s) — no se cargan créditos.", session_id, event_id)
        return JSONResponse(content={"received": True, "unpaid": True})

    if not stripe_service.is_easy_bundle(event):
        logger.info("Compra que no es el bono Easy (%s) — sin créditos que cargar.", event_id)
        return JSONResponse(content={"received": True, "not_easy_bundle": True})

    billing = stripe_service.extract_billing(event)
    email = billing.get("email") or stripe_service.extract_paid_email(event)
    if not email:
        # Cobro real sin poder vincular el bono a nadie: hay que resolverlo a mano.
        logger.error("PAGO SIN EMAIL (%s, %s) — cobro sin créditos cargados. Revisar en Stripe.", session_id, event_id)
        return JSONResponse(content={"received": True, "no_email": True})

    # Fuera de territorio (Canarias, Ceuta, Melilla, extranjero): reembolso.
    motivo = stripe_service.outside_sales_territory(billing)
    if motivo:
        try:
            refund_id = stripe_service.refund_session(event)
        except Exception:
            logger.exception("No se pudo reembolsar la sesión %s (%s) — Stripe reintentará.", session_id, motivo)
            return JSONResponse(status_code=500, content={"error": "refund_failed"})
        mark_event_processed(event_id)
        logger.warning("Compra fuera de territorio (%s): sesión %s reembolsada (%s). Sin créditos.",
                       motivo, session_id, refund_id)
        return JSONResponse(content={"received": True, "refunded": True})

    email_norm = normalize_email(email)
    invoice = {
        "session_id": session_id,
        "client_reference_id": session.get("client_reference_id") or "",
        "livemode": stripe_service.is_livemode(event),
        "billing": billing,
        "amounts": stripe_service.extract_amounts(event),
        "tax_percentage": None,
    }
    try:
        applied = apply_paid_checkout(
            event_id, session_id, email_norm, stripe_service.EASY_BUNDLE_CREDITS, invoice
        )
    except Exception:
        # Nada ha quedado marcado: el reintento de Stripe lo procesará entero.
        logger.exception("ERROR guardando la compra %s (%s) — Stripe reintentará.", session_id, event_id)
        return JSONResponse(status_code=500, content={"error": "store_failed"})

    if not applied:
        logger.info("Evento %s / sesión %s ya procesado — ignorado (reintento).", event_id, session_id)
        return JSONResponse(content={"received": True, "duplicate": True})

    logger.info("Bono Easy cargado: %s +%d créditos (sesión %s, evento %s)",
                email_norm, stripe_service.EASY_BUNDLE_CREDITS, session_id, event_id)
    background_tasks.add_task(invoice_service.process_invoice, session_id)
    return JSONResponse(content={"received": True})
