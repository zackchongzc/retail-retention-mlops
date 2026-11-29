"""The production deployment files: what faces the internet, and what must not.

docker-compose.prod.yml and deploy/traefik/ cannot be run in the test suite (they need ports, a
domain and a certificate), so this checks what can be checked from the files: that only the proxy
publishes ports, that production refuses to start without its keys, that the proxy's allowlist and
the API agree, and that the limits and headers are there. That they behave as written was shown by
running them (see the pull request).
"""

import re

import pytest
import yaml

from src import api, config
from tests.test_scoring import stub_champions

ROOT = config.PROJECT_ROOT
PROD_TEXT = (ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
MAIN_TEXT = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
STATIC_TEXT = (ROOT / "deploy" / "traefik" / "traefik.yml").read_text(encoding="utf-8")
DYNAMIC_TEXT = (ROOT / "deploy" / "traefik" / "dynamic.yml").read_text(encoding="utf-8")

RESET = "<reset>"


class _ComposeLoader(yaml.SafeLoader):
    """Reads compose's !reset and !override tags (they mean: replace, do not merge)."""


_ComposeLoader.add_constructor("!reset", lambda loader, node: RESET)
_ComposeLoader.add_constructor("!override", lambda loader, node: RESET)

PROD = yaml.load(PROD_TEXT, Loader=_ComposeLoader)["services"]
MAIN = yaml.safe_load(MAIN_TEXT)["services"]
STATIC = yaml.safe_load(STATIC_TEXT)
# the proxy fills in {{ env "NAME" }} when it reads the file; for parsing, use a host name
DYNAMIC = yaml.safe_load(re.sub(r'\{\{ env "[A-Z_]+" \}\}', "example.org", DYNAMIC_TEXT))["http"]
API_RULE = DYNAMIC["routers"]["api"]["rule"]
SITE_RULE = DYNAMIC["routers"]["site"]["rule"]

# API routes that are deliberately not reachable from outside
INTERNAL_ONLY = {"/models/reload", "/metrics"}


def allowed_by_the_proxy(path):
    """Whether the API router's rule lets this public path through."""
    terms = re.findall(r"(PathPrefix|Path)\(`([^`]+)`\)", API_RULE)
    return any(path == v if kind == "Path" else path.startswith(v) for kind, v in terms)


# ------------------------------------------------------------------ what is published


def test_only_the_proxy_publishes_ports_in_production():
    for name in ("postgres", "mlflow", "api", "dashboard"):
        assert PROD[name]["ports"] == RESET, name  # replaces the 127.0.0.1 mapping with none
    assert set(PROD["proxy"]["ports"]) == {
        "${PROXY_HTTP_PORT:-80}:80",
        "${PROXY_HTTPS_PORT:-443}:443",
    }
    assert not {"grafana", "prometheus", "airflow-apiserver"} & set(PROD)


def test_the_development_compose_file_publishes_on_this_machine_only():
    for name, service in MAIN.items():
        for port in service.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), (name, port)


# ------------------------------------------------------------- production needs its keys


@pytest.mark.parametrize("name", ["API_KEY", "API_ADMIN_KEY", "DOMAIN", "ACME_EMAIL"])
def test_production_refuses_to_start_without_these(name):
    assert re.search(r"\$\{" + name + r":\?[^}]+\}", PROD_TEXT), name  # required, with a message
    assert "${" + name + ":-" not in PROD_TEXT  # and no default that would let it start without


def test_the_api_and_dashboard_get_the_keys_and_the_dashboard_hides_reloading():
    assert set(PROD["api"]["environment"]) == {"API_KEY", "API_ADMIN_KEY"}
    assert set(PROD["dashboard"]["environment"]) == {"API_KEY", "DASHBOARD_ALLOW_RELOAD"}
    assert PROD["dashboard"]["environment"]["DASHBOARD_ALLOW_RELOAD"] == "0"


def test_the_api_runs_under_the_prefix_the_proxy_strips_and_trusts_the_proxys_headers():
    command = PROD["api"]["command"]

    assert command[command.index("--root-path") + 1] == "/api"
    assert "--proxy-headers" in command
    assert DYNAMIC["middlewares"]["api-strip-prefix"]["stripPrefix"]["prefixes"] == ["/api"]


def test_the_proxy_image_is_pinned_and_cannot_touch_the_machine():
    proxy = PROD["proxy"]

    assert re.fullmatch(r"traefik:v\d+\.\d+\.\d+", proxy["image"])
    assert "no-new-privileges:true" in proxy["security_opt"]
    assert "docker.sock" not in PROD_TEXT + STATIC_TEXT + DYNAMIC_TEXT.replace("# ", "")
    assert all(":/etc/traefik/" in v and v.endswith(":ro") for v in proxy["volumes"][:2])


def test_the_proxy_waits_for_the_api_and_the_dashboard_to_be_healthy():
    assert PROD["proxy"]["depends_on"] == {
        "api": {"condition": "service_healthy"},
        "dashboard": {"condition": "service_healthy"},
    }


def test_the_start_command_names_the_proxy_so_the_one_shot_runners_do_not_start():
    assert "up -d proxy" in PROD_TEXT
    assert "Do NOT use `--profile app up`" in PROD_TEXT


# ---------------------------------------------------------------- the proxy's own settings


def test_the_proxy_has_no_admin_page_and_no_docker_provider():
    assert STATIC["api"] == {"dashboard": False, "insecure": False}
    assert set(STATIC["providers"]) == {"file"}


def test_plain_http_is_redirected_to_https_and_certificates_are_automatic():
    web = STATIC["entryPoints"]["web"]["http"]["redirections"]["entryPoint"]

    assert web == {"to": "websecure", "scheme": "https"}
    acme = STATIC["certificatesResolvers"]["letsencrypt"]["acme"]
    assert acme["httpChallenge"]["entryPoint"] == "web"
    assert acme["storage"].startswith("/acme/")  # the volume that survives a restart
    assert "traefik-acme:/acme" in PROD["proxy"]["volumes"]


def test_the_access_log_never_records_headers_so_the_api_key_stays_out_of_it():
    assert STATIC["accessLog"]["fields"]["headers"]["defaultMode"] == "drop"


def test_the_health_check_port_is_not_published():
    assert STATIC["ping"]["entryPoint"] == "traefik"
    assert not any(str(p).endswith(":8080") for p in PROD["proxy"]["ports"])


def test_every_variable_the_routes_read_is_given_to_the_proxy():
    used = set(re.findall(r'\{\{ env "([A-Z_]+)" \}\}', DYNAMIC_TEXT))

    assert used == {"DOMAIN"}
    assert used <= set(PROD["proxy"]["environment"])


# ----------------------------------------------------------------- routes and the allowlist


def test_both_routes_use_https_and_the_api_wins_over_the_site():
    routers = DYNAMIC["routers"]

    for router in routers.values():
        assert router["entryPoints"] == ["websecure"]
        assert router["tls"]["certResolver"] == "letsencrypt"
    assert routers["api"]["priority"] > routers["site"]["priority"]
    assert "!PathPrefix(`/api`)" in SITE_RULE  # an unlisted /api path is a 404, not the dashboard


def test_every_public_api_route_is_on_the_allowlist():
    app = api.create_app(stub_champions, api_key="k", admin_key="a")
    documented = {p.replace("{customer_id}", "1") for p in app.openapi()["paths"]}
    public = (documented | set(api.OPEN_PATHS) | {"/docs/oauth2-redirect"}) - INTERNAL_ONLY

    assert public  # the API's own list of what exists
    for path in public:
        assert allowed_by_the_proxy("/api" + path), path


def test_what_is_internal_or_unknown_is_not_on_the_allowlist():
    for path in [
        "/api/metrics",
        "/api/metrics/",
        "/api/models/reload",
        "/api/models",
        "/api/anything-new",
        "/api",
        "/api/",
        "/metrics",
        "/models/reload",
        "/customers/1/score",  # without the /api prefix this is the dashboard's, not the API's
    ]:
        assert not allowed_by_the_proxy(path), path


def test_the_internal_only_routes_really_are_routes_of_the_api():
    # so the exclusions above cannot silently become dead text if a route is renamed
    app = api.create_app(stub_champions, api_key="k", admin_key="a")

    assert "/models/reload" in app.openapi()["paths"]
    assert "/metrics" in api.OPEN_PATHS


# ------------------------------------------------------------------- limits and headers


def test_the_api_is_rate_limited_harder_than_the_site():
    api_limit = DYNAMIC["middlewares"]["api-limit"]["rateLimit"]
    site_limit = DYNAMIC["middlewares"]["site-limit"]["rateLimit"]

    assert api_limit["average"] > 0 and api_limit["burst"] >= api_limit["average"]
    assert site_limit["average"] > api_limit["average"]
    assert {"api-limit", "request-size", "api-strip-prefix"} <= set(
        DYNAMIC["routers"]["api"]["middlewares"]
    )
    assert "site-limit" in DYNAMIC["routers"]["site"]["middlewares"]


def test_a_request_body_to_the_api_is_capped_at_a_few_kilobytes():
    limit = DYNAMIC["middlewares"]["request-size"]["buffering"]["maxRequestBodyBytes"]

    assert 1024 <= limit <= 1024 * 1024


def test_responses_carry_the_security_headers_on_both_routes():
    headers = DYNAMIC["middlewares"]["security-headers"]["headers"]

    assert headers["stsSeconds"] >= 31536000 // 2
    assert headers["frameDeny"] is True and headers["contentTypeNosniff"] is True
    assert headers["referrerPolicy"] == "no-referrer"
    for router in DYNAMIC["routers"].values():
        assert "security-headers" in router["middlewares"]


def test_the_services_point_at_the_containers_by_their_compose_names():
    servers = {n: s["loadBalancer"]["servers"][0]["url"] for n, s in DYNAMIC["services"].items()}

    assert servers == {"api": "http://api:8000", "dashboard": "http://dashboard:8501"}
    assert "api" in MAIN and "dashboard" in MAIN


def test_the_example_env_file_explains_the_public_site_settings():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")

    for name in ("DOMAIN=", "ACME_EMAIL="):
        assert name in text, name


# --------------------------------------------------- CI checks it with the real Compose


CI = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
CHECK_SCRIPT = (ROOT / "deploy" / "check_compose.sh").read_text(encoding="utf-8")


def test_every_pull_request_runs_the_compose_check_in_the_required_quality_job():
    steps = CI["jobs"]["quality"]["steps"]
    runs = [step.get("run", "") for step in steps]

    assert "bash deploy/check_compose.sh" in runs
    assert "if" not in CI["jobs"]["quality"]  # not skipped on pull requests


def test_the_check_script_knows_every_setting_production_requires():
    in_script = set(re.search(r"REQUIRED=\(([^)]*)\)", CHECK_SCRIPT).group(1).split())
    in_compose = set(re.findall(r"\$\{([A-Z_]+):\?", PROD_TEXT))

    assert in_script == in_compose == {"API_KEY", "API_ADMIN_KEY", "DOMAIN", "ACME_EMAIL"}


def test_the_api_and_the_dashboard_each_require_the_key_on_their_own():
    # so removing one service cannot leave the other starting without a key
    for service in ("api", "dashboard"):
        assert PROD[service]["environment"]["API_KEY"].startswith("${API_KEY:?"), service
    assert PROD["api"]["environment"]["API_ADMIN_KEY"].startswith("${API_ADMIN_KEY:?")


def test_the_check_script_starts_nothing_and_fails_loudly():
    code = [line for line in CHECK_SCRIPT.splitlines() if not line.lstrip().startswith("#")]
    calls = [line for line in code if "${PROD[@]}" in line or line.startswith("docker compose")]

    assert len(calls) >= 4  # it does call Compose...
    for line in calls:  # ...but only ever to read the configuration
        assert " config" in line, line
        assert not re.search(r"\b(up|run|start|down|exec)\b", line), line
    assert "set -euo pipefail" in CHECK_SCRIPT
    assert CHECK_SCRIPT.count("fail ") >= 3
