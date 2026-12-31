window.App = {
  esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  },

  money(value) {
    const num = Number(value || 0);
    const formatted = Number.isInteger(num) ? String(num) : num.toFixed(2).replace(/\.?0+$/, "");
    return "Rs " + formatted;
  },

  priceLabel(value) {
    const num = Number(value || 0);
    if (num <= 0) return "Price on request";
    return this.money(num);
  },

  formatTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
  },

  fallbackImage() {
    return "data:image/svg+xml;utf8," + encodeURIComponent(
      `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 250"><rect width="400" height="250" fill="#f3f1ec"/><circle cx="200" cy="125" r="44" fill="#e2ddd3"/><text x="200" y="132" text-anchor="middle" font-family="sans-serif" font-size="14" fill="#8b8275">No image</text></svg>`
    );
  },

  async api(url, options = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (res.status === 401 && !url.startsWith("/api/auth/") && (window.location.pathname === "/owner" || window.location.pathname === "/orders")) {
        window.location.replace(`/login?next=${encodeURIComponent(window.location.pathname)}`);
      }
      throw new Error(data.error || `Request failed (${res.status})`);
    }
    return data;
  },

  setCookie(name, value, days = 365) {
    const maxAge = days * 24 * 60 * 60;
    const expires = new Date(Date.now() + maxAge * 1000).toUTCString();
    document.cookie = `${encodeURIComponent(name)}=${encodeURIComponent(value)}; max-age=${maxAge}; expires=${expires}; path=/; SameSite=Lax`;
  },

  getCookie(name) {
    const prefix = encodeURIComponent(name) + "=";
    for (const rawPart of document.cookie.split(";")) {
      const part = rawPart.trim();
      if (part.startsWith(prefix)) {
        return decodeURIComponent(part.slice(prefix.length));
      }
    }
    return "";
  },

  renderChatTimeline({ orders = [], messages = [], viewer = "client", customerName = "Customer", highlightOrderId = null } = {}) {
    const events = [];
    for (const o of orders) {
      events.push({ type: "order", ts: Date.parse(o.created_at) || 0, id: o.id || 0, data: o });
    }
    for (const m of messages) {
      events.push({ type: "message", ts: Date.parse(m.created_at) || 0, id: m.id || 0, data: m });
    }
    events.sort((a, b) => {
      if (a.ts !== b.ts) return a.ts - b.ts;
      if (a.type !== b.type) return a.type === "order" ? -1 : 1;
      return a.id - b.id;
    });

    if (events.length === 0) {
      const emptyText = viewer === "client"
        ? "No orders or messages yet. Place an order or say hello to the kitchen."
        : "No messages from this customer yet.";
      return `<div class="empty-state">${emptyText}</div>`;
    }

    return events.map((ev) => {
      if (ev.type === "order") {
        const o = ev.data;
        const isHighlighted = highlightOrderId !== null && Number(o.id) === Number(highlightOrderId);
        const itemsHtml = (o.items || []).map((it) => `
          <li>
            <span><strong>${it.quantity}×</strong> ${this.esc(it.title)}</span>
            <span class="muted">${this.money(it.line_total)}</span>
          </li>
        `).join("");
        return `
          <div class="chat-order-card ${viewer === "client" ? "mine" : "theirs"} ${isHighlighted ? "highlighted" : ""}" data-order-id="${o.id}">
            <div class="chat-order-head">
              <div>
                <div class="chat-order-num">Order #${o.id}</div>
                <div class="chat-meta" style="opacity:0.8;margin-top:0.1rem;">${this.esc(this.formatTime(o.created_at))}</div>
              </div>
              <span class="badge badge-${this.esc(o.status)}">${this.esc(o.status)}</span>
            </div>
            <ul class="chat-order-items">${itemsHtml}</ul>
            ${o.delivery_address ? `<div class="chat-order-notes"><strong>Delivery:</strong> ${this.esc(o.delivery_address)}</div>` : ""}
            ${o.notes ? `<div class="chat-order-notes">${this.esc(o.notes)}</div>` : ""}
            <div class="chat-order-payment">
              <span>Payment</span>
              <strong>${this.money(o.total)}</strong>
            </div>
            ${viewer === "client" && o.editable ? `
              <div class="chat-order-edit-bar">
                <span class="muted" style="font-size:0.74rem;">${Math.max(1, Math.ceil((o.seconds_left || 0) / 60))}m left to edit/cancel</span>
                <div style="display:flex;gap:0.35rem;">
                  <button type="button" class="btn btn-secondary btn-sm" style="padding:0.22rem 0.55rem;font-size:0.75rem;" onclick="openEditOrderModal(${o.id})">Edit</button>
                  <button type="button" class="btn btn-danger btn-sm" style="padding:0.22rem 0.55rem;font-size:0.75rem;" onclick="cancelClientOrder(${o.id})">Cancel</button>
                </div>
              </div>
            ` : ""}
          </div>
        `;
      }
      const m = ev.data;
      const isMine = viewer === "client" ? m.sender === "client" : m.sender === "staff";
      const senderLabel = viewer === "client"
        ? (m.sender === "client" ? "You" : "Kitchen")
        : (m.sender === "client" ? customerName : "Staff");
      return `
        <div class="chat-bubble ${isMine ? "client" : "staff"}">
          <div>${this.esc(m.message)}</div>
          <div class="chat-meta">${this.esc(senderLabel)} · ${this.esc(this.formatTime(m.created_at))}</div>
        </div>
      `;
    }).join("");
  },

  toast(message, ms = 2600) {
    let el = document.getElementById("app-toast");
    if (!el) {
      el = document.createElement("div");
      el.id = "app-toast";
      el.className = "toast";
      document.body.appendChild(el);
    }
    el.textContent = message;
    el.classList.add("show");
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => el.classList.remove("show"), ms);
  },
};
