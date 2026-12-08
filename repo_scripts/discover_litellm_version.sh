#!/bin/bash
# discover_litellm_version.sh
#
# Prints the newest litellm-database release tag (highest vX.Y.Z) on ghcr.io
# to stdout, or nothing (+ exit 1) if the registry is unreachable or no
# vX.Y.Z tag is found. Shared by build-container-multiarch.sh and
# .github/workflows/buildmultiarchandpush.yml, so local builds and CI can
# never drift onto different litellm versions.
#
# ghcr.io/berriai/litellm-database is a public package, so an anonymous
# registry token is enough.
#
# Deliberately the newest release, not the one behind the floating
# "main-stable" (litellm stopped publishing main-vX.Y.Z-stable tags after
# main-v1.83.14-stable; the stable channel can lag releases). Only plain
# vX.Y.Z tags count: -rc.N, unprefixed "1.2.3-rc.N" and the floating
# main-latest/main-nightly/main-rc/main-dev tags are ignored.
#
# Can't just take the newest GitHub release (the way some of our other
# repos' build scripts do for e.g. pgvector: `curl .../tags | jq -r
# '.[0].name'`): a GitHub release does not guarantee that the image was
# already pushed. So this queries the registry's own tag list -- ground
# truth of what image actually exists -- not GitHub. The registry
# paginates (3000+ tags total), which needs the response's Link header, so
# the curl call below only fetches an anonymous pull token; the paginated
# listing + version-max selection happens in a single embedded python3
# (stdlib urllib) call.

set -euo pipefail

token="$(curl -fsSL "https://ghcr.io/token?service=ghcr.io&scope=repository:berriai/litellm-database:pull" \
  | python3 -c 'import sys, json; print(json.load(sys.stdin)["token"])')"
[[ -n "${token}" ]] || exit 1

python3 -c "
import json, re, urllib.request

token = '${token}'
base = 'https://ghcr.io/v2/berriai/litellm-database'
url = f'{base}/tags/list?n=1000'
tags = []
for _ in range(50):
    req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.load(resp)
        tags.extend(data['tags'])
        link = resp.headers.get('Link', '')
    m = re.search(r'<([^>]+)>;\\s*rel=\\\"next\\\"', link)
    if not m:
        break
    path = m.group(1)
    url = 'https://ghcr.io' + path if path.startswith('/') else path

versions = [
    (tuple(int(p) for p in m.group(1).split('.')), t)
    for t in tags
    if (m := re.match(r'^v(\\d+\\.\\d+\\.\\d+)\$', t))
]
if not versions:
    raise SystemExit(1)
print(max(versions)[1], end='')
"
