import os, uuid, hmac, time
from decimal import Decimal, InvalidOperation
from flask import Flask, request, jsonify
import requests
from supabase import create_client

app = Flask(__name__)

# The storefront is hosted separately from this API on Render.
# Allow only the production storefront origin to read public API responses.
@app.after_request
def add_storefront_cors(response):
    origin = request.headers.get("Origin", "")
    if origin == "https://bwz-topup.onrender.com":
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, Idempotency-Key"
    return response
# A 4 MB receipt grows to about 5.4 MB once base64-encoded.
app.config["MAX_CONTENT_LENGTH"] = 6 * 1024 * 1024

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
# Hexz uses the same API base for test and live; the key selects the environment.
HEXZ_MODE = os.environ.get("HEXZ_MODE", "test").strip().lower()
HEXZ_TEST_API_KEY = os.environ.get("HEXZ_TEST_API_KEY", "")
HEXZ_LIVE_API_KEY = os.environ.get("HEXZ_LIVE_API_KEY", "") or os.environ.get("HEXZ_API_KEY", "")
HEXZ_BASE = "https://distribution.hexzrecargas.com/api/v1"

def active_hexz_api_key():
    if HEXZ_MODE == "test":
        return HEXZ_TEST_API_KEY
    if HEXZ_MODE == "live":
        return HEXZ_LIVE_API_KEY
    return ""
ADMIN_TOKEN = os.environ.get("BWZ_ADMIN_TOKEN", "")
BUCKET = "bwz-receipts"
ENABLE_ORDER_SUBMISSION = os.environ.get("ENABLE_ORDER_SUBMISSION", "false").lower() == "true"

sb = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY) if SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY else None

def require_config():
    if not sb:
        return jsonify(error="Server database is not configured"), 503
    return None

def admin_required():
    sent = request.headers.get("Authorization", "").encode("utf-8")
    return bool(ADMIN_TOKEN) and hmac.compare_digest(sent, f"Bearer {ADMIN_TOKEN}".encode("utf-8"))

class HexzError(RuntimeError):
    """not_created=True only when the supplier definitely did not accept the request."""
    def __init__(self, message, not_created=False):
        super().__init__(message)
        self.not_created = not_created

def hexz_request(method, path, payload=None, idem=None):
    api_key = active_hexz_api_key()
    if not api_key:
        raise HexzError(f"Hexz {HEXZ_MODE.upper()} API key is not configured", True)
    if not api_key.isascii() or any(c.isspace() for c in api_key):
        raise HexzError("Hexz API key is malformed (truncated copy?); paste the full key again", True)
    if HEXZ_MODE == "test" and not api_key.startswith("hxd_test_"):
        raise HexzError("HEXZ_TEST_API_KEY is not a sandbox key (hxd_test_)", True)
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if idem:
        headers["Idempotency-Key"] = idem
    response = requests.request(method, HEXZ_BASE + path, headers=headers, json=payload, timeout=30)
    try:
        data = response.json()
    except ValueError:
        data = {"error": {"code": "invalid_provider_response"}}
    if response.status_code >= 400:
        raise HexzError(f"Hexz HTTP {response.status_code}: {data}",
                        response.status_code in (400, 401, 402, 403, 404, 422))
    return data

@app.get("/health")
def health():
    return jsonify(status="ok", service="bwz-hexz-backend")

@app.get("/api/products")
def store_products():
    """Public store catalog from Supabase; prices are server-owned."""
    missing = require_config()
    if missing:
        return missing
    try:
        result = (sb.table("products")
                  .select("id,name,description,category,price_lyd,variants")
                  .order("category")
                  .order("name")
                  .execute())
        return jsonify(products=result.data or [])
    except Exception:
        app.logger.exception("store products request failed")
        return jsonify(error="Could not load store products"), 502

CATALOG_TTL = 300

def parse_rate(value):
    text = str(value).strip().replace(",", ".").replace("\u066b", ".")
    rate = Decimal(text)
    if not rate.is_finite() or rate < 1 or rate > 100:
        raise InvalidOperation("rate must be between 1 and 100")
    return rate

def parse_rate(value):
    text = str(value).strip().replace(",", ".").replace("\u066b", ".")
    rate = Decimal(text)
    if not rate.is_finite() or rate < 1 or rate > 100:
        raise InvalidOperation("rate must be between 1 and 100")
    return rate

def usd_rate():
    """Dinars per dollar: saved by the admin, else USD_RATE, else 13."""
    if sb:
        try:
            saved = sb.table("store_settings").select("value").eq("key", "usd_rate").execute().data
        except Exception as exc:
            # Table not created yet: use the default. Any other error must not sell at a wrong rate.
            if getattr(exc, "code", None) not in ("PGRST205", "42P01"):
                raise
            saved = None
        if saved:
            return parse_rate(saved[0]["value"])
    return parse_rate(os.environ.get("USD_RATE", "").strip() or "13")

_catalog_cache = {"at": 0.0, "items": None, "rate": None}

def load_catalog():
    """Hexz catalog with LYD prices, cached briefly. Raises if it cannot be loaded."""
    rate = usd_rate()
    if _catalog_cache["items"] is not None and _catalog_cache["rate"] == rate and time.monotonic() - _catalog_cache["at"] < CATALOG_TTL:
        return _catalog_cache["items"]
    from urllib.parse import urlencode
    items = []
    cursor = None
    for _ in range(100):
        params = {"out_of_stock": "show", "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        page = hexz_request("GET", "/catalog?" + urlencode(params))
        page_items = page.get("items", [])
        if not isinstance(page_items, list):
            raise RuntimeError("Invalid Hexz catalog response")
        for item in page_items:
            raw_price = item.get("price")
            try:
                price_lyd = format(Decimal(str(raw_price)) * rate, "f")
            except (InvalidOperation, TypeError):
                price_lyd = None
            # Return only fields used by the storefront; the raw Hexz
            # catalog contains large schemas and metadata not needed here.
            items.append({
                "product_id": item.get("product_id"),
                "sku": item.get("sku"),
                "name": item.get("name"),
                "family_id": item.get("family_id"),
                "family_name": item.get("family_name"),
                "region": item.get("region"),
                "type": item.get("type"),
                "section": item.get("section"),
                "price": raw_price,
                "price_lyd": price_lyd,
                "currency": item.get("currency"),
                "in_stock": item.get("in_stock"),
                "available_stock": item.get("available_stock"),
                "target_fields": item.get("target_fields") or [],
                "target_schema": item.get("target_schema") or [],
                "logo_url": item.get("logo_url"),
            })
        pagination = page.get("pagination") or {}
        cursor = pagination.get("next_cursor")
        if not cursor:
            break
    else:
        raise RuntimeError("Hexz catalog pagination exceeded safety limit")
    _catalog_cache.update(at=time.monotonic(), items=items, rate=rate)
    return items

@app.get("/api/catalog")
def catalog():
    """Full live Hexz catalog with LYD display prices; read-only, no orders."""
    if not active_hexz_api_key():
        return jsonify(error="Supplier API is not configured"), 503
    try:
        items = load_catalog()
        return jsonify(items=items, total=len(items), currency="USD", exchange_rate=float(usd_rate()))
    except Exception:
        app.logger.exception("catalog request failed")
        return jsonify(error="Could not load supplier catalog"), 502

@app.route("/api/admin/rate", methods=["GET", "POST"])
def admin_rate():
    if not admin_required():
        return jsonify(error="رمز الإدارة غير صحيح"), 401
    missing = require_config()
    if missing: return missing
    try:
        if request.method == "POST":
            try:
                rate = parse_rate((request.get_json(silent=True) or {}).get("rate", ""))
            except InvalidOperation:
                return jsonify(error="اكتب رقم بين 1 و100"), 400
            sb.table("store_settings").upsert({"key": "usd_rate", "value": str(rate)}).execute()
        return jsonify(rate=str(usd_rate())), 200
    except Exception:
        app.logger.exception("exchange rate request failed")
        return jsonify(error="تعذر حفظ أو قراءة سعر الدولار"), 500

@app.post("/api/orders")
def create_customer_order():
    """Accept a customer order and receipt for manual review only.
    Supplier submission remains separately disabled until sandbox verification.
    """
    missing = require_config()
    if missing: return missing
    data = request.get_json(silent=True) or {}
    required = ["customer_name", "customer_phone", "product_id", "amount_lyd", "receipt_base64", "receipt_mime_type"]
    if any(data.get(k) in (None, "") for k in required):
        return jsonify(error="Missing required order fields"), 400
    if data["receipt_mime_type"] not in ("image/jpeg", "image/png", "image/webp", "application/pdf"):
        return jsonify(error="Unsupported receipt type"), 415
    try:
        quantity = int(data.get("quantity", 1))
        amount = Decimal(str(data["amount_lyd"]))
        if quantity < 1 or quantity > 100 or amount <= 0: raise ValueError()
    except (ValueError, InvalidOperation):
        return jsonify(error="Invalid quantity or amount"), 400
    target_payload = data.get("player_payload") or {}
    if not isinstance(target_payload, dict):
        return jsonify(error="Invalid product target data"), 400
    # Name and price come from the supplier catalog, never from the browser.
    try:
        product = next((p for p in load_catalog() if str(p["product_id"]) == str(data["product_id"])), None)
    except Exception:
        app.logger.exception("catalog unavailable during order")
        return jsonify(error="الطلب غير متاح حالياً، لا تحوّل أي مبلغ وحاول لاحقاً"), 503
    if not product or product.get("in_stock") is False or product.get("price_lyd") is None:
        return jsonify(error="المنتج غير متاح حالياً"), 409
    expected = Decimal(product["price_lyd"]) * quantity
    if expected <= 0 or abs(amount - expected) > Decimal("0.01"):
        return jsonify(error="سعر المنتج تغيّر، حدّث الصفحة. لو حوّلت المبلغ تواصل مع المتجر"), 409
    amount = expected
    for field in product.get("target_schema") or []:
        if field.get("required") is not False and not str(target_payload.get(field.get("key"), "")).strip():
            return jsonify(error="أكمل بيانات المنتج المطلوبة"), 400
    try:
        import base64
        receipt = base64.b64decode(data["receipt_base64"], validate=True)
        if not receipt or len(receipt) > 4 * 1024 * 1024:
            return jsonify(error="Receipt must be under 4 MB"), 413
        ext = {"image/jpeg":"jpg","image/png":"png","image/webp":"webp","application/pdf":"pdf"}[data["receipt_mime_type"]]
        order_id = str(uuid.uuid4())
        path = f"{order_id}/{uuid.uuid4().hex}.{ext}"
        sb.storage.from_(BUCKET).upload(path, receipt, {"content-type": data["receipt_mime_type"], "upsert": "false"})
        player_id = next((str(v)[:100] for k, v in target_payload.items() if k.lower() in ("player_id", "game_id", "uid")), None)
        row = {
            "id": order_id, "customer_name": str(data["customer_name"])[:120],
            "customer_phone": str(data["customer_phone"])[:40], "product_name": str(product.get("name") or product.get("sku"))[:180],
            "variant_name": str(data.get("variant_name") or "")[:120], "quantity": quantity,
            "player_id": player_id, "player_payload": target_payload,
            "amount_lyd": str(amount), "payment_method": "bank_deposit", "receipt_path": path,
            "receipt_mime_type": data["receipt_mime_type"], "status": "pending_review",
            "supplier_name": "hexz", "supplier_catalog_item_id": str(data["product_id"]),
            "idempotency_key": uuid.uuid4().hex
        }
        inserted = sb.table("orders").insert(row).execute()
        return jsonify(order=inserted.data[0], supplier_submission="disabled_pending_sandbox"), 201
    except Exception:
        app.logger.exception("customer order creation failed")
        return jsonify(error="Could not create order; contact store support"), 500

@app.get("/api/orders/lookup")
def lookup_customer_order():
    missing = require_config()
    if missing: return missing
    order_number = (request.args.get("order_number") or "").strip()[:40]
    phone = (request.args.get("phone") or "").strip()[:40]
    if not order_number or not phone:
        return jsonify(error="اكتب رقم الطلب ورقم الهاتف"), 400
    try:
        result = (sb.table("orders")
                  .select("order_number,customer_name,customer_phone,product_name,variant_name,quantity,amount_lyd,status,admin_note,created_at,supplier_status")
                  .eq("order_number", order_number).eq("customer_phone", phone).limit(1).execute())
        if not result.data:
            return jsonify(error="لم نجد طلباً مطابقاً لرقم الطلب والهاتف"), 404
        return jsonify(order=result.data[0]), 200
    except Exception:
        app.logger.exception("customer order lookup failed")
        return jsonify(error="تعذر جلب حالة الطلب"), 500

@app.get("/api/admin/orders")
def admin_list_orders():
    if not admin_required():
        return jsonify(error="رمز الإدارة غير صحيح أو غير مضبوط على الخادم"), 401
    missing = require_config()
    if missing: return missing
    try:
        result = (sb.table("orders").select("*")
                  .order("created_at", desc=True).limit(100).execute())
        orders = []
        for row in (result.data or []):
            item = dict(row)
            path = item.get("receipt_path")
            if path:
                try:
                    signed = sb.storage.from_(BUCKET).create_signed_url(path, 3600)
                    item["receipt_url"] = signed.get("signedURL") or signed.get("signedUrl")
                except Exception:
                    app.logger.exception("receipt signed URL creation failed")
                    item["receipt_url"] = None
            orders.append(item)
        return jsonify(orders=orders), 200
    except Exception:
        app.logger.exception("admin order list failed")
        return jsonify(error="تعذر تحميل الطلبات"), 500

@app.post("/api/admin/orders/<order_id>/verify-payment")
def verify_payment(order_id):
    """Mark a customer payment as manually verified; never submits to Hexz."""
    if not admin_required():
        return jsonify(error="Unauthorized"), 401
    missing = require_config()
    if missing: return missing
    try:
        result = sb.table("orders").select("id,status").eq("id", order_id).single().execute()
        order = result.data
        if order["status"] == "payment_verified":
            return jsonify(order_id=order_id, status="payment_verified", message="Payment already verified"), 200
        if order["status"] != "pending_review":
            return jsonify(error="Order is not awaiting payment review"), 409
        updated = (sb.table("orders")
                   .update({"status": "payment_verified"})
                   .eq("id", order_id)
                   .eq("status", "pending_review")
                   .execute())
        if not updated.data:
            return jsonify(error="Order status changed; refresh and review again"), 409
        return jsonify(order_id=order_id, status="payment_verified"), 200
    except Exception:
        app.logger.exception("payment verification failed")
        return jsonify(error="Could not verify payment"), 500

@app.post("/api/admin/orders/<order_id>/approve")
def approve_order(order_id):
    # Allow supplier submission only in explicit TEST mode during sandbox verification.
    if not admin_required():
        return jsonify(error="Unauthorized"), 401
    if not ENABLE_ORDER_SUBMISSION or HEXZ_MODE != "test" or not HEXZ_TEST_API_KEY:
        return jsonify(error="Hexz Sandbox submission is not enabled or test key is missing"), 503
    missing = require_config()
    if missing: return missing
    try:
        order = sb.table("orders").select("*").eq("id", order_id).single().execute().data
        if order["status"] != "payment_verified":
            return jsonify(error="Order is not ready for submission (already sent, closed, or unverified)"), 409
        if not order.get("supplier_catalog_item_id"):
            return jsonify(error="Missing supplier product mapping"), 409
        target = dict(order.get("player_payload") or {})
        if not target and order.get("player_id"):
            target = {"player_id": str(order["player_id"])}
        payload = {"items":[{"product_id":order["supplier_catalog_item_id"],"quantity":int(order["quantity"]),"target":target}]}
        idem = order.get("idempotency_key") or str(uuid.uuid4())
        # Atomic claim: only the request that changes the status may call the supplier.
        claimed = (sb.table("orders").update({"status":"submitting", "idempotency_key":idem})
                   .eq("id", order_id).eq("status", "payment_verified").execute())
        if not claimed.data:
            return jsonify(error="Order status changed; refresh and review again"), 409
        try:
            provider = hexz_request("POST", "/orders", payload, idem)
        except HexzError as exc:
            app.logger.exception("supplier submission failed")
            if exc.not_created:
                sb.table("orders").update({"status":"payment_verified"}).eq("id", order_id).eq("status", "submitting").execute()
                return jsonify(error=f"لم يُنشأ الطلب عند المورد: {exc}"), 502
            return jsonify(error="نتيجة الإرسال غير مؤكدة. لا تعد الإرسال، راجع بوابة Hexz"), 502
        except Exception:
            # The request may have reached Hexz: keep it in submitting.
            app.logger.exception("supplier submission uncertain; keep order in submitting")
            return jsonify(error="نتيجة الإرسال غير مؤكدة. لا تعد الإرسال، راجع بوابة Hexz"), 502
        supplier_order = provider.get("order", provider)
        supplier_id = supplier_order.get("id") or supplier_order.get("order_id")
        if not supplier_id:
            app.logger.error("supplier response without order id; keep order in submitting")
            return jsonify(error="المورد لم يرجع رقم طلب. لا تعد الإرسال، راجع بوابة Hexz"), 502
        sb.table("orders").update({
            "status":"processing", "supplier_order_id":supplier_id,
            "supplier_reference":supplier_order.get("reference_code"),
            "supplier_status":supplier_order.get("status","confirmed"),
            "submitted_to_supplier_at":"now()"
        }).eq("id", order_id).execute()
        return jsonify(order_id=order_id, supplier=supplier_order), 200
    except Exception:
        app.logger.exception("approval failed")
        return jsonify(error="Could not approve order"), 500

# Only clearly final supplier states change the order; anything else is just recorded.
FINAL_SUPPLIER_STATES = {"completed": "completed", "delivered": "completed",
                         "partially_completed": "partially_completed",
                         "partially_delivered": "partially_completed",
                         "failed": "failed", "not_delivered": "failed"}

@app.post("/api/admin/orders/<order_id>/refresh")
def refresh_supplier_status(order_id):
    """Read the supplier's status for a submitted order. Never creates or resends."""
    if not admin_required():
        return jsonify(error="Unauthorized"), 401
    missing = require_config()
    if missing: return missing
    try:
        from urllib.parse import quote
        order = sb.table("orders").select("*").eq("id", order_id).single().execute().data
        if order["status"] != "processing" or not order.get("supplier_order_id"):
            return jsonify(error="No supplier order to check"), 409
        provider = hexz_request("GET", "/orders/" + quote(str(order["supplier_order_id"]), safe=""))
        state = str(provider.get("order", provider).get("status") or "")
        if not state:
            return jsonify(error="Supplier returned no status"), 502
        status = FINAL_SUPPLIER_STATES.get(state.lower(), "processing")
        sb.table("orders").update({"supplier_status": state, "status": status}).eq("id", order_id).eq("status", "processing").execute()
        return jsonify(order_id=order_id, status=status, supplier_status=state), 200
    except Exception:
        app.logger.exception("supplier status check failed")
        return jsonify(error="تعذر جلب حالة المورد"), 502

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
