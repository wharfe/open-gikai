#!/usr/bin/env bash
# Run the locked wrangler from the repository root (#154):
#
#   bash tools/wrangler-cli/run.sh deploy     production (Cloudflare "deploy command")
#   bash tools/wrangler-cli/run.sh preview    other branches ("Preview command")
#
# Cloudflare Workers Builds runs these two lines; they are dashboard settings, so
# renaming or moving this file stops the site's deploys. Record of the settings:
# docs/cloudflare-cutover.md.
#
# `npx wrangler@X` pinned only wrangler: everything below it was resolved again on
# every build, in a process that can deploy to Cloudflare. `npm ci` installs the
# reviewed lock instead, and --ignore-scripts runs no package's install script. The
# binaries wrangler needs (esbuild, workerd) are packages of their own in the lock.
set -euo pipefail

cd "$(dirname "$0")/../.."
npm ci --prefix tools/wrangler-cli --ignore-scripts --no-audit --no-fund
exec tools/wrangler-cli/node_modules/.bin/wrangler "$@"
