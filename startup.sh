#!/bin/sh
# Startup command of the Azure App Service web app (also fine on any host).
# One worker: the TF-IDF index for "Does it exist?" is built once per process,
# and the plan is a single shared core. Threads serve concurrent requests.
cd /home/site/wwwroot 2>/dev/null || cd "$(dirname "$0")"
[ -f antenv/bin/activate ] && . antenv/bin/activate
exec gunicorn --bind "0.0.0.0:${PORT:-8000}" --workers 1 --threads 4 --timeout 120 \
     --access-logfile - 'amigadex.web:create_app()'
