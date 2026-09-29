#!/bin/sh
# Startup command of the Azure App Service web app (also fine on any host).
# One worker: the TF-IDF index for "Does it exist?" is built once per process,
# and the plan is a single shared core. Threads serve concurrent requests.
#
# On App Service, Oryx extracts the build (code + antenv) to a directory under
# /tmp and runs this script from there; /home/site/wwwroot only holds the
# compressed output. So: stay where we are if the code is here, else look.
if [ ! -d amigadex ]; then
    for d in "$(dirname "$0")" /home/site/wwwroot /tmp/*; do
        if [ -d "$d/amigadex" ]; then cd "$d"; break; fi
    done
fi
[ -f antenv/bin/activate ] && . antenv/bin/activate
exec gunicorn --bind "0.0.0.0:${PORT:-8000}" --workers 1 --threads 4 --timeout 120 \
     --access-logfile - 'amigadex.web:create_app()'
