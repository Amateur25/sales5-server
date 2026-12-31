FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY deploy/requirements.txt /tmp/sales5-requirements.txt
RUN python -m pip install --no-cache-dir -r /tmp/sales5-requirements.txt \
    && rm /tmp/sales5-requirements.txt \
    && groupadd --gid 10001 sales5 \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin sales5 \
    && mkdir /app/data

COPY sales5/ /app/sales5/
COPY config/products.json /app/config/products.json

USER 10001:10001
EXPOSE 8000

CMD ["python", "-m", "sales5", "serve", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8000", "--db", "/app/data/sales5.sqlite"]
