# Project Context — Hearth Restaurant App

A living summary of the full application structure, data model, API surface, security, and completed features.

## Stack & Design Goals

- **Zero dependencies:** Python 3 standard library only (`http.server.ThreadingHTTPServer`, `sqlite3`, `json`, `base64`, `hashlib`, `hmac`, `secrets`, `tarfile`). No `pip install`, no Node build step.
- **Minimal frontend:** Vanilla HTML, CSS, and JavaScript shared across four static pages.
- **Easy deployment:** Single command (`python server.py`) or single container (`Dockerfile`) with all mutable state inside `DATA_DIR` (defaults to `./data/`).

## Directory & File Map

```text
.
├── server.py               # HTTP server, REST API, auth/RBAC, rate limiter, SQLite WAL init & migrations, uploads, backups, static serving
├── Dockerfile              # python:3.12-slim container with persistent volume /app/data
├── README.md               # Quickstart, env vars, and deployment instructions
├── context.md              # This living architecture & status document
├── p1_p2_roadmap.txt       # Plain-text P1 & P2 future feature roadmap
├── static/
│   ├── index.html          # Client delivery menu (/)
│   ├── owner.html          # Owner menu & store studio (/owner, owner-only)
│   ├── orders.html         # Kitchen orders & messages board (/orders, staff or owner)
│   ├── login.html          # Staff & owner sign-in page (/login)
│   ├── app.js              # Shared helpers (esc, money, formatTime, fallbackImage, api, setCookie, getCookie, renderChatTimeline, toast)
│   ├── styles.css          # Shared responsive design system (desktop + mobile bottom sheets, galleries, tabs, pills, alerts, banners)
│   └── placeholders/       # Offline starter dish SVGs (pizza.svg, burger.svg, bowl.svg, drink.svg)
└── data/                   # Mutable runtime state (controlled by DATA_DIR)
    ├── restaurant.db       # SQLite database (WAL mode)
    ├── uploads/            # Base64-uploaded dish images (JPG/PNG/WebP/GIF/SVG, max 5 MB each)
    └── backups/            # WAL-safe DB snapshots + uploads tar.gz archives
```

### Page Summaries

| Route | File | Access | Purpose |
| --- | --- | --- | --- |
| `/`, `/menu` | `static/index.html` | Public | Client-only header (no Owner/Orders links), store open/paused/closed banner, `Prev`/`Next` stacked above browser-style menu tabs, horizontal snap slides with responsive grid, sold-out badges, radio-button item customization pills below description, clickable item detail modal/bottom-sheet (swipable gallery of up to 4 images, title, description, options in rows, long description, add-to-order footer), **delivery-only** bag (mandatory validated phone, multiple saved addresses dropdown with add/remove), server-hydrated profile (`hearth_user_token` + cookies/`localStorage`), and single **Chat** drawer (pre-chat name/phone gate for unregistered users, inline order cards, 30-minute **Edit**/**Cancel** controls including adding new menu items while editing). |
| `/login` | `static/login.html` | Public | Sign-in form for `owner` and `staff` accounts; sets `hearth_session` cookie (`HttpOnly`, `SameSite=Lax`, auto `Secure` behind HTTPS). |
| `/owner` | `static/owner.html` | `owner` | **Accepting Orders** card (`Open` / `Paused` / `Closed` + scheduled daily hours + custom notice), menu page manager (create/delete), dish CRUD (up to 4 images via multi-file upload or URL, title, description, long description, up to 12 radio **Options / Sizes** with per-option prices, **In Stock / Sold Out** toggle), **Backups & Data Safety** (`Back Up Now`), **Change Account Password**, default-password warning banner, and **Log Out**. |
| `/orders` | `static/orders.html` | `staff` or `owner` | Top-level **Orders** and **Messages** tabs (unread direct-message count badge on **Messages** for users with no orders), 5s auto-refresh, **Alerts On/Off** (Web Audio chimes + Browser Notification API + pulsing highlight on new pending orders) with **Test Sound**, status-ranked orders (`pending` → `preparing` → `ready` → `completed` → `cancelled`), delivery address block, unread-only message previews, clickable cards/threads opening the customer's single **User Chat** drawer (marks messages read), hidden Owner link for `staff`, and **Log Out**. |

## Database Schema (`DATA_DIR/restaurant.db`, WAL mode)

- `staff_accounts (username, role, password_hash, is_default_password, created_at)` — salted PBKDF2-SHA256 hashes (120k iterations) for `owner` and `staff`.
- `auth_sessions (token, username, role, created_at, expires_at)` — server-side sessions (`hearth_session`, 7-day expiry).
- `store_settings (key, value)` — JSON settings (key `'hours'`: `mode`, `schedule_enabled`, `open_time`, `close_time`, `message`).
- `menu_pages (id, title, sort_order, created_at)` — owner-defined menu tabs/pages.
- `menu_items (id, page_id, title, description, long_description, price, image_url, images, options, available, created_at)` — up to 4 images (`images` JSON array, `image_url` synced to first image), up to 12 radio options (`options` JSON array of `{label, price}`), and `available` stock flag (`1`/`0`).
- `users (token, name, contact, addresses, created_at, last_seen_at)` — server-side account of issued `hearth_user_token` cookies (`HttpOnly`, `SameSite=Lax`, 1-year `Max-Age`) plus saved delivery addresses JSON array (max 20 unique).
- `orders (id, user_token, customer_name, customer_contact, delivery_address, notes, status, total, created_at)` — delivery-only orders linked to `users.token` with mandatory phone and snapshotted `delivery_address`.
- `order_items (id, order_id, menu_item_id, title, unit_price, quantity)` — snapshots `title` (including selected option as `"Title (Option)"`) and `unit_price` at order time.
- `chat_messages (id, user_token, sender, message, read_by_staff, created_at)` — single chat thread per user (`sender`: `client` or `staff`), with `read_by_staff` tracking unread client messages.

Legacy migrations run automatically in `init_storage()`: drops old `order_messages`, groups pre-token orders into `legacy-<hash>` user records, and adds any newer columns (`page_id`, `long_description`, `images`, `options`, `available`, `addresses`, `user_token`, `delivery_address`, `read_by_staff`).

## REST API Surface

### Public & Client Endpoints
- `GET /api/health` — health check (`{"status": "ok"}`).
- `GET /api/store-status` — store `mode`, `schedule_enabled`, `open_time`, `close_time`, `message`, `effective_status`, `accepting_orders`, `reason`.
- `GET /api/pages` — menu pages (ordered by `sort_order`, `id`) with nested `items`.
- `GET /api/menu?q=...` — list or search menu items + `pages`.
- `POST /api/orders` — rate-limited (`15/min`); checks store is accepting orders, validates phone (`7–15` digits), `delivery_address`, stock availability, and selected radio `option`; saves address to user, computes total server-side, creates order + items.
- `PUT /api/orders/:id` — customer-owned (`hearth_user_token`), rate-limited (`15/min`); edits items (add/remove/qty/option), `delivery_address`, and `notes` within **30 minutes** while status is `pending` or `preparing`; notifies staff with an unread chat message.
- `POST /api/orders/:id/cancel` — customer-owned (`hearth_user_token`), rate-limited (`15/min`); cancels order with optional `reason` within **30 minutes** while status is `pending` or `preparing`; notifies staff with an unread chat message.
- `POST /api/addresses` — rate-limited (`20/min`); adds a unique saved delivery address to the user.
- `DELETE /api/addresses/:index` — removes a saved delivery address from the user.
- `GET /api/chat` — returns the current cookied user's profile (including `addresses`), orders (with `editable` and `seconds_left`), and single `chat_messages` thread.
- `POST /api/chat/profile` — rate-limited (`15/min`); saves validated `customer_name` and `customer_contact` before chatting without an order.
- `POST /api/chat` — rate-limited (`30/min`); posts a client message to the user's chat thread.

### Auth Endpoints
- `GET /api/auth/me` — current session info (`authenticated`, `username`, `role`, `is_default_password`).
- `POST /api/auth/login` — rate-limited (`10/min`); verifies credentials and sets `hearth_session`.
- `POST /api/auth/logout` — deletes session and clears `hearth_session`.
- `POST /api/auth/change-password` — **owner-only**; updates password for `owner` or `staff` and revokes other sessions for that account.

### Staff & Owner Endpoints
- `GET /api/orders?status=...` — **staff/owner**; lists orders ranked `pending` → `preparing` → `ready` → `completed` → `cancelled` (newest first within each status), with `items`, `delivery_address`, `user_order_count`, `unread_count`, `last_unread_message`.
- `PATCH /api/orders/:id` — **staff/owner**; updates order status (`pending`, `preparing`, `ready`, `completed`, `cancelled`).
- `GET /api/chats` — **staff/owner**; lists all user conversations (including users without orders), sorted by latest message, with `unread_count`.
- `GET /api/users/:token/chat` — **staff/owner**; returns a user's profile, orders, and chat thread, and marks client messages read.
- `POST /api/users/:token/chat` — **staff/owner**; posts a staff reply and marks prior client messages read.
- `PUT /api/store-status` — **owner-only**; updates store `mode`, daily hours schedule, and notice message.
- `POST /api/pages`, `PUT /api/pages/:id`, `DELETE /api/pages/:id` — **owner-only**; manage menu pages (cannot delete last remaining page).
- `POST /api/menu`, `PUT /api/menu/:id`, `PATCH /api/menu/:id`, `DELETE /api/menu/:id` — **owner-only**; manage menu items, up to 4 images, long descriptions, radio options, and `available` stock toggle; cleans up orphaned uploads.
- `GET /api/backups`, `POST /api/backup` — **owner-only**; list or trigger WAL-safe SQLite + `uploads/` backups.

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | Bind address |
| `PORT` | `8000` | Listen port |
| `DATA_DIR` | `./data` | Storage directory for `restaurant.db`, `uploads/`, and `backups/` |
| `OWNER_USER` / `OWNER_PASSWORD` | `owner` / `owner123` | Initial owner account |
| `STAFF_USER` / `STAFF_PASSWORD` | `staff` / `staff123` | Initial kitchen staff account |
| `COOKIE_SECURE` | `0` | Force `Secure` cookies (`1` for HTTPS; also auto-detected via `X-Forwarded-Proto: https`) |
| `TRUST_PROXY` | `0` | Read client IP from `X-Forwarded-For` (`1` when behind Caddy/Nginx) |
| `BACKUP_INTERVAL_HOURS` | `24` | Automated backup interval (`0` disables background thread) |
| `BACKUP_KEEP_COUNT` | `14` | Number of backup archives to retain |

## Security & Durability Notes

- Direct static requests to `/owner.html` and `/orders.html` redirect through `/owner` and `/orders` auth checks.
- Change default `owner123` / `staff123` passwords immediately before going live.
- Place behind Caddy/Nginx with HTTPS, `COOKIE_SECURE=1`, and `TRUST_PROXY=1` for public deployment.
- See `p1_p2_roadmap.txt` for planned P1 and P2 enhancements (delivery fee/ETA, modifiers beyond radio options, rider dispatch view, thermal receipts, search/tags, payment methods, delivery zones, promo codes, reorder, phone recovery).
