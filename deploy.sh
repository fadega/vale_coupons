#!/usr/bin/env bash
# Deploy the Vale coupon tracker to the server. Run on your Mac:  ./deploy.sh
# Sends the project files, keeps the server's .env and the data volume, rebuilds, checks health.
set -euo pipefail

HOST="${DEPLOY_HOST:-hetzner-server}"
DIR="${DEPLOY_DIR:-}"
URL="${DEPLOY_URL:-https://vale.akiliapps.com/healthz}"
cd "$(dirname "$0")"

# Deploy into the folder the running container was started from, so the .env and data are found
if [ -z "$DIR" ]; then
  DIR="$(ssh "$HOST" "docker inspect vale-coupons --format '{{ index .Config.Labels \"com.docker.compose.project.working_dir\" }}'" 2>/dev/null || true)"
  [ -n "$DIR" ] || { echo "Could not find the running vale-coupons container. Set DEPLOY_DIR=/opt/<folder> and run again."; exit 1; }
fi
echo "Deploying to $HOST:$DIR"

# Run the tests first so a broken version never goes live
python3 -W ignore -m unittest discover -s tests >/dev/null 2>&1 || { echo "Tests failed. Not deploying."; exit 1; }

PKG="/tmp/vale-deploy-$$.tgz"
COPYFILE_DISABLE=1 tar --no-xattrs --exclude='.env' --exclude='.git' --exclude='data' --exclude='__pycache__' --exclude='*.db*' -czf "$PKG" .
scp -q "$PKG" "$HOST:/tmp/vale-deploy.tgz"
rm -f "$PKG"

ssh -t "$HOST" "set -e
  test -f '$DIR/.env' || { echo 'No .env in $DIR. Wrong folder? Nothing was changed.'; exit 1; }
  sudo tar -xzf /tmp/vale-deploy.tgz -C '$DIR' --no-same-owner --no-same-permissions
  sudo chmod -R a+rX '$DIR'
  rm -f /tmp/vale-deploy.tgz
  cd '$DIR' && sudo docker compose up -d --build"

echo "Waiting for the app..."
for i in 1 2 3 4 5 6 7 8 9 10; do
  if curl -fsS "$URL" >/dev/null 2>&1; then echo "Live: $URL is healthy."; exit 0; fi
  sleep 3
done
echo "Health check failed. On the server run: cd $DIR && sudo docker compose logs --tail 50"
exit 1
