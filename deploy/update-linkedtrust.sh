#!/bin/sh -e
# Bring the LinkedTrust team's GovKit (VM 200, /opt/govkit) to origin/main.
cd /opt/govkit
git pull --ff-only -q
venv/bin/pip install -q -r requirements.txt
OWNER_URL=$(grep '^GOVKIT_MIGRATE_DATABASE_URL=' .env | cut -d= -f2-)
DATABASE_URL="$OWNER_URL" venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py collectstatic --noinput
sudo systemctl restart govkit
