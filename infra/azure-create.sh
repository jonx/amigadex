#!/bin/sh
# SPDX-License-Identifier: MIT
#
# Create the Amigadex web app on an existing Linux App Service plan, once, from
# a machine where `az login` has been done. Deployments then come from GitHub
# Actions (.github/workflows/deploy.yml), never from here.
#
#   sh infra/azure-create.sh [<web app>] [<resource group>] [<plan>]
#
# Defaults match the plan that already hosts the aros-pkg portal.
set -eu
app=${1:-amigadex}
rg=${2:-rg-aros}
plan=${3:-asp-aros-linux}

az webapp create -g "$rg" -p "$plan" -n "$app" --runtime "PYTHON:3.12" -o none
az webapp config set -g "$rg" -n "$app" --always-on true --startup-file "startup.sh" \
    --ftps-state Disabled -o none
# Where the data lives and how SQLite behaves on the /home SMB mount (see README).
az webapp config appsettings set -g "$rg" -n "$app" -o none --settings \
    SCM_DO_BUILD_DURING_DEPLOYMENT=true \
    WEBSITES_ENABLE_APP_SERVICE_STORAGE=true \
    AMIGADEX_DB=/home/data/amigadex/amigadex.db \
    AMIGADEX_JOURNAL=delete \
    AMIGADEX_CRAWL_HOURS=3 \
    WEBSITE_TIME_ZONE=UTC
# Publish-profile deployments need the SCM basic-auth endpoint.
az resource update -g "$rg" --namespace Microsoft.Web --parent "sites/$app" \
    --resource-type basicPublishingCredentialsPolicies --name scm --set properties.allow=true -o none
# One instance only: SQLite on the shared mount tolerates one writer and no WAL.
az appservice plan update -g "$rg" -n "$plan" --number-of-workers 1 -o none

echo "azure-create: $app created on $plan. Now, in the GitHub repository:"
echo "  1. Settings > Secrets > Actions: AZURE_WEBAPP_PUBLISH_PROFILE = the output of"
echo "       az webapp deployment list-publishing-profiles -g $rg -n $app --xml"
echo "  2. Settings > Variables > Actions: AZURE_WEBAPP_NAME = $app (only if not 'amigadex')"
echo "  3. Optional app settings, set in the portal (Configuration) or with 'az webapp config appsettings set':"
echo "       OPENAI_API_KEY               search by meaning"
echo "       GITHUB_OAUTH_CLIENT_ID, GITHUB_OAUTH_CLIENT_SECRET, AMIGADEX_ADMINS=$USER   sign in with GitHub and admin (see README)"
echo "     and GITHUB_TOKEN (read-only token) for the project crawl:"
echo "       az webapp config appsettings set -g $rg -n $app --settings GITHUB_TOKEN=..."
echo "Then push to main. The site answers at https://$app.azurewebsites.net/"
