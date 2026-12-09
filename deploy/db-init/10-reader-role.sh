#!/bin/bash
# Read-only role "fuel_reader" for the API (docs/server.md).
#
# PostgreSQL runs this on the first start of an empty data volume. It can be run
# again at any time (it is idempotent), e.g. for a volume created before it existed:
#   docker compose -f deploy/compose.yaml exec db bash /docker-entrypoint-initdb.d/10-reader-role.sh
#
# The role may only read. It gets USAGE and SELECT on the fuel_prices_relational*
# schemas that exist, and by default on every schema and table the owner
# ($POSTGRES_USER, the worker) creates later: a rebuild writes <schema>_part and
# renames it, so grants on the old schema alone would be lost.
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v reader_password="${FUEL_PRICES_READER_PASSWORD:?set FUEL_PRICES_READER_PASSWORD}" \
     -v owner="$POSTGRES_USER" <<'SQL'
SELECT 'CREATE ROLE fuel_reader LOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'fuel_reader') \gexec
ALTER ROLE fuel_reader WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'reader_password';
ALTER ROLE fuel_reader SET default_transaction_read_only = on;

ALTER DEFAULT PRIVILEGES FOR ROLE :"owner" GRANT USAGE ON SCHEMAS TO fuel_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE :"owner" GRANT SELECT ON TABLES TO fuel_reader;

SELECT format('GRANT USAGE ON SCHEMA %I TO fuel_reader', nspname),
       format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO fuel_reader', nspname)
FROM pg_namespace WHERE nspname LIKE 'fuel\_prices\_relational%' \gexec
SQL
echo "fuel_reader: ready"
