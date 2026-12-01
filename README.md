# 🎮 JS. STORE BOT

Premium Telegram digital-gaming marketplace for PUBG UC, Call of Duty Mobile
CP and CODM account packages. The bot uses Python, `python-telegram-bot`,
SQLite and an encrypted field for sensitive checkout data.

## Included

- Premium reply-keyboard user experience with HTML formatting.
- Dynamic categories, products, prices, delivery times, stock and required fields.
- Separate PUBG UC, PUBG CARD PURCHASE, PUBG CN WEB and Voucher & Gift Card
  categories, each with a unique admin stock token.
- PUBG UID, PUBG card, PUBG CN web, CODM CP and CODM account purchase flows.
- Atomic balance debits, credits and refunds with a transaction ledger.
- Duplicate-safe deposits using unique deposit IDs and transaction hashes.
- BEP20, TRC20, ERC20 and TON payment methods, including TON memo support.
- Admin approval/rejection of deposits and processing/completion/refund of orders.
- Admin user management, ban/unban, balance adjustments and statistics.
- Broadcast text and image support with rate-limit handling.
- Maintenance mode, editable store copy and support username.
- 22 language choices stored per user, with English fallback for untranslated copy.
- No secret is included in the archive. Credentials are encrypted with `FERNET_KEY`
  and are never written to ordinary application logs.

## 1. Create the Telegram bot

1. Open Telegram and message [@BotFather](https://t.me/BotFather).
2. Run `/newbot`, choose a display name and a username ending in `bot`.
3. Copy the token returned by BotFather. Never publish it or commit it to Git.

## 2. Configure

```bash
python -m venv .venv
source .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env`:

- `BOT_TOKEN`: your BotFather token.
- `ADMIN_IDS`: one or more Telegram numeric IDs separated by commas. The default
  is the administrator ID supplied in the requirement.
- `SUPPORT_USERNAME`: username or support link.
- `DATABASE_PATH`: SQLite file path.
- `FERNET_KEY`: generate it once:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Keep the same `FERNET_KEY` forever for an existing database. Without it, normal
products work, but products with an account password field intentionally refuse
checkout instead of storing a password insecurely.

## 3. Run

```bash
python jstorezone.py
```

For hosts that use a worker/start script:

```bash
sh start.sh
```

The entry point includes a small dependency self-check because some Telegram
hosts detect `python-dotenv` but miss the distribution name
`python-telegram-bot`. If `telegram` is missing, it installs the pinned
requirements before importing the bot. You should still install dependencies
normally when the host supports `requirements.txt`.

The database and seed catalog are created automatically on first run. The bot
uses long polling, so it does not need a public server URL.

## User flows

- `/start` registers the user and shows the main keyboard.
- **Open Shop** lists active categories and products.
- Product balance is checked *before* asking for customer fields.
- A confirmed order deducts balance once and becomes `PENDING`.
- **Add Balance** shows the current admin-configured wallet details, collects
  amount, transaction hash and screenshot, then sends it to admins.
- **My Orders**, **My Profile**, **Language** and **Support** are available from
  the persistent keyboard.

## Admin panel

Run `/admin` with an ID in `ADMIN_IDS`.

The inline dashboard includes:

- Users: inspect users, ban/unban and see balances.
- Deposits: review screenshots and approve/reject once.
- Orders: move to processing, complete, or cancel and refund once.
- Products: add products, edit prices, toggle availability and define fields.
- Edit Stock / Stock Out: choose a category token, open its product list, then
  set any individual product to `STOCK` or `STOCK OUT`. Stock-out products are
  visibly marked and cannot be purchased by customers.
- Categories: add, enable/disable and delete empty categories.
- Payments: add/edit wallet address, network, memo and instructions.
- Settings: edit store name, description, support username, welcome copy,
  footer, currency and maintenance text.
- Languages: enable/disable the 22 seeded languages.
- Statistics: database-backed users, deposits, orders, sales and liability.
- Broadcast: send HTML text or a photo with caption to non-banned users.
- Maintenance: disable the customer shop while keeping admin access.

Command shortcuts:

```text
/admin
/users
/orders
/deposits
/products
/categories
/broadcast
/stats
/ban TELEGRAM_USER_ID
/unban TELEGRAM_USER_ID
/addbalance USER_ID AMOUNT optional_reason
/removebalance USER_ID AMOUNT optional_reason
/help
```

## Adding products

From `/admin` → **Products** → **Add Product**, the wizard asks for:

1. Category ID
2. Product name
3. Price
4. Delivery time
5. Required fields, comma separated (for example `Player ID, Region`)
6. Description

Fields containing `email` are validated as email addresses. Fields containing
`password` are encrypted with Fernet before they are placed in the database.

## Financial safety

All balance-changing operations use `BEGIN IMMEDIATE` transactions and check
the current balance while the transaction is locked. Deposits have unique
transaction hashes; order debit, deposit approval, admin adjustments and
refunds each create a ledger record. Closed orders and reviewed deposits cannot
be processed again.

## Production checklist

- Use a private server or managed worker with persistent storage.
- Back up `jstorezone.db` securely and keep `.env` outside public directories.
- Use a strong, private `FERNET_KEY`; losing it means encrypted password fields
  cannot be decrypted.
- Verify wallet addresses and networks before accepting real deposits.
- Start with a small test deposit and a test order before public launch.
