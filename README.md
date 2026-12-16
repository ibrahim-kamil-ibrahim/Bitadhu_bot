# Telegram Shop (Mini App)

A simple Telegram shop for a small business in Ethiopia.

- **Customers** open the shop inside Telegram, browse products, add to cart, and place an order.
- **You (the shop owner)** get the order in Telegram, confirm/payment-check it, and update the status.
- **Products** live in a Google Sheet (easy to edit from your phone).

This project is two files you host for free:
- `index.html` = the shop app (frontend) on **Vercel**
- `main.py` = the bot + API (backend) on **Render**
- Google Sheet = your product/order database

---

## What you need before starting

- A Telegram account
- A Google account (for Google Sheets)
- A GitHub account (free)
- A Vercel account (free) and a Render account (free)

Estimated setup time: **30–60 minutes**.

---

## Step 1 — Create your Telegram bot

1. In Telegram, open **@BotFather**.
2. Send `/newbot` and follow the prompts (name + username).
3. BotFather will give you a **BOT TOKEN** like `123456:ABC...`. Copy it and keep it private.
4. Get your own Telegram ID (you will be the admin):
   - Open **@userinfobot** in Telegram and press Start.
   - It will reply with your numeric ID (example: `123456789`). Copy it.

## Step 2 — Create the Google Sheet

1. Go to [Google Sheets](https://sheets.google.com) and create a new blank sheet.
2. Rename the first tab to **`Products`** (exact name).
3. In row 1, add these headers (exact names):

   `id | name | category | price | image | description | stock | active`

4. Add your products (one per row). Example:

   | id | name | category | price | image | description | stock | active |
   |---|---|---:|---:|---|---|---:|---|
   | 1 | Buna Harar (1kg) | Nyaata | 850 | https://... | Buna qulqulluu | 20 | TRUE |
   | 2 | Damma (500g) | Nyaata | 600 |  | Damma uumamaa | 8 | TRUE |

   Notes:
   - `id` must be unique (1,2,3...).
   - `price` is a number (no currency symbol).
   - `image` can be empty, or a public image URL. You can put multiple URLs separated by commas.
   - `stock` is a number. Leave it empty for "unlimited". Use `0` for sold out.
   - `active` = `TRUE` to show, `FALSE` to hide.
   - `Orders` and `Users` tabs are created automatically by the bot.

5. Copy the **Sheet ID** from the URL. The URL looks like:
   `https://docs.google.com/spreadsheets/d/THIS_IS_THE_SHEET_ID/edit` 

## Step 3 — Create a Google service account (so the bot can read the sheet)

1. Go to [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new project (any name).
3. Enable the **Google Sheets API** for the project (APIs & Services → Enable APIs → search "Google Sheets API" → Enable).
4. Create a Service Account (APIs & Services → Credentials → Create Credentials → Service Account).
5. Open the service account → Keys → Add Key → Create new key → **JSON**. A JSON file will download.
6. Open the JSON file and copy its **entire contents** (you will paste it as one line into Render).
7. **Share your Google Sheet** with the service account email (it looks like `name@project.iam.gserviceaccount.com`) as **Editor**.
   - In Google Sheets: Share → paste the service account email → Editor → Send.

## Step 4 — Put the code on GitHub

1. Create a new GitHub repository (can be private).
2. Upload all project files to it (`index.html`, `main.py`, `requirements.txt`, `render.yaml`, `vercel.json`, etc.).
   - Do **NOT** upload your `.env` or your Google JSON key file.

## Step 5 — Deploy the backend on Render

1. Go to [Render](https://render.com) and sign in.
2. New → **Web Service** → connect your GitHub repo.
3. Render will detect `render.yaml`. Confirm the settings:
   - Build command: `pip install -r requirements.txt`
   - Start command: `uvicorn main:app --host 0.0.0.0 --port $PORT`
4. Add the environment variables (Environment tab). Use `.env.example` as the reference:

   | Variable | Value |
   |---|---|
   | `BOT_TOKEN` | your BotFather token |
   | `ADMIN_IDS` | your Telegram numeric ID (comma-separated if multiple) |
   | `WEBAPP_URL` | your Vercel URL (add after Step 6) |
   | `ALLOWED_ORIGINS` | your Vercel URL (add after Step 6) |
   | `SHEET_ID` | the Google Sheet ID |
   | `GOOGLE_CREDS_JSON` | the whole service-account JSON pasted as **one line** |
   | `SHOP_NAME` | your shop name (default: Dukaana Koo) |
   | `CURRENCY` | `ETB` |
   | `TELEBIRR_ACCOUNT` | your Telebirr number/name (optional) |
   | `CBE_BIRR_ACCOUNT` | your CBE Birr number/name (optional) |
   | `WEBHOOK_SECRET` | optional random secret (leave empty to auto-generate) |

5. Deploy. When it’s live, copy your Render URL, e.g. `https://your-api.onrender.com`.
6. Check it works: open `https://your-api.onrender.com/health` in a browser. You should see `{"ok":true}`.

## Step 6 — Deploy the frontend on Vercel

1. Open `index.html` and edit the CONFIG section near the top:
   ```js
   const CONFIG = {
     API_URL: "https://your-api.onrender.com", // your Render URL (no trailing slash)
     SHOP_NAME: "Dukaana Koo",
     CURRENCY: "ETB",
   };
   ```
2. Go to [Vercel](https://vercel.com) → Add New → Project → import the same GitHub repo.
3. Framework preset: **Other** (static). No build command needed. Deploy.
4. Copy your Vercel URL, e.g. `https://your-shop.vercel.app`.
5. Go back to Render and set `WEBAPP_URL` and `ALLOWED_ORIGINS` to your Vercel URL. Redeploy/restart the Render service.

## Step 7 — Connect the bot to the shop

1. In Telegram, open **@BotFather**.
2. Send `/setmenubutton` → choose your bot → paste your Vercel URL → set a title like `Open Shop`.
3. (Optional) Send `/setdomain` in BotFather is not required for menu buttons, but make sure the URL is HTTPS.
4. Open your bot in Telegram and send `/start`. Tap the menu button to open the shop.

## Step 8 — Keep the free backend awake (important)

Render's free tier sleeps after inactivity. The first request can take 30–60 seconds.

- The shop frontend shows a “Server is waking up...” message and retries automatically.
- For a smoother experience, set up a free monitor to ping the health URL every 5 minutes:
  1. Create a free account at [UptimeRobot](https://uptimerobot.com).
  2. Add a new monitor: Type **HTTP(s)**, URL `https://your-api.onrender.com/health`, interval **5 minutes**.
  3. Save. This keeps the backend warm.

## How to use (daily)

### As a customer
- Open the bot → tap **Open Shop** → browse → add to cart → place order.
- After ordering, the bot will show payment instructions (Telebirr/CBE Birr). Send a screenshot of your payment in the bot chat.
- You will receive status updates when the shop confirms/ships/cancels.

### As the admin (in Telegram)
- `/start` — open the shop
- `/orders` — show the last 5 orders
- `/addproduct` — add a product step by step (name, category, price, photo, description, stock)
- `/products` — list products with buttons to hide/show, set stock, or delete
- `/delproduct <id>` — delete a product by id
- `/setstock <id> <number>` — set stock for a product
- `/stats` — today and last-7-days orders and revenue, top products
- `/broadcast <message>` — send a message to all users
- `/refresh` — reload products from the sheet
- `/myorders` — (customer) show their last 5 orders

When a new order arrives, you get a message with buttons: **Confirm / Shipped / Cancel**.
When a customer sends a payment screenshot, you get it with **Confirm / Reject** buttons.

## How to add/edit products in Google Sheets

1. Open your Google Sheet.
2. Go to the `Products` tab.
3. To add a product: add a new row with a unique `id`.
4. To change price/stock: edit the cell.
5. To hide a product: set `active` to `FALSE`.
6. To mark sold out: set `stock` to `0`.
7. The bot caches products for ~60 seconds. Use `/refresh` in Telegram to see changes immediately.

## Local testing (optional, for developers)

```bash
pip install -r requirements.txt
# set env vars (see .env.example). For local polling:
# USE_POLLING=1
uvicorn main:app --reload
```

Open `index.html` in a browser. When `CONFIG.API_URL` still contains `YOUR-SERVICE`, the frontend runs in demo mode (no backend needed).

Run tests:
```bash
python -m py_compile main.py
ruff check main.py
node --check app.js   # or extract from index.html
pytest -q
```

## Troubleshooting

- **Bot doesn't reply**: check `BOT_TOKEN` and that the Render service is running. Check Render logs.
- **Shop shows "couldn't load products"**: check `API_URL` in `index.html`, check CORS (`ALLOWED_ORIGINS`), and open `/health`.
- **Orders not saving**: check the Sheet is shared with the service account email as Editor, and `SHEET_ID`/`GOOGLE_CREDS_JSON` are correct.
- **"Invalid Telegram session"**: open the shop from inside Telegram (not a normal browser) so `initData` is present.
- **Render is slow on first load**: normal for free tier; set up UptimeRobot (Step 8).
