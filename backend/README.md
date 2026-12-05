# BWZ Topup — Hexz backend (initial)

This folder contains a separate Flask service. It does not replace the existing Render Static Site.

## Render Web Service

Create a NEW Web Service from repository `abdert751-cmd/-BWZ-Topup`, branch `main`.
- Root Directory: `backend`
- Runtime: Python
- Build Command: `pip install -r requirements.txt`
- Start Command: `gunicorn app:app`

Keep the existing Static Site unchanged.

## Environment variables

Set these only in Render's Environment settings (never in GitHub or the browser):
- `SUPABASE_URL`: the BWZ Supabase project URL
- `SUPABASE_SERVICE_ROLE_KEY`: service-role key from the BWZ Supabase project
- `HEXZ_MODE`: `test`
- `HEXZ_TEST_API_KEY`: the full Hexz Sandbox key (`hxd_test_...`). Do not put it in `HEXZ_API_KEY`, which is read as a Live key.
- `ENABLE_ORDER_SUBMISSION`: `false` until you are ready to test sandbox submission
- `BWZ_ADMIN_TOKEN`: a long random admin token

Do not use a Live Hexz key until Sandbox tests pass.

## Current endpoints

- `GET /health`
- `GET /api/catalog`
- `POST /api/orders`
- `POST /api/admin/orders/<id>/approve` with `Authorization: Bearer <BWZ_ADMIN_TOKEN>`

## Important: not production-ready yet

This is an initial server scaffold, not a finished store integration. Before deployment or real customer orders:
1. Review and harden approval concurrency and ambiguous supplier timeouts. Never submit the same customer order with a new idempotency key.
2. Add a reconciliation job using Hexz `GET /orders/{id}` and webhook verification.
3. Validate all submitted product IDs and prices against the server-side catalog and the BWZ product mapping. Never trust a price sent by the browser.
4. Add proper admin authentication, request rate limits, audit events and customer-facing order status.
5. Wire the existing `index.html` checkout to this API without changing the current design.
6. Test receipt uploads and Sandbox fulfillment end-to-end.

The supplier API key must remain server-side. Hexz uses `Authorization: Bearer` unless the key is configured as signed-requests-only; if so, implement the documented HMAC headers before use.
