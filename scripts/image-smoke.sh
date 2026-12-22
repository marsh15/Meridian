#!/usr/bin/env bash
# Boot a built image the way a deploy does (migrate, then start) next to an
# empty Postgres, and check it serves the site, the API and the live stream.
#   ./scripts/image-smoke.sh <image>
set -euo pipefail
image="${1:?usage: image-smoke.sh <image>}"
id="meridian-smoke-$$"
db=(-e DATABASE_URL="postgresql+asyncpg://meridian:meridian@$id-db:5432/meridian" -e SETTLEMENT_MODE=inline -e REDIS_URL=)
cleanup() { docker rm -f "$id" "$id-db" >/dev/null 2>&1 || true; docker network rm "$id" >/dev/null 2>&1 || true; }
trap 'code=$?; [ $code = 0 ] || docker logs "$id" 2>&1 | tail -50 || true; cleanup; exit $code' EXIT

docker network create "$id" >/dev/null
docker run -d --name "$id-db" --network "$id" -e POSTGRES_USER=meridian -e POSTGRES_PASSWORD=meridian \
  -e POSTGRES_DB=meridian postgres:16-alpine >/dev/null
# over TCP: the image's first-run init server listens on the socket only
for _ in $(seq 60); do docker exec "$id-db" pg_isready -q -h 127.0.0.1 -U meridian && break; sleep 1; done

docker run --rm --network "$id" "${db[@]}" -w /srv/api --entrypoint .venv/bin/alembic "$image" upgrade head
docker run -d --name "$id" --network "$id" -p 127.0.0.1::3000 "${db[@]}" "$image" >/dev/null
url="http://$(docker port "$id" 3000/tcp | head -1)"
for _ in $(seq 60); do curl -fsS -o /dev/null "$url/api/health" 2>/dev/null && break; sleep 1; done

curl -fsS "$url/api/health"; echo
fail() { echo "smoke: $*" >&2; exit 1; }
case "$(curl -fsS "$url/api/markets")" in *'"markets"'*) ;; *) fail "no market list" ;; esac
case "$(curl -fsS "$url/")" in *Meridian*) ;; *) fail "no home page" ;; esac
# an open stream answers 200 at once; curl then times out by design
code="$(curl -s -m 5 -o /dev/null -w '%{http_code}' "$url/api/stream" || true)"
[ "$code" = 200 ] || fail "stream answered $code"
docker stop -t 15 "$id" >/dev/null
[ "$(docker inspect -f '{{.State.ExitCode}}' "$id")" = 0 ] || fail "did not stop cleanly"
echo "image smoke test passed"
