"""
stripe_service.py — Integración con Stripe para el tier Easy (bono de 5
informes, pago único, modo invitado — sin cuenta ni contraseña).

Flujo:
  1. El usuario pulsa "Comprar bono" en la landing.
  2. El backend crea una Stripe Checkout Session (hosted, guest) y devuelve
     la URL de Stripe; el navegador redirige ahí.
  3. Stripe cobra y redirige de vuelta a success_url / cancel_url.
  4. En paralelo (no depende del navegador), Stripe llama a nuestro webhook
     con checkout.session.completed — ahí se cargan los créditos, NO en el
     redirect: el redirect puede interrumpirse (cerrar pestaña, perder red)
     y el webhook es la única fuente de verdad de que se ha cobrado.

Comfort (suscripción) NO se integra todavía — requiere cuentas de usuario
y base de datos. Este módulo es exclusivamente para Easy.

CONFIGURACIÓN NECESARIA (variables de entorno):
  STRIPE_SECRET_KEY       — clave secreta (modo test: sk_test_...)
  STRIPE_WEBHOOK_SECRET   — secreto de firma del webhook (whsec_...), se
                            obtiene al dar de alta el endpoint en Stripe.
  STRIPE_PRICE_ID_EASY    — precio del bono en el catálogo (price_...).
  STRIPE_TAX_RATE_ID      — IVA 21 % exclusivo (txr_...). NO Stripe Tax.
  PUBLIC_BASE_URL         — URL pública del sitio, p.ej.
                            https://web-production-8ad37.up.railway.app
                            Necesaria porque detrás del proxy de Railway la
                            app no puede deducir con fiabilidad su propia
                            URL https (ver nota en main.py).

Sin las claves, el módulo lanza un error claro en vez de fallar en silencio.
"""

import logging
import os
import uuid

import stripe

logger = logging.getLogger("vetlla.stripe")

STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "").strip()
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
# Precio del bono en el catálogo de Stripe (price_...) y tipo de IVA fijo del
# 21 %, EXCLUSIVO (se suma al precio): txr_...  El importe y el IVA viven en
# el panel de Stripe, no en el código.
STRIPE_PRICE_ID_EASY = os.getenv("STRIPE_PRICE_ID_EASY", "").strip()
STRIPE_TAX_RATE_ID = os.getenv("STRIPE_TAX_RATE_ID", "").strip()

# Bono Easy: 5 informes, pago único, válido 12 meses.
# La validez se aplica en usage_store.BUNDLE_VALIDITY_DAYS.
EASY_BUNDLE_CREDITS = 5

# Venta solo en península y Baleares (IVA general). Canarias (35, 38),
# Ceuta (51) y Melilla (52) tienen otro régimen: esas compras se reembolsan.
EXCLUDED_POSTAL_PREFIXES = ("35", "38", "51", "52")

stripe.api_key = STRIPE_SECRET_KEY


class StripeConfigError(Exception):
    """Falta configuración de Stripe (claves no puestas todavía)."""


def missing_config() -> list[str]:
    """Variables necesarias para vender el bono que faltan por configurar."""
    return [
        name for name, value in (
            ("STRIPE_SECRET_KEY", STRIPE_SECRET_KEY),
            ("STRIPE_PRICE_ID_EASY", STRIPE_PRICE_ID_EASY),
            ("STRIPE_TAX_RATE_ID", STRIPE_TAX_RATE_ID),
        ) if not value
    ]


def is_configured() -> bool:
    return not missing_config()


def create_easy_checkout_session(*, success_url: str, cancel_url: str) -> str:
    """
    Crea una Checkout Session alojada por Stripe para el bono Easy y devuelve
    la URL a la que redirigir. Modo invitado: sin cuenta ni contraseña.

    Sin precio o sin IVA configurados NO se vende (503): cobrar sin IVA por
    un fallo de configuración es peor que no vender.
    """
    missing = missing_config()
    if missing:
        raise StripeConfigError(
            "Falta configurar " + ", ".join(missing) + ". La compra del bono Easy no está disponible todavía."
        )

    session = stripe.checkout.Session.create(
        mode="payment",
        # Solo tarjeta (Apple Pay y Google Pay van como tarjeta). Así, si
        # algún día se activa en el panel un método diferido (SEPA...), no se
        # cuela aquí sin que el webhook esté preparado para él.
        allowed_payment_method_types=["card"],
        line_items=[
            {
                "price": STRIPE_PRICE_ID_EASY,
                "quantity": 1,
                "tax_rates": [STRIPE_TAX_RATE_ID],
            }
        ],
        # Datos de factura: dirección completa y NIF/CIF obligatorios.
        billing_address_collection="required",
        tax_id_collection={"enabled": True, "required": "if_supported"},
        # Referencia propia para enlazar pago, bono y factura.
        client_reference_id=f"easy-{uuid.uuid4().hex[:16]}",
        locale="auto",
        success_url=success_url,
        cancel_url=cancel_url,
        metadata={"product": "easy_bundle", "credits": str(EASY_BUNDLE_CREDITS)},
    )
    return session.url


def verify_webhook(payload: bytes, sig_header: str) -> dict:
    """
    Verifica la firma del webhook y devuelve el evento como DICCIONARIO PLANO.
    Sin la verificación, cualquiera que conociera la URL podría enviarnos
    eventos falsos y auto-cargarse créditos gratis.

    Se devuelve dict y no el objeto Event del SDK a propósito: el objeto
    StripeObject no soporta .get() y hace saltar un AttributeError en cuanto
    se accede a él como un diccionario normal. Convertirlo aquí, en un único
    sitio, evita ese fallo en todo el código que consume el evento.

    Lanza SignatureVerificationError si la firma no es válida.
    """
    if not STRIPE_WEBHOOK_SECRET:
        raise StripeConfigError(
            "Falta configurar STRIPE_WEBHOOK_SECRET. No se puede verificar el webhook de Stripe."
        )
    event = stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET)
    if hasattr(event, "to_dict_recursive"):
        return event.to_dict_recursive()
    if hasattr(event, "to_dict"):
        return dict(event.to_dict())
    return dict(event)


def _as_dict(obj) -> dict:
    """Acepta dict o StripeObject y devuelve siempre un dict manejable."""
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    for meth in ("to_dict_recursive", "to_dict"):
        if hasattr(obj, meth):
            try:
                return dict(getattr(obj, meth)())
            except Exception:
                pass
    try:
        return dict(obj)
    except Exception:
        return {}


def get_event_id(event) -> str:
    """ID único del evento de Stripe, usado para no procesar dos veces un reintento."""
    return _as_dict(event).get("id", "") or ""


def get_event_type(event) -> str:
    return _as_dict(event).get("type", "") or ""


def _session_of(event) -> dict:
    data = _as_dict(_as_dict(event).get("data"))
    return _as_dict(data.get("object"))


def is_paid_session(event) -> bool:
    """
    True solo si el pago está realmente cobrado.

    checkout.session.completed también se dispara con payment_status
    'unpaid' o 'no_payment_required' (métodos de pago diferidos, pagos
    pendientes de confirmación). Cargar créditos en esos casos sería
    entregar producto sin haber cobrado.
    """
    return _session_of(event).get("payment_status") == "paid"


def is_easy_bundle(event) -> bool:
    """
    True si esta compra corresponde al bono Easy. Hoy es el único producto
    con self-checkout, pero dejarlo explícito evita que en el futuro un
    evento de Comfort acabe cargando créditos de Easy por error.
    """
    session = _session_of(event)
    metadata = _as_dict(session.get("metadata"))
    # Si no hay metadata (sesiones creadas antes de añadirla), se asume Easy
    # porque es el único producto con checkout automático en esta fase.
    return metadata.get("product", "easy_bundle") == "easy_bundle"


def extract_paid_email(event) -> str | None:
    """
    Extrae el email que la persona escribió en el Checkout de Stripe.
    Devuelve None si el evento no trae ninguno.
    """
    session = _session_of(event)
    details = _as_dict(session.get("customer_details"))
    return details.get("email") or session.get("customer_email")


def get_session(event) -> dict:
    """La Checkout Session que trae el evento, como dict plano."""
    return _session_of(event)


def is_livemode(event) -> bool:
    return bool(_as_dict(event).get("livemode"))


def extract_billing(event) -> dict:
    """
    Datos de factura que la persona escribió en el Checkout: nombre o razón
    social, email, dirección y NIF/CIF.
    """
    session = _session_of(event)
    details = _as_dict(session.get("customer_details"))
    address = _as_dict(details.get("address"))
    tax_ids = [
        {"type": _as_dict(t).get("type", ""), "value": _as_dict(t).get("value", "")}
        for t in (details.get("tax_ids") or [])
    ]
    return {
        "name": details.get("business_name") or details.get("name") or "",
        "email": details.get("email") or session.get("customer_email") or "",
        "address": {
            "line1": address.get("line1") or "",
            "line2": address.get("line2") or "",
            "postal_code": address.get("postal_code") or "",
            "city": address.get("city") or "",
            "state": address.get("state") or "",
            "country": address.get("country") or "",
        },
        "tax_ids": tax_ids,
    }


def extract_amounts(event) -> dict:
    """Importes reales cobrados por Stripe, en céntimos. No se recalcula nada."""
    session = _session_of(event)
    totals = _as_dict(session.get("total_details"))
    return {
        "currency": (session.get("currency") or "eur").lower(),
        "subtotal": session.get("amount_subtotal") or 0,
        "tax": totals.get("amount_tax") or 0,
        "total": session.get("amount_total") or 0,
    }


def outside_sales_territory(billing: dict) -> str | None:
    """
    Devuelve el motivo si la dirección de facturación está fuera de
    península y Baleares, o None si está dentro.
    """
    address = billing.get("address") or {}
    country = (address.get("country") or "").upper()
    postal = (address.get("postal_code") or "").strip()
    if country != "ES":
        return f"país {country or 'desconocido'}"
    if postal.startswith(EXCLUDED_POSTAL_PREFIXES):
        return f"código postal {postal}"
    return None


def refund_session(event) -> str:
    """
    Reembolsa íntegramente el pago de esta sesión. La clave de idempotencia
    evita un doble reembolso si Stripe reintenta el webhook.
    """
    session = _session_of(event)
    payment_intent = session.get("payment_intent")
    if isinstance(payment_intent, dict):
        payment_intent = payment_intent.get("id")
    if not payment_intent:
        raise ValueError("La sesión no tiene payment_intent que reembolsar")
    refund = stripe.Refund.create(
        payment_intent=payment_intent,
        reason="requested_by_customer",
        metadata={"motivo": "fuera_de_territorio"},
        idempotency_key=f"refund-territory-{session.get('id')}",
    )
    return refund.id


def get_tax_percentage(session_id: str) -> float | None:
    """
    Tipo de IVA aplicado en la sesión, leído de Stripe (no del código).
    Devuelve None si no se puede consultar.
    """
    try:
        items = stripe.checkout.Session.list_line_items(session_id, expand=["data.taxes"])
        for item in items.data:
            # En stripe-python 16 los objetos no admiten .get(): pasar a dict.
            for tax in (_as_dict(item).get("taxes") or []):
                rate = _as_dict(_as_dict(tax).get("rate"))
                if rate.get("percentage") is not None:
                    return float(rate["percentage"])
    except Exception:
        logger.exception("No se pudo leer el tipo de IVA de la sesión %s", session_id)
    if STRIPE_TAX_RATE_ID:
        try:
            return float(stripe.TaxRate.retrieve(STRIPE_TAX_RATE_ID).percentage)
        except Exception:
            logger.exception("No se pudo leer el tax rate %s", STRIPE_TAX_RATE_ID)
    return None
