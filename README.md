# Hearth — Minimal Restaurant App

A lightweight, zero-dependency restaurant web app built with Python's standard library (`http.server` + `sqlite3`) and vanilla HTML/CSS/JS.

## Pages

- **`/` (Client Menu)** — Browse paginated menu slides, build an order in the slide-out bag, submit it, and use a single cookie-backed **Chat** drawer where your orders appear inline as order cards.
- **`/login` (Staff Sign In)** — Sign in as **Owner** (`owner` / `owner123` by default) or **Kitchen Staff** (`staff` / `staff123` by default). Change default passwords immediately via `/owner` or `OWNER_PASSWORD` / `STAFF_PASSWORD` env vars.
- **`/owner` (Owner Menu Manager — Owner only)** — Manage menu pages, add/edit/delete items (up to 4 images, description, long description), toggle **In Stock / Sold Out**, run manual backups, and change passwords.
- **`/orders` (Orders Board — Staff & Owner)** — Live **Orders** and **Messages** tabs (5s auto-refresh) with sound/desktop alerts, status-ranked order cards (`pending` → `preparing` → `ready` → `completed` → `cancelled`), delivery addresses, and per-user chat drawer.

## Run Locally

Requires only Python 3.9+ (no `pip install` needed):

```bash
python server.py
```

Open [http://localhost:8000](http://localhost:8000).

Data is stored automatically in `./data/`:
- `data/restaurant.db` — SQLite database
- `data/uploads/` — Uploaded menu item images

## Deploy on a Server

### Option 1: Direct Python
```bash
HOST=0.0.0.0 PORT=8000 DATA_DIR=/var/lib/restaurant python3 server.py
```
Put Nginx or Caddy in front for HTTPS and a custom domain.

### Option 2: Docker
```bash
docker build -t restaurant-app .
docker run -d -p 8000:8000 -v restaurant-data:/app/data --name restaurant restaurant-app
```

## API Overview

- `GET /api/menu?q=...` — List/search menu items
- `POST /api/menu` — Create menu item (`title`, `description`, `price`, `image_data` or `image_url`)
- `PUT /api/menu/:id` — Update menu item
- `DELETE /api/menu/:id` — Delete menu item
- `GET /api/orders?status=...` — List orders with line items and user chat preview
- `POST /api/orders` — Place an order
- `PATCH /api/orders/:id` — Update order status
- `GET /api/chat` — Get current user's orders & single chat thread (tracked via `hearth_user_token` cookie)
- `POST /api/chat` — Send a client message in the user's chat thread
- `GET /api/users/:token/chat` — Get a user's orders & chat thread (staff)
- `POST /api/users/:token/chat` — Send a staff reply in a user's chat thread
- `GET /api/health` — Health check
