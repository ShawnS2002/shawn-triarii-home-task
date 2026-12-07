#!/bin/sh
# Runs ONCE, on the first start of an empty data volume (docker-entrypoint-initdb.d).
# One database + one owner role per service (D10, D37): least privilege between services.
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
     -v ingest_pw="$INGEST_DB_PASSWORD" -v alerts_pw="$ALERTS_DB_PASSWORD" <<'SQL'
CREATE ROLE ingest_user LOGIN PASSWORD :'ingest_pw';
CREATE ROLE alerts_user LOGIN PASSWORD :'alerts_pw';
CREATE DATABASE ingest_db OWNER ingest_user;
CREATE DATABASE alerts_db OWNER alerts_user;
-- Nobody but the owner may connect (PUBLIC has CONNECT by default).
REVOKE ALL ON DATABASE ingest_db FROM PUBLIC;
REVOKE ALL ON DATABASE alerts_db FROM PUBLIC;
SQL
