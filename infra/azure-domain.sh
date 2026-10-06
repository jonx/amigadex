#!/bin/sh
# SPDX-License-Identifier: MIT
#
# Put Amigadex on its own domain, with a free certificate managed by Azure. Run it twice, from a machine where
# `az login` has been done:
#
#   sh infra/azure-domain.sh <domain> [<web app>] [<resource group>]
#
# 1st run: prints the DNS records to create at the registrar, and stops if Azure cannot see them yet.
# 2nd run (once DNS answers): adds the domain to the app, creates the certificate and binds it.
# Then set AMIGADEX_PUBLIC_URL (see the last lines it prints): only then does the old address redirect.
set -eu
domain=${1:?usage: sh infra/azure-domain.sh <domain> [<web app>] [<resource group>]}
app=${2:-amigadex}
rg=${3:-rg-aros}

verify=$(az webapp show -g "$rg" -n "$app" --query customDomainVerificationId -o tsv)
ip=$(python3 -c "import socket; print(socket.gethostbyname('$app.azurewebsites.net'))" 2>/dev/null || echo '<the IP of $app.azurewebsites.net>')
dots=$(printf '%s' "$domain" | tr -cd '.' | wc -c)

echo "DNS records for $domain:"
if [ "$dots" -ge 2 ]; then                       # a subdomain (www.amigadex.org, amigadex.example.org): a CNAME
    sub=${domain%%.*}
    echo "  CNAME  $sub         $app.azurewebsites.net"
    echo "  TXT    asuid.$sub   $verify"
else                                             # the bare domain (amigadex.org): an A record
    echo "  A      @             $ip"
    echo "  TXT    asuid         $verify"
    echo "  (and, for www.$domain, also: CNAME www $app.azurewebsites.net and TXT asuid.www $verify)"
fi

if ! az webapp config hostname add -g "$rg" --webapp-name "$app" --hostname "$domain" -o none 2>/dev/null; then
    echo "Azure cannot verify $domain yet: create the records above, wait for DNS, then run this again."
    exit 1
fi
echo "$domain added to $app."

# The managed certificate is made asynchronously: `ssl create` may answer before it exists (an empty "accepted"),
# so the certificate is looked up by name until it shows, then bound. Safe to run again at any point.
# Read through the REST API: some CLI versions fail to parse `az webapp config ssl list` and return nothing.
sub=$(az account show --query id -o tsv)
cert_of() {
    az rest --method get \
        --url "/subscriptions/$sub/resourceGroups/$rg/providers/Microsoft.Web/certificates?api-version=2023-12-01" \
        --query "value[?properties.subjectName=='$domain'].properties.thumbprint | [0]" -o tsv 2>/dev/null
}
thumb=$(cert_of)
if [ -z "$thumb" ]; then
    echo "Creating the managed certificate (a few minutes)..."
    az webapp config ssl create -g "$rg" -n "$app" --hostname "$domain" -o none 2>/dev/null || true
    for i in $(seq 1 12); do
        thumb=$(cert_of)
        [ -n "$thumb" ] && break
        sleep 15
    done
fi
if [ -z "$thumb" ]; then
    # Some subscriptions do not list managed certificates through the API at all (seen with amigadex.com): the
    # portal binds them in two clicks once Azure has made them, usually within a few minutes.
    echo "The certificate for $domain could not be read back from here. In the portal: App Service $app >"
    echo "Custom domains > $domain > Add binding > the managed certificate for $domain, SNI SSL > Add."
    echo "(Certificates > Managed certificates shows when it is ready.)"
    exit 1
fi
echo "Certificate $thumb found, binding it to $domain..."
az webapp config ssl bind -g "$rg" -n "$app" --certificate-thumbprint "$thumb" --ssl-type SNI -o none
# HTTPS Only stays off: Amiga browsers that cannot speak today's TLS still reach the site over plain HTTP.

echo "https://$domain/ is served by $app. Last steps:"
echo "  1. GitHub OAuth app (Settings > Developer settings > OAuth Apps): callback URL ="
echo "       https://$domain/auth/github/callback"
echo "  2. az webapp config appsettings set -g $rg -n $app --settings AMIGADEX_PUBLIC_URL=https://$domain"
echo "     From then on every other address redirects to https://$domain, and visitors' 'Your index' cookie comes along."
