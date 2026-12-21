# PersonalAgent - Dockerfile voor de Fly.io-deploy (stap 11)
# Opslaan als `Dockerfile` in de projectroot (naast server.py), vóór `fly deploy`.
# Werkt met uv: officiële uv-image met Python 3.12, dependencies uit de lockfile.

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

WORKDIR /app

# Eerst alleen de dependency-definities: die laag wordt gecachet zolang
# pyproject.toml/uv.lock niet veranderen (snelle herbouws bij code-wijzigingen)
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen

# Dan pas de eigen code (één server.py + één utils/-map, klein en snel)
COPY server.py .
COPY utils/ ./utils/

# Fly stuurt verkeer naar internal_port 8000; HOST/PORT komen uit fly.toml [env]
EXPOSE 8000

CMD ["uv", "run", "--frozen", "server.py"]