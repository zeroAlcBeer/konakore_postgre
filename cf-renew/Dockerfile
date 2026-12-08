FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

# curl checks the cookie (see works() in cf_renew.py); the rest is what
# Camoufox's Firefox needs to run headless.
RUN apt-get update && \
    apt-get install -y --no-install-recommends ca-certificates curl \
        libgtk-3-0 libx11-xcb1 libasound2 libdbus-glib-1-2 libxtst6 && \
    rm -rf /var/lib/apt/lists/* && \
    useradd -m -u 1000 app && mkdir /data && chown app /data

USER app
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_CACHE=1 PATH=/app/.venv/bin:$PATH
COPY --chown=app pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev
# Bake the browser into the image instead of downloading it at run time.
RUN python -m camoufox fetch
COPY --chown=app cf_renew.py ./

ENTRYPOINT ["python", "cf_renew.py"]
