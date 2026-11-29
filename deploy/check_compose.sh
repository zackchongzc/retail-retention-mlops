#!/usr/bin/env bash
# Checks docker-compose.prod.yml with the real Docker Compose, not just as YAML. CI runs it on every
# pull request (the `quality` job); run it yourself with: bash deploy/check_compose.sh
#
# What it proves:
#   1. the production file, laid over docker-compose.yml, parses and fills in its variables;
#   2. it REFUSES to start when any of the four required settings is empty (an empty key in
#      production would be an open API);
#   3. in the merged result only the proxy publishes ports (80 and 443), the API runs under /api,
#      the dashboard has its reload button off, and the keys reach the API and the dashboard;
#   4. the development file on its own still publishes only on 127.0.0.1.
# The values below are stand-ins and protect nothing. It does not start any container.

set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON=${PYTHON:-python}
PROD=(docker compose -f docker-compose.yml -f docker-compose.prod.yml)
REQUIRED=(API_KEY API_ADMIN_KEY DOMAIN ACME_EMAIL)
SETTINGS=(API_KEY=ci-shared-key API_ADMIN_KEY=ci-admin-key DOMAIN=ci.example.org ACME_EMAIL=ci@example.org)

fail() {
  echo "::error::$1"
  exit 1
}

command -v docker >/dev/null || fail "docker is not installed here, so the compose file cannot be checked"

echo "1. the production file is valid"
env "${SETTINGS[@]}" "${PROD[@]}" config --quiet || fail "docker-compose.prod.yml is not valid"

echo "2. it refuses to start without each required setting"
for name in "${REQUIRED[@]}"; do
  blanked=()
  for setting in "${SETTINGS[@]}"; do
    if [[ $setting == "$name="* ]]; then blanked+=("$name="); else blanked+=("$setting"); fi
  done
  if output=$(env "${blanked[@]}" "${PROD[@]}" config --quiet 2>&1); then
    fail "production would start with $name empty"
  fi
  [[ $output == *"$name"* ]] || fail "the refusal for $name does not name it: $output"
done

echo "3. what the merged production configuration says"
merged=$(mktemp)
trap 'rm -f "$merged"' EXIT
# the proxy, API and dashboard are in the `app` profile, which `config` skips unless asked
env "${SETTINGS[@]}" "${PROD[@]}" --profile app config --format json >"$merged"
"$PYTHON" - "$merged" <<'PY'
import json
import sys

services = json.load(open(sys.argv[1]))["services"]
published = {name: s["ports"] for name, s in services.items() if s.get("ports")}
assert set(published) == {"proxy"}, f"these publish ports: {sorted(published)}"
assert {(p["target"], str(p["published"])) for p in published["proxy"]} == {(80, "80"), (443, "443")}

command = services["api"]["command"]
assert command[command.index("--root-path") + 1] == "/api", command
assert "--proxy-headers" in command, command

api_env, dashboard_env = services["api"]["environment"], services["dashboard"]["environment"]
assert api_env["API_KEY"] == "ci-shared-key" and api_env["API_ADMIN_KEY"] == "ci-admin-key"
assert dashboard_env["API_KEY"] == "ci-shared-key"
assert "API_ADMIN_KEY" not in dashboard_env, "the dashboard must not hold the admin key"
assert dashboard_env["DASHBOARD_ALLOW_RELOAD"] == "0"
assert api_env["POSTGRES_HOST"] == "postgres", "the API lost its database settings"

assert services["proxy"]["image"].startswith("traefik:v"), services["proxy"]["image"]
assert services["proxy"]["environment"]["DOMAIN"] == "ci.example.org"
print("   only the proxy publishes ports (80, 443); the API, dashboard and keys are as intended")
PY

echo "4. the development file alone publishes on this machine only"
dev=$(mktemp)
trap 'rm -f "$merged" "$dev"' EXIT
docker compose --profile app config --format json >"$dev"
"$PYTHON" - "$dev" <<'PY'
import json
import sys

services = json.load(open(sys.argv[1]))["services"]
for name, service in services.items():
    for port in service.get("ports", []):
        assert port.get("host_ip") == "127.0.0.1", f"{name} publishes {port}"
print("   every published port is bound to 127.0.0.1")
PY

echo "docker-compose.prod.yml checks out"
