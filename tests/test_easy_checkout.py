"""Pruebas del flujo de compra del bono Easy: checkout, webhook y factura."""
import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

import main
import stripe_service
import usage_store


def _signed(event: dict) -> tuple[bytes, dict]:
    """Firma el evento igual que Stripe, con el secreto del webhook de prueba."""
    payload = json.dumps(event).encode()
    ts = str(int(time.time()))
    sig = hmac.new(b"whsec_test_fake", f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return payload, {"stripe-signature": f"t={ts},v1={sig}", "content-type": "application/json"}


def _event(event_id="evt_1", session_id="cs_test_1", postal="08700", country="ES", paid="paid", livemode=False):
    return {
        "id": event_id, "object": "event", "type": "checkout.session.completed", "livemode": livemode,
        "data": {"object": {
            "id": session_id, "object": "checkout.session", "payment_status": paid,
            "payment_intent": "pi_test_1", "client_reference_id": "easy-abc123",
            "currency": "eur", "amount_subtotal": 1500, "amount_total": 1815,
            "total_details": {"amount_tax": 315, "amount_discount": 0, "amount_shipping": 0},
            "metadata": {"product": "easy_bundle", "credits": "5"},
            "customer_details": {
                "email": "Compras@Empresa.es", "name": "Ana Pérez", "business_name": "Tejidos Ejemplo S.L.",
                "address": {"line1": "Calle Mayor 1", "line2": None, "postal_code": postal,
                            "city": "Igualada", "state": "B", "country": country},
                "tax_ids": [{"type": "eu_vat", "value": "ESB12345678"}],
            },
        }},
    }


@pytest.fixture
def client():
    with TestClient(main.app) as c:
        yield c


# --- Checkout ------------------------------------------------------------------
def test_checkout_envia_precio_iva_nif_y_direccion(client, fake_stripe):
    r = client.post("/api/checkout/easy")
    assert r.status_code == 200
    assert r.json()["checkout_url"].startswith("https://checkout.stripe.com/")
    p = fake_stripe.calls[-1]["params"]
    assert p["line_items[0][price]"] == ["price_test_easy"]
    assert p["line_items[0][tax_rates][0]"] == ["txr_test_iva21"]
    assert p["allowed_payment_method_types[0]"] == ["card"]
    assert "payment_method_types[0]" not in p
    assert p["billing_address_collection"] == ["required"]
    assert p["tax_id_collection[enabled]"] == ["true"]
    assert p["tax_id_collection[required]"] == ["if_supported"]
    assert p["client_reference_id"][0].startswith("easy-")
    assert p["success_url"] == ["https://vetlla.es/app?checkout=success"]


def test_checkout_sin_iva_configurado_no_vende(client, fake_stripe, monkeypatch):
    monkeypatch.setattr(stripe_service, "STRIPE_TAX_RATE_ID", "")
    r = client.post("/api/checkout/easy")
    assert r.status_code == 503
    assert "STRIPE_TAX_RATE_ID" in r.json()["message"]
    assert fake_stripe.calls == []


# --- Webhook -----------------------------------------------------------------------
def test_pago_carga_creditos_y_genera_factura_test(client, fake_stripe):
    payload, headers = _signed(_event())
    r = client.post("/api/stripe/webhook", content=payload, headers=headers)
    assert r.status_code == 200 and r.json() == {"received": True}
    assert usage_store.get_credits("compras@empresa.es") == 5

    inv = usage_store.get_invoice("cs_test_1")
    assert inv["number"] == "TEST-001"
    assert inv["status"] == "generated"  # Resend no configurado en pruebas
    assert inv["tax_percentage"] == 21.0
    assert inv["amounts"] == {"currency": "eur", "subtotal": 1500, "tax": 315, "total": 1815}
    with open(inv["pdf"], "rb") as f:
        assert f.read(5) == b"%PDF-"


def test_reintento_no_duplica_creditos_ni_factura(client, fake_stripe):
    payload, headers = _signed(_event())
    client.post("/api/stripe/webhook", content=payload, headers=headers)
    payload, headers = _signed(_event())
    r = client.post("/api/stripe/webhook", content=payload, headers=headers)
    assert r.json().get("duplicate") is True
    assert usage_store.get_credits("compras@empresa.es") == 5
    # Mismo pago con otro ID de evento: tampoco duplica.
    payload, headers = _signed(_event(event_id="evt_2"))
    r = client.post("/api/stripe/webhook", content=payload, headers=headers)
    assert r.json().get("duplicate") is True
    assert usage_store.get_credits("compras@empresa.es") == 5


def test_facturas_correlativas(client, fake_stripe):
    for n in (1, 2):
        payload, headers = _signed(_event(event_id=f"evt_{n}", session_id=f"cs_test_{n}"))
        client.post("/api/stripe/webhook", content=payload, headers=headers)
    assert usage_store.get_invoice("cs_test_1")["number"] == "TEST-001"
    assert usage_store.get_invoice("cs_test_2")["number"] == "TEST-002"


@pytest.mark.parametrize("postal,country", [("35001", "ES"), ("38001", "ES"), ("51001", "ES"),
                                            ("52001", "ES"), ("75001", "FR")])
def test_fuera_de_territorio_reembolsa_sin_creditos(client, fake_stripe, postal, country):
    payload, headers = _signed(_event(postal=postal, country=country))
    r = client.post("/api/stripe/webhook", content=payload, headers=headers)
    assert r.json().get("refunded") is True
    assert usage_store.get_credits("compras@empresa.es") == 0
    assert usage_store.get_invoice("cs_test_1") is None
    refund = [c for c in fake_stripe.calls if "/v1/refunds" in c["url"]][0]
    assert refund["params"]["payment_intent"] == ["pi_test_1"]
    assert refund["headers"].get("Idempotency-Key") == "refund-territory-cs_test_1"


def test_reembolso_fallido_pide_reintento(client, fake_stripe):
    fake_stripe.fail_refund = True
    payload, headers = _signed(_event(postal="35001"))
    r = client.post("/api/stripe/webhook", content=payload, headers=headers)
    assert r.status_code == 500
    # No marcado: el reintento de Stripe volverá a intentarlo.
    assert usage_store.mark_event_processed_if_new("evt_1") is True


def test_pago_no_cobrado_no_carga(client, fake_stripe):
    payload, headers = _signed(_event(paid="unpaid"))
    r = client.post("/api/stripe/webhook", content=payload, headers=headers)
    assert r.json().get("unpaid") is True
    assert usage_store.get_credits("compras@empresa.es") == 0


def test_firma_invalida(client):
    payload, headers = _signed(_event())
    headers["stripe-signature"] = "t=1,v1=deadbeef"
    assert client.post("/api/stripe/webhook", content=payload, headers=headers).status_code == 400


def test_fallo_de_escritura_pide_reintento_sin_marcar(client, fake_stripe, monkeypatch):
    def boom(_data):
        raise OSError("disco lleno")
    monkeypatch.setattr(usage_store, "_write_store", boom)
    payload, headers = _signed(_event())
    r = client.post("/api/stripe/webhook", content=payload, headers=headers)
    assert r.status_code == 500
    monkeypatch.undo()
    assert usage_store.get_credits("compras@empresa.es") == 0
    r = client.post("/api/stripe/webhook", content=payload, headers=headers)
    assert r.json() == {"received": True}
    assert usage_store.get_credits("compras@empresa.es") == 5


def test_modo_real_sin_emisor_no_gasta_numero(client, fake_stripe):
    payload, headers = _signed(_event(livemode=True))
    client.post("/api/stripe/webhook", content=payload, headers=headers)
    inv = usage_store.get_invoice("cs_test_1")
    assert usage_store.get_credits("compras@empresa.es") == 5  # el cliente recibe su bono
    assert inv["number"] is None and inv["status"] == "pending"


def test_modo_real_con_emisor_usa_serie_real(client, fake_stripe, monkeypatch):
    monkeypatch.setenv("INVOICE_ISSUER_NAME", "Emisor Prueba")
    monkeypatch.setenv("INVOICE_ISSUER_NIF", "00000000T")
    monkeypatch.setenv("INVOICE_ISSUER_ADDRESS", "Calle 1, 08700 Igualada")
    monkeypatch.setenv("INVOICE_SERIES", "2026-")
    payload, headers = _signed(_event(livemode=True))
    client.post("/api/stripe/webhook", content=payload, headers=headers)
    assert usage_store.get_invoice("cs_test_1")["number"] == "2026-001"


def test_envio_por_resend(client, fake_stripe, monkeypatch):
    import email_service
    sent = {}

    def fake_send(**kw):
        sent.update(kw)
        return "email_123"
    monkeypatch.setattr(email_service, "is_configured", lambda: True)
    monkeypatch.setattr(email_service, "send_email", fake_send)
    payload, headers = _signed(_event())
    client.post("/api/stripe/webhook", content=payload, headers=headers)
    inv = usage_store.get_invoice("cs_test_1")
    assert inv["status"] == "sent" and inv["email_id"] == "email_123"
    assert sent["to"] == "compras@empresa.es"
    assert sent["attachment_bytes"].startswith(b"%PDF-")
    assert sent["idempotency_key"] == "invoice-TEST-001"
