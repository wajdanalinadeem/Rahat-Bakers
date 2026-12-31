"""Seed Rahat Bakers (Since 1950) categories and all 549 menu items into data/restaurant.db."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = DATA_DIR / "restaurant.db"
MENU_TXT = BASE_DIR / "menu" / "options.txt"
IMG_DIR = BASE_DIR / "static" / "images" / "products"

# Clean, customer-friendly category ordering (primary category wins for items appearing in multiple categories)
ORDERED_CATEGORIES = [
    ("rahat-special-cake", "Rahat's Special Cakes"),
    ("fresh-cream-cake", "Fresh Cream Cakes"),
    ("butter-cream-cake", "Butter Cream Cakes"),
    ("dry-cakes", "Dry Cakes"),
    ("cheese-cake", "Cheese Cakes"),
    ("ice-cream-cake", "Ice Cream Cakes"),
    ("cup-cakes", "Cup Cakes"),
    ("pastries-pies-and-tarts", "Pastries, Pies & Tarts"),
    ("deserts", "Desserts"),
    ("mousses", "Mousses"),
    ("donuts", "Donuts"),
    ("muffins-and-scones", "Muffins & Scones"),
    ("biscuits", "Biscuits"),
    ("baqar-khani-puff-ties", "Baqar Khani & Puff Ties"),
    ("breads-and-buns", "Breads & Buns"),
    ("rusk", "Rusk"),
    ("sweets-pakistani-indian", "Pakistani & Indian Sweets"),
    ("sweets-arabian-turkish", "Arabian & Turkish Sweets"),
    ("toffees-candies", "Toffees & Candies"),
    ("namkeen", "Namkeen"),
    ("rahats-special", "Rahat's Special Snacks"),
    ("burgers", "Burgers"),
    ("sandwiches", "Sandwiches"),
    ("pizzas", "Pizzas"),
    ("rolls-samosa", "Rolls & Samosa"),
    ("patties-pies", "Patties & Pies"),
    ("salads", "Salads"),
    ("dairy", "Dairy"),
    ("ramadan-deal", "Ramadan Deals"),
    ("wedding-and-celebration-cakes", "Wedding & Celebration Cakes"),
]

# Explicit fallback mapping for the 6 items listed only under parent/online categories
FALLBACK_CATEGORY = {
    "black-currant-biscuit-kg": "biscuits",
    "black-forest-2": "fresh-cream-cake",
    "cheese-cake": "cheese-cake",
    "chocolate-fudge-3": "fresh-cream-cake",
    "pineapple-2": "fresh-cream-cake",
    "seasonal-fresh-fruit-cake": "fresh-cream-cake",
}

CATEGORY_DESCRIPTIONS = {
    "Rahat's Special Cakes": "Signature handcrafted cake from Rahat Bakers, baked fresh since 1950.",
    "Fresh Cream Cakes": "Light sponge layered with fresh whipped cream.",
    "Butter Cream Cakes": "Classic bakery cake finished with smooth buttercream frosting.",
    "Dry Cakes": "Rich tea-time loaf and sponge cake, baked golden.",
    "Cheese Cakes": "Creamy chilled cheesecake with a delicate base.",
    "Ice Cream Cakes": "Chilled celebration ice cream cake from Rahat Bakers.",
    "Cup Cakes": "Individual frosted cupcake, ideal for sharing or gifting.",
    "Pastries, Pies & Tarts": "Freshly baked pastry, pie, or tart from our patisserie counter.",
    "Desserts": "Sweet chilled dessert crafted fresh at Rahat Bakers.",
    "Mousses": "Airy, silky mousse dessert.",
    "Donuts": "Soft glazed or filled bakery donut.",
    "Muffins & Scones": "Warm, tender muffin or classic tea-time scone.",
    "Biscuits": "Crisp, buttery Rahat Bakers biscuit baked in small batches.",
    "Baqar Khani & Puff Ties": "Flaky golden puff pastry — a Lahori tea-time favourite.",
    "Breads & Buns": "Soft, freshly baked daily bread or bun.",
    "Rusk": "Crunchy twice-baked rusk, perfect with chai.",
    "Pakistani & Indian Sweets": "Traditional mithai crafted with heritage recipes since 1950.",
    "Arabian & Turkish Sweets": "Rich nut-filled Middle Eastern & Turkish confectionery.",
    "Toffees & Candies": "Classic sweet toffee or candy treat.",
    "Namkeen": "Crunchy savoury snack mix from Rahat Bakers.",
    "Rahat's Special Snacks": "Freshly prepared Rahat Bakers signature savoury snack.",
    "Burgers": "Hearty bakery-style burger prepared fresh.",
    "Sandwiches": "Freshly made sandwich on soft Rahat bread.",
    "Pizzas": "Oven-baked pizza with fresh toppings.",
    "Rolls & Samosa": "Golden crisp roll or samosa, great for chai time.",
    "Patties & Pies": "Flaky puff pastry filled with savoury stuffing.",
    "Salads": "Freshly prepared chilled salad.",
    "Dairy": "Fresh dairy item from Rahat Bakers.",
    "Ramadan Deals": "Special Ramadan value platter or combo.",
    "Wedding & Celebration Cakes": "Custom celebration & wedding cake crafted to order.",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_options_txt(path: Path) -> tuple[dict[str, list[dict[str, str]]], dict[str, dict[str, str]]]:
    text = path.read_text(encoding="utf-8")
    cat_items: dict[str, list[dict[str, str]]] = {}
    all_by_slug: dict[str, dict[str, str]] = {}
    current_slug = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        m_cat = re.match(r"^##\s+.+?\(\d+\s+items?\)\s+\[slug:\s*([^\]]+)\]", line)
        if m_cat:
            current_slug = m_cat.group(1).strip()
            cat_items.setdefault(current_slug, [])
            continue
        m_item = re.match(r"^-\s+(.+?)\s+\|\s+slug:\s*([^\s|]+)\s+\|\s+image:\s*(.*)$", line)
        if m_item and current_slug:
            name = m_item.group(1).strip()
            slug = m_item.group(2).strip()
            img_rel = m_item.group(3).strip()
            img_name = Path(img_rel).name if img_rel else ""
            item = {"name": name, "slug": slug, "image": img_name}
            cat_items[current_slug].append(item)
            all_by_slug.setdefault(slug, item)

    return cat_items, all_by_slug


def main() -> None:
    if not MENU_TXT.is_file():
        raise SystemExit(f"Missing {MENU_TXT}")
    if not DB_PATH.is_file():
        raise SystemExit(f"Missing {DB_PATH} — run server.py once first to initialize schema.")

    # Backup existing DB before replacing menu data
    backup_dir = DATA_DIR / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / "restaurant-pre-rahat-seed.db"
    if not backup_path.exists():
        shutil.copy2(DB_PATH, backup_path)
        print(f"Backed up previous DB to {backup_path}")

    cat_items, all_by_slug = parse_options_txt(MENU_TXT)
    print(f"Parsed {len(all_by_slug)} unique products across {len(cat_items)} source sections.")

    now = utc_now_iso()
    assigned_slugs: set[str] = set()
    page_items: dict[str, list[dict[str, str]]] = {slug: [] for slug, _ in ORDERED_CATEGORIES}

    # Assign each item once to its first matching ordered category
    for cat_slug, _ in ORDERED_CATEGORIES:
        for item in cat_items.get(cat_slug, []):
            s = item["slug"]
            if s in assigned_slugs:
                continue
            assigned_slugs.add(s)
            page_items[cat_slug].append(item)

    # Assign any remaining items using explicit fallback map (or Fresh Cream Cakes / Biscuits)
    for slug, item in sorted(all_by_slug.items()):
        if slug in assigned_slugs:
            continue
        target = FALLBACK_CATEGORY.get(slug, "rahat-special-cake")
        page_items[target].append(item)
        assigned_slugs.add(slug)

    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("DELETE FROM order_items")
        conn.execute("DELETE FROM orders")
        conn.execute("DELETE FROM chat_messages")
        conn.execute("DELETE FROM menu_items")
        conn.execute("DELETE FROM menu_pages")

        page_id_by_slug: dict[str, int] = {}
        for idx, (cat_slug, title) in enumerate(ORDERED_CATEGORIES, start=1):
            cur = conn.execute(
                "INSERT INTO menu_pages (title, sort_order, created_at) VALUES (?, ?, ?)",
                (title, idx, now),
            )
            page_id_by_slug[cat_slug] = int(cur.lastrowid)

        inserted = 0
        for cat_slug, title in ORDERED_CATEGORIES:
            pid = page_id_by_slug[cat_slug]
            desc = CATEGORY_DESCRIPTIONS.get(title, f"Fresh {title.lower()} from Rahat Bakers.")
            for item in page_items[cat_slug]:
                img_name = item["image"]
                img_url = f"/images/products/{img_name}" if img_name and (IMG_DIR / img_name).is_file() else ""
                images_json = json.dumps([img_url] if img_url else [])
                long_desc = (
                    f"{item['name']} — {title} by Rahat Bakers & Sweets (Since 1950). "
                    "Prices vary by weight, size, or customization; message us in Chat to confirm price and availability."
                )
                conn.execute(
                    """
                    INSERT INTO menu_items (
                        page_id, title, description, long_description, price,
                        image_url, images, options, available, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (pid, item["name"], desc, long_desc, 0.0, img_url, images_json, "[]", 1, now),
                )
                inserted += 1

        # Update bakery store hours (8:00 AM - 11:00 PM)
        hours_val = json.dumps({
            "mode": "open",
            "schedule_enabled": True,
            "open_time": "08:00",
            "close_time": "23:00",
            "message": "",
        })
        conn.execute(
            "INSERT INTO store_settings (key, value) VALUES ('hours', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (hours_val,),
        )
        conn.commit()
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.close()

    print(f"Seeded {len(ORDERED_CATEGORIES)} categories and {inserted} unique menu items!")
    for cat_slug, title in ORDERED_CATEGORIES:
        print(f"  {title:30s}: {len(page_items[cat_slug]):3d} items")


if __name__ == "__main__":
    main()
