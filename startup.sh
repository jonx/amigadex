#!/bin/sh
# Startup command of the Azure App Service web app (also fine on any host).
# One worker: the TF-IDF index for "Does it exist?" is built once per process,
# and the plan is a single shared core. Threads serve concurrent requests; the expensive pages
# take only a few of them at a time (amigadex/throttle.py), so the others stay free for the quick ones.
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
# The access log says what was asked and how it went, never by whom: no IP address, no query string, no user agent.
exec gunicorn --bind "0.0.0.0:${PORT:-8000}" --workers 1 --threads 12 --timeout 120 \
     --access-logfile - --access-logformat '%(t)s "%(m)s %(U)s" %(s)s %(B)s %(M)sms' 'amigadex.web:create_app()'
