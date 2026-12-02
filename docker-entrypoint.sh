#!/bin/sh
# Apply pending database migrations, then run the container command.
set -e

ithub migrate --config /app/alembic.ini

exec "$@"
