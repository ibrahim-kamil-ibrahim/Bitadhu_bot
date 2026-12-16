# Security checklist

This project handles real orders and Telegram identities. Follow these basics.

## Secrets
- **Never** commit secrets. Do not put `BOT_TOKEN`, `GOOGLE_CREDS_JSON`, or `WEBHOOK_SECRET` in code or GitHub.
- Keep secrets only in Render environment variables (or your local shell for dev).
- Rotate the bot token immediately if it leaks (BotFather → `/revoke`).
- The Google service account JSON is sensitive. Treat it like a password.

## Telegram & API
- The backend validates Telegram `initData` (HMAC) for every state-changing endpoint. Do not remove this.
- The webhook endpoint checks `X-Telegram-Bot-Api-Secret-Token`. Keep `WEBHOOK_SECRET` set.
- Product prices and totals are **recomputed server-side** from the sheet. The client cannot set prices.
- Admin-only bot commands/callbacks are restricted to `ADMIN_IDS`.
- Rate limiting is applied per Telegram user on `/api/orders` (default 5/min). Tune via env vars.
- Request body size is limited.

## CORS & hosting
- Set `ALLOWED_ORIGINS` to your exact Vercel URL (not `*`) in production.
- Serve the frontend over HTTPS only (Vercel does this by default).
- Do not expose the Render URL as an open admin surface; admin actions happen via Telegram.

## Data & privacy
- The sheet stores customer name/phone/address and order details. Restrict sheet sharing to the service account and the owner.
- Logs must not contain secrets or full phone numbers. Keep logging minimal.
- Back up the Google Sheet periodically.

## Dependencies
- Pin dependency ranges in `requirements.txt` and update periodically.
- Review changes before deploying.

## If something goes wrong
- Revoke/regenerate the bot token in BotFather.
- Rotate the webhook secret and redeploy.
- Remove the service account key in Google Cloud and create a new one.
- Check Render logs for errors (no secrets are logged by the app).
