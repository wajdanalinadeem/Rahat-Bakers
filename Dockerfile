FROM python:3.12-slim

WORKDIR /app

COPY server.py ./
COPY static ./static
COPY seed_data ./seed_data

ENV HOST=0.0.0.0
ENV PORT=8000
ENV DATA_DIR=/app/data

RUN mkdir -p /app/data/uploads /app/data/backups

VOLUME ["/app/data"]
EXPOSE 8000

CMD ["sh", "-c", "mkdir -p \"$DATA_DIR/uploads\" \"$DATA_DIR/backups\" && if [ ! -f \"$DATA_DIR/restaurant.db\" ] && [ -f /app/seed_data/restaurant.db ]; then cp /app/seed_data/restaurant.db \"$DATA_DIR/restaurant.db\"; fi && exec python server.py"]
