# Image of the server: the worker (src/server_worker.py, the default command) and
# the API (api/, run with gunicorn by deploy/compose.yaml). Build from the repository root:
#   docker compose -f deploy/compose.yaml build
FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Europe/Rome

WORKDIR /app
COPY deploy/requirements-server.txt deploy/requirements-server.txt
RUN pip install --no-cache-dir -r deploy/requirements-server.txt

COPY src/ src/
COPY api/ api/
# the reference files the code reads at run time
COPY docs/fuel_name_map.csv docs/db_sample.tsv docs/fuel_prices_metadata.yaml \
     docs/fuel_prices_flagged_metadata.yaml docs/fuel_prices_relational_metadata.yaml docs/

RUN useradd --create-home --uid 1000 fuel && mkdir -p /app/data && chown fuel /app/data
USER fuel
VOLUME /app/data

# unhealthy after 26 h without a successful update (healthy while bootstrapping)
HEALTHCHECK --interval=10m --timeout=30s --start-period=5m \
    CMD ["python", "src/server_worker.py", "health"]
CMD ["python", "src/server_worker.py", "run"]
