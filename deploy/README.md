# Putting the project on a server

A short runbook for any Linux machine that can run Docker (a cloud VM, a spare computer). Only the
proxy is reachable from the internet; the API, dashboard, MLflow and Postgres stay inside. The
settings are in `docker-compose.prod.yml` and `deploy/traefik/`.

Not yet run on a real server. What was run: the same files on a laptop with `DOMAIN=localhost`
(routing, keys, blocked paths, rate limits). A real certificate and an Arm machine are untried.

## 1. The machine

- Docker Engine with Compose v2.24 or newer (the override uses `!reset`).
- Ports 80 and 443 open, in the cloud's firewall and on the machine. Nothing else needs to be.
- SSH by key only. Give the machine a fixed public address.
- A host name that points at it, for example a free `yourname.duckdns.org`. Let's Encrypt needs it
  to resolve to the machine before the proxy starts, or the certificate is refused.

## 2. The code and the settings

```
git clone https://github.com/Zack-ai-data/retail-retention-mlops.git && cd retail-retention-mlops
cp .env.example .env
```

In `.env` set `POSTGRES_PASSWORD`, `API_KEY` (the shared key visitors use), `API_ADMIN_KEY` (yours
alone), `DOMAIN` and `ACME_EMAIL`. Generate keys with
`python3 -c "import secrets; print(secrets.token_urlsafe(24))"`. Leave the Airflow, Grafana and
alert settings empty: they are not started here. `.env` is never committed.

## 3. Load the data and train (once)

```
docker compose up -d postgres mlflow
docker compose run --rm app
```

This loads the dataset that ships in `data/`, builds the tables and trains the models (about five
minutes on a laptop). The data lives in Docker volumes, so it survives a restart.

## 4. Start the public site

```
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d proxy
```

Name `proxy`: it starts what it needs and nothing else. Do not use `--profile app up`, which also
starts the pipeline and test runners. Compose refuses to start without the four settings above.

## 5. Check it from another computer

```
curl -i https://YOUR_DOMAIN/api/health                                   # 200, status only
curl -i https://YOUR_DOMAIN/api/customers/12347/score                    # 401 without the key
curl -i -H "X-API-Key: YOUR_API_KEY" https://YOUR_DOMAIN/api/customers/12347/score   # 200
curl -i https://YOUR_DOMAIN/api/metrics                                  # 404
```

The dashboard is at `https://YOUR_DOMAIN/`, the API docs at `https://YOUR_DOMAIN/api/docs`.

## Day to day

- **After retraining**, restart the API so it loads the new champion:
  `docker compose -f docker-compose.yml -f docker-compose.prod.yml restart api`.
  The reload route is not reachable from outside on purpose.
- **Update the code:** `git pull`, then
  `docker compose -f docker-compose.yml -f docker-compose.prod.yml build app dashboard` and the
  start command above.
- **Stop it:** `docker compose -f docker-compose.yml -f docker-compose.prod.yml stop`. Never use
  `down -v`: it deletes the data volumes.
- **Logs:** `docker compose -f docker-compose.yml -f docker-compose.prod.yml logs proxy`. The proxy
  log drops headers, so the API key is not in it.

## Things to know

- The shared key is meant to be published (for example in the README) so people can try the API.
  It can read and score, nothing more, and the proxy limits how fast anyone can call it. Change it
  in `.env` and restart to rotate it.
- The limits in `deploy/traefik/dynamic.yml` are starting values, not measured ones.
- Monitoring and Airflow are never exposed. If you run them on the same machine they stay on its
  own address.
