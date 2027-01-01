#!/bin/bash
# Runs once on a fresh PostgreSQL data volume.
(
  set -eu
  export APP_PASSWORD="$(cat /run/secrets/password)"
  psql -v ON_ERROR_STOP=1 --username postgres --dbname flocks <<'SQL'
\getenv password APP_PASSWORD
CREATE ROLE flocks LOGIN PASSWORD :'password';
GRANT CONNECT ON DATABASE flocks TO flocks;
GRANT USAGE, CREATE ON SCHEMA public TO flocks;
SQL
)
