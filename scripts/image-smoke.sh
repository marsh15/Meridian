#!/usr/bin/env bash
# Boot a built image the way a deploy does (migrate, then start) next to an
# empty Postgres, and check it serves the site, the API and the live stream.
#   ./scripts/image-smoke.sh <image>
set -euo pipefail
image="${1:?usage: image-smoke.sh <image>}"
id="meridian-smoke-$$"
db=(-e DATABASE_URL="postgresql+asyncpg://meridian:meridian@$id-db:5432/meridian" -e SETTLEMENT_MODE=inline -e REDIS_URL= -e LOG_FORMAT=json)
cleanup() { docker rm -f "$id" "$id-db" >/dev/null 2>&1 || true; docker network rm "$id" >/dev/null 2>&1 || true; }
trap 'code=$?; [ $code = 0 ] || docker logs "$id" 2>&1 | tail -50 || true; cleanup; exit $code' EXIT

docker network create "$id" >/dev/null
docker run -d --name "$id-db" --network "$id" -e POSTGRES_USER=meridian -e POSTGRES_PASSWORD=meridian \
  -e POSTGRES_DB=meridian postgres:16-alpine >/dev/null
# over TCP: the image's first-run init server listens on the socket only
for _ in $(seq 60); do docker exec "$id-db" pg_isready -q -h 127.0.0.1 -U meridian && break; sleep 1; done

docker run -d --name "$id" --network "$id" -p 127.0.0.1::3000 "${db[@]}" "$image" >/dev/null
url="http://$(docker port "$id" 3000/tcp | head -1)"
# started before its migrations, as in a first deploy: it waits, without serving
waiting() { case "$(docker logs "$id" 2>&1)" in *"waiting for migrations"*) ;; *) return 1 ;; esac; }
for _ in $(seq 60); do waiting && break; sleep 1; done
waiting || { echo "smoke: did not wait for migrations" >&2; exit 1; }
if curl -fsS -m 5 -o /dev/null "$url/api/health" 2>/dev/null; then echo "smoke: served before migrations" >&2; exit 1; fi
docker run --rm --network "$id" "${db[@]}" -w /srv/api --entrypoint .venv/bin/alembic "$image" upgrade head
for _ in $(seq 60); do curl -fsS -o /dev/null "$url/api/health" 2>/dev/null && break; sleep 1; done

curl -fsS "$url/api/health"; echo
fail() { echo "smoke: $*" >&2; exit 1; }
case "$(curl -fsS "$url/api/markets")" in *'"markets"'*) ;; *) fail "no market list" ;; esac
case "$(curl -fsS "$url/")" in *Meridian*) ;; *) fail "no home page" ;; esac
# an open stream answers 200 at once; curl then times out by design
code="$(curl -s -m 5 -o /dev/null -w '%{http_code}' "$url/api/stream" || true)"
[ "$code" = 200 ] || fail "stream answered $code"

# --- recovery ---
healthy() { for _ in $(seq 60); do curl -fsS -m 5 -o /dev/null "$url/api/health" 2>/dev/null && return; sleep 1; done; fail "$1"; }
jar="$(mktemp)"
curl -fsS -c "$jar" -o /dev/null -H 'Content-Type: application/json' "$url/api/auth/signup" \
  -d '{"email":"smoke@example.com","password":"smoke-test","displayName":"Smoke"}'
[ "$(docker logs "$id" 2>&1 | grep -c '"route": "/api/auth/signup", "status": 200')" = 1 ] || fail "no request log line"

# the database goes away and comes back: the running site must follow
docker restart -t 5 "$id-db" >/dev/null
healthy "did not recover from a database restart"

# half the site crashes: the container must not limp on, and once the
# platform starts it again the visitor is still signed in
docker exec "$id" sh -c 'for p in /proc/[0-9]*; do
  grep -qa uvicorn "$p/cmdline" 2>/dev/null && [ "${p#/proc/}" != $$ ] && kill -9 "${p#/proc/}"; done; true'
for _ in $(seq 20); do [ "$(docker inspect -f '{{.State.Running}}' "$id")" = false ] && break; sleep 1; done
[ "$(docker inspect -f '{{.State.ExitCode}}' "$id")" = 1 ] || fail "kept running without its API"
docker start "$id" >/dev/null
url="http://$(docker port "$id" 3000/tcp | head -1)" # the free port is picked again
healthy "did not come back after a crash"
case "$(curl -fsS -b "$jar" "$url/api/auth/me")" in *'"Smoke"'*) ;; *) fail "signed out by a restart" ;; esac
case "$(curl -sS "$url/api/status")" in '{"ok":true'*) ;; *) curl -sS "$url/api/status"; fail "status is failing" ;; esac
rm -f "$jar"

docker stop -t 15 "$id" >/dev/null
[ "$(docker inspect -f '{{.State.ExitCode}}' "$id")" = 0 ] || fail "did not stop cleanly"
echo "image smoke test passed"
