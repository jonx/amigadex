#!/bin/sh
# Azure App Service WebJob: runs `python -m amigadex update` on the schedule in
# settings.job, inside the web app's container, so the app's settings
# (AMIGADEX_DB, AMIGADEX_JOURNAL, GITHUB_TOKEN...) apply.
#
# Deployed with the app from App_Data/jobs/triggered/update/. Needs Always On,
# WEBSITES_ENABLE_APP_SERVICE_STORAGE=true and a WEBJOBS_IDLE_TIMEOUT longer
# than the quietest stretch of a crawl (the crawler waits 2 s between pages).
set -eu
cd /home/site/wwwroot
# Oryx puts the packages in antenv, either in place or extracted under /tmp at startup.
for venv in antenv/bin/activate /tmp/*/antenv/bin/activate; do
    if [ -f "$venv" ]; then . "$venv"; break; fi
done
python -c "import flask, feedparser, requests" 2>/dev/null || python -m pip install -q --user -r requirements.txt
echo "amigadex update: $(date -u +%FT%TZ) db=${AMIGADEX_DB:-data/amigadex.db}"
exec python -m amigadex update
