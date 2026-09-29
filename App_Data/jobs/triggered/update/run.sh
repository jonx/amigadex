#!/bin/sh
# Azure App Service WebJob: runs `python -m amigadex update` on the schedule in
# settings.job, inside the web app's container, so the app's settings
# (AMIGADEX_DB, AMIGADEX_JOURNAL, GITHUB_TOKEN...) apply.
#
# Deployed with the app from App_Data/jobs/triggered/update/. Needs Always On,
# WEBSITES_ENABLE_APP_SERVICE_STORAGE=true and a WEBJOBS_IDLE_TIMEOUT longer
# than the quietest stretch of a crawl (the crawler waits 2 s between pages).
set -eu
# Oryx extracts the build (code + antenv virtualenv) under /tmp at container
# startup; /home/site/wwwroot only holds the compressed output. Find the code.
app=""
for d in /tmp/* /home/site/wwwroot; do
    if [ -d "$d/amigadex" ]; then app=$d; break; fi
done
[ -n "$app" ] || { echo "amigadex update: no extracted app found under /tmp or wwwroot" >&2; exit 1; }
cd "$app"
[ -f antenv/bin/activate ] && . antenv/bin/activate
python -c "import flask, feedparser, requests" 2>/dev/null || python -m pip install -q --user -r requirements.txt
echo "amigadex update: $(date -u +%FT%TZ) app=$app db=${AMIGADEX_DB:-data/amigadex.db}"
exec python -m amigadex update
