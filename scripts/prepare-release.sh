#!/bin/sh
set -eu

cd /app

echo '[release] reconciling verified existing schema...'
python manage.py reconcile_existing_schema --record

echo '[release] checking migration history and schema conflicts...'
python manage.py check_release_migrations

echo '[release] applying migrations...'
python manage.py migrate --noinput

echo '[release] collecting static files...'
python manage.py collectstatic --noinput
