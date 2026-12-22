#!/usr/bin/env bash
# Regenerate TickForge interactive static showcase portal and publish to gh-pages branch.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [[ -x "$REPO_ROOT/.venv/bin/tickforge" ]]; then
  TICKFORGE="$REPO_ROOT/.venv/bin/tickforge"
else
  TICKFORGE="tickforge"
fi

"$TICKFORGE" export-site --repo-root "$REPO_ROOT" --out-dir "$REPO_ROOT/site"

REMOTE_URL="${TICKFORGE_REMOTE:-$(git remote get-url origin)}"
TMP_DEPLOY="$(mktemp -d /tmp/tickforge-pages.XXXXXX)"
trap 'rm -rf "$TMP_DEPLOY"' EXIT

cp "$REPO_ROOT/site/index.html" "$REPO_ROOT/site/data.json" "$TMP_DEPLOY/"
if [[ -f "$REPO_ROOT/docs/screenshots/overview_portal.png" ]]; then
  cp "$REPO_ROOT/docs/screenshots/overview_portal.png" "$TMP_DEPLOY/og-card.png"
fi
touch "$TMP_DEPLOY/.nojekyll"

git -C "$TMP_DEPLOY" init -b gh-pages >/dev/null
git -C "$TMP_DEPLOY" add .
git -C "$TMP_DEPLOY" commit -m "deploy: update TickForge Showcase Portal ($(date -u +%Y-%m-%dT%H:%M:%SZ))" >/dev/null
git -C "$TMP_DEPLOY" remote add origin "$REMOTE_URL"
GIT_TERMINAL_PROMPT=0 git -C "$TMP_DEPLOY" -c http.postBuffer=524288000 -c http.version=HTTP/1.1 push -u origin gh-pages --force

echo "Published TickForge showcase -> https://shameless0817.github.io/tickforge/"
