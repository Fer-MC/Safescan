"""
Configuración común de las pruebas: entorno de prueba aislado (almacén en una
carpeta temporal, claves falsas) y un cliente HTTP falso para Stripe, de modo
que ninguna prueba llama a Stripe ni a Resend de verdad.

Ejecutar desde la raíz del repositorio:
    pip install -r requirements.txt -r requirements-dev.txt
    pytest -q
"""
import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs

_TMP = Path(tempfile.mkdtemp(prefix="vetlla-tests-"))
os.environ.update({
    "USAGE_STORE_PATH": str(_TMP / "usage_store.json"),
    "STRIPE_SECRET_KEY": "sk_test_fake",
    "STRIPE_WEBHOOK_SECRET": "whsec_test_fake",
    "STRIPE_PRICE_ID_EASY": "price_test_easy",
    "STRIPE_TAX_RATE_ID": "txr_test_iva21",
    "ANTHROPIC_API_KEY": "sk-ant-test",
    "PUBLIC_BASE_URL": "https://vetlla.es",
})
for var in ("RESEND_API_KEY", "EMAIL_FROM", "INVOICE_ISSUER_NAME", "INVOICE_ISSUER_NIF", "INVOICE_ISSUER_ADDRESS"):
    os.environ.pop(var, None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import pytest  # noqa: E402
import stripe  # noqa: E402


class FakeStripe(stripe.HTTPClient):
    """Responde como Stripe y guarda cada petición para comprobarla."""
    name = "fake"

    def __init__(self):
        super().__init__()
        self.calls = []
        self.fail_refund = False

    def request(self, method, url, headers, post_data=None):
        params = parse_qs(post_data or "") if isinstance(post_data, str) else {}
        self.calls.append({"method": method, "url": url, "params": params, "headers": headers})
        if url.endswith("/v1/checkout/sessions") and method == "post":
            body = {"id": "cs_test_1", "object": "checkout.session",
                    "url": "https://checkout.stripe.com/c/pay/cs_test_1"}
        elif "/v1/refunds" in url:
            if self.fail_refund:
                return json.dumps({"error": {"message": "boom", "type": "api_error"}}), 500, {}
            body = {"id": "re_test_1", "object": "refund"}
        elif "/line_items" in url:
            body = {"object": "list", "url": url, "has_more": False, "data": [{
                "id": "li_1", "object": "item",
                "taxes": [{"amount": 315, "rate": {"id": "txr_test_iva21", "object": "tax_rate", "percentage": 21.0}}],
            }]}
        else:
            body = {"error": {"message": f"ruta no simulada: {method} {url}", "type": "invalid_request_error"}}
            return json.dumps(body), 404, {}
        return json.dumps(body), 200, {}

    def close(self):
        pass


@pytest.fixture
def fake_stripe():
    fake = FakeStripe()
    old = stripe.default_http_client
    stripe.default_http_client = fake
    yield fake
    stripe.default_http_client = old


@pytest.fixture(autouse=True)
def clean_store():
    store = Path(os.environ["USAGE_STORE_PATH"])
    if store.exists():
        store.unlink()
    inv = store.parent / "invoices"
    if inv.exists():
        for f in inv.iterdir():
            f.unlink()
    yield
