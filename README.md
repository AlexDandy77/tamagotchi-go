# Tamagotchi Go

Team 8's project for Distributed Applications Programming (PAD), Autumn 2026.

Tamagotchi Go is a shared backend for virtual-pet apps. Players raise a pet, meet nearby players, fight turn-based battles, join guilds and take down raid monsters together. Pets from different apps live in the same multiplayer world.

**Contents:** [Team](#team) · [Testing this system](#testing-this-system-lab-extra-bug-bounty) · [Architecture](#architecture) · [Services](ARCHITECTURE.md#responsibilities) · [Communication contract](#communication-contract) · [Endpoint catalog](#endpoint-catalog) · [Contribution workflow](#contribution-workflow)

## Team

| Person | GitHub | Services | Language |
| --- | --- | --- | --- |
| Alexei | [AlexDandy77](https://github.com/AlexDandy77) | User Management, Battle | Go |
| Artur | [arturtugui](https://github.com/arturtugui) | Tamagotchi, Notification | TypeScript |
| Alexandru | [AlexandruRudoi](https://github.com/AlexandruRudoi) | Map, Monster Raid | Go |
| Nicolae | [xnikug](https://github.com/xnikug) | Guild, Package Registry | TypeScript |

Each service lives in its own private repository, linked under [`services/`](services) as a Git submodule.

## Testing this system (Lab Extra bug bounty)

Found a bug? Open an issue with the **Bug report (Lab Extra)** form of this repository. The owner fixes it in the service repository, publishes a new image and comments the version on your ticket; you retest it and close the ticket.

**Prerequisites:** Docker Desktop (Compose v2), Python 3.10+ and git. The default stack (44 containers) uses about 1.5 GiB of memory once started, so give Docker Desktop at least 4 GB; `--light` (22 containers) uses about 0.9 GiB and runs with 2 to 3 GB (see [Light profile](#light-profile)). Measured idle on an Apple Silicon Mac with Docker Desktop's VM at 3.3 GiB, where the default stack runs.

```sh
git clone https://github.com/AlexDandy77/tamagotchi-go.git
cd tamagotchi-go
python3 scripts/lab.py setup
python3 scripts/lab.py up        # or: python3 scripts/lab.py up --light
python3 scripts/lab.py down
```

On Windows, use `py` instead of `python3`. `setup` is required: it generates the passwords, the mTLS certificates and the JWT signing key into `.env` and `.secrets/`, so copying `.env.example` and running `docker compose up` alone does not work. `down` keeps the data; see [Reset](#reset) to start from nothing.

**What runs where** (all on `localhost`):

| What | Address |
| --- | --- |
| Gateway, the only API entry point | `http://localhost:8080` (`/services/{service}/...`) |
| Grafana (dashboards, Loki logs) | `http://localhost:3000` |
| Prometheus | `http://localhost:9090` |
| HAProxy stats (PostgreSQL primary) | `http://localhost:7000` |
| Analytics warehouse (PostgreSQL) | `localhost:5434` |
| Monster Raid live sockets, one per replica | `8084`, `8085`, `8086` |
| Guild chat sockets, one per replica | `8087`, `8088`, `8089` |

Grafana, Prometheus and the warehouse are absent with `--light`. Everything else stays inside the Compose network.

**Accounts:** setup seeds Alice (admin, `alice@demo.invalid`) and Bob (`bob@demo.invalid`). Both use the password stored as `SEED_PASSWORD` in `.env`. Set the same value as `seedPassword` in the Postman environment ([Postman collections](#run-locally)). To register a fresh player, call `POST /services/user-management/v1/auth/register` through Gateway with `username`, `email`, a password of at least 12 characters and `packageId` `11111111-1111-4111-8111-111111111111` (the seeded package), plus an `Idempotency-Key` header; the answer carries the session tokens.

**Modes:** the lab runs `APP_ENV=development` (12 h access tokens, localhost CORS), pushes are only logged because `FCM_MODE=mock`, and Telegram alerts are off unless `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set.

**Versions under test:** the image pins in [`compose.yaml`](compose.yaml), listed in the **Released** column of the [table above](#run-locally). `docker compose images` shows what is running; an `*_IMAGE` override in `.env` changes it. Put these versions in your report.

**Reset:** see [Reset](#reset).

### Logs for a bug report

Attach the logs of the service that misbehaved for the minutes around the failure, and the request ID of the failing call: the `X-Request-ID` response header (header names are case-insensitive). Search the logs for it.

1. **Download through the Message Broker** (admin route, as Alice). Log in, then call the broker through Gateway:

   ```bash
   TOKEN=$(curl -s -X POST http://localhost:8080/services/user-management/v1/auth/login \
     -H 'Content-Type: application/json' \
     -d '{"email":"alice@demo.invalid","password":"<SEED_PASSWORD from .env>"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["accessToken"])')
   curl -H "Authorization: Bearer $TOKEN" \
     "http://localhost:8080/services/message-broker/v1/logs?service=battle&since=2026-12-10T10:00:00Z&until=2026-12-10T10:15:00Z&limit=5000" \
     -o logs.ndjson
   ```

   Query parameters: `service` is a Compose service name (`battle`, `gateway`, `guild-2`, ...); `instanceId`, `level` (`debug`, `info`, `warning`, `error`) and `contains` (a text such as the request ID, at most 200 characters) narrow it. `since` and `until` are RFC 3339 with a time zone, at most 7 days apart; `until` defaults to now and `since` to one hour before it. A page holds at most `limit` lines (default 5000, maximum 10000) and 3 MiB. If the answer has `X-Logs-Truncated: true`, repeat the call with `since` set to its `X-Logs-Next-Since` header (add `-D headers.txt` to see the headers).

2. **Grafana Explore.** Open `http://localhost:3000`, choose **Explore**, pick the **Loki** data source and run `{service="battle"}`. Narrow it with a text filter, such as `{service="battle"} |= "<request id>"`. The labels are `service` (the Compose service name) and `container`. If Explore is not offered, sign in as `admin` with `GRAFANA_ADMIN_PASSWORD` from `.env`.

3. **Docker Compose.** Straight from the containers, without Loki:

   ```bash
   docker compose logs --no-color --since 15m battle > battle.log
   ```

Also attach the failing request and response from Postman (or a screenshot), and the UTC time of the test.

## How the game works

- **Client apps** are built by package developers. A client shows the pet, sends care actions, location updates, battle moves and chat messages, and displays what the backend returns.
- **Packages** are the registered apps. A package defines its own pet statistics (a dragon app may use hunger and happiness, a robot app energy and discipline), starter pets and care rules. The backend stores those definitions; it never runs client code.
- **The backend** is the eight services below. It validates every action and owns all persistent game data. Clients request actions; they cannot award themselves currency, XP or victories.

## Architecture

[ARCHITECTURE.md](ARCHITECTURE.md) describes containers, storage, service ownership, Gateway communication and scaling with Service Discovery (the Replicas section of [service-discovery.md](contracts/service-discovery.md)). This is one project and one Compose deployment; new services extend the existing setup.

## Run locally

Requires Docker Compose v2 and Python 3. Published images run without access to private submodules. [`compose.yaml`](compose.yaml) pins every team image to the version in the **Released** column below (for example `${BATTLE_IMAGE:-alexdandy77/pad-team-8-battle:5.0.3}`), so every clone runs the same versions. To test another build, such as a fix candidate, set its `*_IMAGE` variable in `.env` (the commented lines of `.env.example`); `docker compose images` shows what runs.

| Service | Docker Hub image | Released | REST access |
| --- | --- | --- | --- |
| Gateway | `alexdandy77/pad-team-8-gateway` | `5.0.3` | `http://localhost:8080` |
| Service Discovery | `alexdandy77/pad-team-8-service-discovery` | `5.0.0` | None; instances and Gateway call it over mTLS inside Compose |
| Message Broker | `arturtugui/pad-team-8-message-broker` | `5.0.3` | Gateway `/services/message-broker` for the admin routes (demo admins only); services call it over gRPC at `message-broker:50051` |
| User Management | `alexdandy77/pad-team-8-user-management` | `5.0.3` | Gateway `/services/user-management`; three replicas |
| Battle | `alexdandy77/pad-team-8-battle` | `5.0.3` | Gateway `/services/battle`; three replicas |
| Map | `ralex225/pad-team-8-map` | `5.0.3` | Gateway `/services/map`; three replicas |
| Monster Raid | `ralex225/pad-team-8-monster-raid` | `5.0.6` | Gateway `/services/monster-raid`; three replicas with negotiated live sockets on 8084, 8085 and 8086 |
| Guild | `xnikug/pad-team-8-guild` | `5.0.2` | Gateway `/services/guild`; three replicas with negotiated chat sockets on 8087, 8088 and 8089 |
| Package Registry | `xnikug/pad-team-8-package-registry` | `5.0.2` | Gateway `/services/package-registry`; three replicas |
| Tamagotchi | `arturtugui/pad-team-8-tamagotchi` | `5.0.4` | Gateway `/services/tamagotchi`; three replicas |
| Notification | `arturtugui/pad-team-8-notification` | `5.0.3` | Gateway `/services/notification`; three replicas |

The published deployment passes the shared live workflow through Gateway, including registration, package enrollment, starter provisioning, care rewards, notifications, guild membership, raids and a complete Battle settlement. All services use the single destination URL settings below. Notification logs its pushes by default; with `FCM_MODE=live` in `.env` and the Firebase service-account key in `.secrets/fcm/` it sends them through Firebase Cloud Messaging, and `scripts/demo_firebase.py` walks through every notification type arriving in two players' browser windows (setup at the top of that script). Pushes follow packages: a push about a pet goes to the devices registered for that pet's package, and a message to the user (friend request, guild invitation, battle request, encounter, raid start) goes to all of the user's devices. `scripts/demo_firebase.py --two-packages` puts the two players in two new packages, so each window shows its own package; `scripts/demo_packages.py` shows the same with the default `FCM_MODE=mock`, from Notification's push log, without Firebase.

```sh
python3 scripts/lab.py setup
python3 scripts/lab.py up
python3 scripts/lab.py status
python3 scripts/check_lab2.py
python3 scripts/check_lab3.py
python3 scripts/smoke_gateway.py
python3 scripts/smoke_discovery.py
python3 scripts/smoke_live.py
```

`setup` generates missing credentials and certificates. On an older `.env` it also comments out every `*_IMAGE=<team repository>:latest` line, so the pins apply, prints what it changed and keeps any other image value. `up` pulls the pinned image (or the `.env` override) of every service repository, Gateway, Service Discovery and the Message Broker before changing containers (the databases, cache and monitoring images are pulled only when they are not cached), checks that no TLS certificate expires within 30 days (it replaces the bundle and recreates the containers that use it), then provisions databases, migrates, seeds and starts the deployment. The Battle and Tamagotchi collections obtain a second starter through enrollment in another configured active package; Tamagotchi uses it to exercise changing the primary pet. Battle also selects an owned primary if capture cleared it, and each player needs at least 10 available global coins earned through raids. Combat changes pet ownership; seeding does not reset it. Failed pulls stop startup; stale cached images are not a fallback, unless you ask for it: `python3 scripts/lab.py up --offline` pulls nothing and starts from the images already cached (for a plane, a flaky network or a Docker Hub rate limit). Direct `docker compose up` also refreshes the pinned images. `down` retains all data. If `up` fails because Gateway is unhealthy, it prints which owners Gateway's `/readyz` reports as not ready.

All client REST URLs are `http://localhost:8080/services/{service}/{original-path}`. Migrated services call `message-broker:50051` over gRPC with their certificates. Unmigrated destinations retain the explicit Gateway path during the transition. Gateway verifies tokens, removes Authorization and sends a signed identity; each destination checks permissions. Only Gateway exposes REST. Guild ports 8087 to 8089 and Monster Raid ports 8084 to 8086, one per replica, are reserved for negotiated direct WebSockets; their implementations must reject direct business REST. Databases remain direct. Registration, heartbeats and Gateway's pool reads go directly to `https://service-discovery:8443`: Gateway reads its routes from Service Discovery, so this control plane cannot pass through it.

Import [one Postman environment](postman/local.postman_environment.json), set `seedPassword` locally, and import the collections you need:

- [Gateway](postman/gateway.postman_collection.json)
- [User Management](postman/user-management.postman_collection.json) and [Battle](postman/battle.postman_collection.json)
- [Guild](postman/guild.postman_collection.json) and [Package Registry](postman/package-registry.postman_collection.json), which also show the Lab 5 cache: the edited guild and the newly published package are read from the database (`X-Cache: MISS`), then from the cache (`HIT` on the same `X-Cache-Node`), and from the database again after the next change deletes the key
- [Map](postman/map.postman_collection.json) and [Monster Raid](postman/monster-raid.postman_collection.json), which also shows the Lab 5 cache: the raid read after the join is a `MISS`, the next one a `HIT` on the same `X-Cache-Node`
- [Tamagotchi](postman/tamagotchi.postman_collection.json) and [Notification](postman/notification.postman_collection.json), which also show the Lab 5 cache: the primary pet and the inbox are read again from the cache (`HIT` on the same `X-Cache-Node`)
- [Message Broker](postman/message-broker.postman_collection.json): the admin routes, as Alice, the demo admin, including the Lab 5 sagas (`/v1/sagas` and one saga with its steps, after a battle)

Battle needs a second active package and at least 10 available global coins for Alice and Bob. Run the Package Registry collection first, which publishes a package, then have each player join a raid and land a hit before it is won. The collection checks both and says what is missing.

Gateway has independent client/service task budgets. [Socket tickets](contracts/socket-tickets.md) are enabled. Guild's chat socket and Monster Raid's live raid socket require them.

The Tamagotchi Postman collection covers player routes only. Internal routes require service mTLS and are not included in that collection; the optional [Postman mTLS port override](compose.postman.internal.yaml) can still be used for separate manual checks. These ports all reach Gateway and select different caller certificates. The override works only when `BROKER_SERVICES` names services; in the all-broker mode Gateway drops internal routes and rejects service callers.

Lab 3 runs Service Discovery and three replicas of every business service: User Management, Battle, Guild, Package Registry, Map, Monster Raid, Tamagotchi and Notification. The broker balances brokered owners by load, applies circuit breakers and returns `X-Served-By`; services call through `Router.Call`, and Gateway round-robin applies only to owners that are not brokered. `DISCOVERY_MANAGED_SERVICES` lists all eight owners: an empty healthy pool returns `503`, without static DNS fallback.

Discovery polls `/status` and reports critical load, unhealthy/ejected instances, expired leases and recovery. Configure `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` only in local `.env` for real developer messages; otherwise alerts are log-only. The alert settings are in the [Service Discovery contract](contracts/service-discovery.md). A replaced certificate bundle reaches the containers at the next `up`, which recreates them; database volumes remain intact.

`check_lab3.py` audits registration and replicas. `smoke_discovery.py` checks all eight pools, balancing, raid and guild chat sockets on every replica, and a chat message between members connected to different Guild replicas. Optional `--disruptive`, `--all-replicas-down user-management` and `--restart-discovery` demonstrate removal and recovery, restoring affected containers afterwards. `smoke_replica_state.py` checks shared authentication and idempotency across User Management replicas. `smoke_live.py --leader-failover` stops the active Battle worker leader during combat, proves another replica takes over and settles the battle, then restores the stopped container. `load_discovery.py --service user-management` checks a critical-load alert followed by recovery.

The manual **Published runtime validation** workflow starts only public images, checks authentication, shared replica state, business workflows, discovery and load recovery. Its optional disruptive mode also removes replicas and restarts Discovery. Run it after the matching service releases publish; it does not need private-source access.

`check_lab2.py` checks Compose routing, task-limit settings and image policy (every team image pinned to a `MAJOR.MINOR.PATCH` tag; an `.env` override is allowed) without private source access. Passing it does not prove service implementations work: run the smoke checks against compatible releases. `REGISTRY_ADMIN_USER_IDS` is the single global admin list: User Management turns those accounts into the `admin` role (in `/v1/users/me` and the `roles` claim of their access tokens), and Package Registry and the Message Broker accept it. Local setup fills an empty list with seeded Alice's ID and preserves explicit settings. Each destination has one base URL: `REGISTRY_URL`, `TAMAGOTCHI_URL`, `USER_MANAGEMENT_URL`, `GUILD_URL` or `MONSTER_RAID_URL`. Services append public or internal endpoint paths; authentication keys come from the User Management base plus `/.well-known/jwks.json`. Owners must update their configuration readers to these names; Compose no longer supplies the old aliases. There is no bearer-forwarding or direct REST fallback.

### Frontend quick start

A browser app on a dev server (Vite, webpack, Angular CLI) needs only Gateway at `http://localhost:8080`.

1. Start the lab (`python3 scripts/lab.py setup`, then `up`). `.env.example` sets `APP_ENV=development`, which `setup` also adds to an older `.env`; set `APP_ENV=production` to turn it off. The lab's `.env` therefore runs with `APP_ENV=development` (12 h tokens, refresh reuse, localhost CORS), while the code default when `APP_ENV` is unset is `production` (900 s tokens, single-use refresh, no CORS). In development mode access tokens last 12 hours instead of 900 seconds, a refresh token may be presented twice within 30 seconds (two tabs refreshing together both stay logged in), and Gateway answers CORS for every `http://localhost:<port>` and `http://127.0.0.1:<port>` origin. In production no CORS headers are sent unless `CORS_ORIGINS` lists exact origins.
2. Either call Gateway directly from the page, or proxy through the dev server so the browser sees one origin. A Vite example:

   ```js
   // vite.config.js
   export default {
     server: { proxy: { '/api': { target: 'http://localhost:8080', changeOrigin: true, rewrite: (path) => path.replace(/^\/api/, '') } } },
   };
   ```

3. Log in, keep `accessToken`, and send it as a bearer token on every other call:

   ```js
   const login = await fetch('/api/services/user-management/v1/auth/login', {
     method: 'POST',
     headers: { 'Content-Type': 'application/json' },
     body: JSON.stringify({ email: 'alice@demo.invalid', password: '<SEED_PASSWORD from .env>' }),
   });
   const { accessToken, refreshToken } = await login.json();
   const pets = await fetch('/api/services/tamagotchi/v1/pets', { headers: { Authorization: `Bearer ${accessToken}` } });
   ```

   Mutations also need an `Idempotency-Key` header. Refresh with `POST /v1/auth/refresh` before the token expires. Gateway exposes `X-Cache`, `X-Cache-Node`, `X-Served-By` and `X-Request-Id` to scripts in development mode.

### Light profile

The default deployment runs 44 containers and needs a large VM. For a small laptop, `python3 scripts/lab.py up --light` adds [compose.light.yaml](compose.light.yaml): one replica of each business service, no monitoring (Prometheus, Loki, Alloy, Grafana) and no analytics (warehouse, ETL), and a 0.25 GB WiredTiger cache per MongoDB member. The three Patroni nodes, etcd, HAProxy, the three Valkey nodes and the three Mongo members stay, so failover and the cache ring still work.

| | Containers |
| --- | --- |
| Default (`up`) | 44: 11 data stores, Gateway, Service Discovery, Message Broker, 24 service replicas (8 services x 3), 4 monitoring, warehouse and ETL |
| Light (`up --light`) | 22: 11 data stores, Gateway, Service Discovery, Message Broker, 8 services |

Bring a stack back with `COMPOSE_PROFILES=monitoring,analytics python3 scripts/lab.py up --light`. Pass `--light` to `down` and `status` too. `check_lab2.py` to `check_lab5.py` and the graded deployment are for the default. These need the full deployment and do not apply to the light profile: `check_lab3.py`, `smoke_discovery.py`, `smoke_replica_state.py`, `smoke_live.py --leader-failover`, `demo_lab4.py` grades 4, 5 and 10, and `demo_lab5.py` grades 4, 8 and 9 (and `all`). Going back with a plain `up` starts the replicas again.

### Reset

- **Restart, keep everything:** `python3 scripts/lab.py down`, then `up`. `down` retains all data.
- **Start from nothing:** `docker compose down -v --remove-orphans`, delete `.env` and `.secrets`, then `python3 scripts/lab.py setup` and `up`. The `-v` removes the data volumes (databases, Mongo, broker queues, monitoring, warehouse).
- **Never delete only `.env`:** the generated database passwords live in both `.env` and the existing volumes, so a new `.env` against old volumes fails to log in. Delete both or neither. Deleting only `.secrets/tls` is safe: `up` regenerates the certificates and recreates the containers.

## Broker migration

Gateway authenticates players and sends migrated destinations to the Message Broker. The broker routes requests, balances by load, retries safe calls, and delivers durable topic events. See [ARCHITECTURE.md](ARCHITECTURE.md) and [the broker contract](contracts/message-broker.md).

- Broker-ready owners in this deployment: all eight, User Management, Battle, Guild, Package Registry, Map, Monster Raid, Tamagotchi and Notification. Their released `5.x.y` images are the ones this configuration starts; open PR commits are not release images.
- `BROKER_SERVICES` selects Gateway destinations; `BROKER_DESTINATIONS` selects outgoing service calls. Both default to empty, which means every owner. Every producer and consumer uses the broker's event bus, so the deployment no longer runs Kafka; `check_lab4.py` fails if a Kafka service or a `KAFKA_*` setting returns.
- Empty lists select the final all-broker mode, the default now that every owner has migrated: Gateway rejects service callers and removes internal routes. `python3 scripts/lab.py setup` upgrades `.env` files that still hold the previous full lists; custom lists are kept.
- Grafana: `http://localhost:3000`; Prometheus: `http://localhost:9090`. Alloy ships container logs to Loki. The broker's admin collection lists topics, queues, dead letters and downloads logs through Gateway.
- After startup: `python3 scripts/check_lab4.py`, then `python3 scripts/demo_lab4.py all` (or one `gradeN`, for example `grade8`). These complement service Postman collections; they do not certify unmigrated owners.

## Replication, cache, sagas and analytics (Lab 5)

Lab 5 makes the data layer survive failures and adds analytics. Releases are `5.x.y`.

User Management and Battle expose read-only warehouse views, use the shared cache, and recover database connections after failover. Battle delegates reservations and settlement to the broker saga; combat and outcomes remain in Battle. `python3 scripts/demo_lab5.py grade9` demonstrates compensation and a complete battle with worker takeover. The two service Postman collections also check cache MISS → HIT on the same shard.

| Area | What runs | Contract |
| --- | --- | --- |
| Replication | PostgreSQL as a three-node Patroni cluster with etcd. HAProxy keeps `postgres:5432` on the current primary and serves read-only `postgres-replicas:5433`. MongoDB runs a three-member replica set `rs0`. Every service database has two replicas and fails over automatically | [replication](contracts/replication.md) |
| Cache | Three independent Valkey nodes, `cache-1` to `cache-3`. Each owner caches its frequent reads and its authentication lookups (status and roles, enrollment checks) with cache-aside; refresh tokens stay database-only, sharded by a shared consistent-hash ring | [cache](contracts/cache.md) |
| Transactions | Joining a raid is a two-phase commit coordinated by Monster Raid over its own and Tamagotchi's databases (PostgreSQL prepared transactions). The battle is one long-running saga coordinated by the Message Broker, with compensation before the result and forward-only settlement after it. `GET /services/message-broker/v1/sagas` lists sagas | [transactions](contracts/transactions.md) |
| Analytics | A `warehouse` PostgreSQL database with a star schema, filled every 5 minutes by the CPR ETL job from each owner's `etl` views on the replicas. Grafana has a "Game analytics" dashboard | [data warehouse](contracts/data-warehouse.md) |

- `python3 scripts/lab.py setup` also generates `POSTGRES_REPLICATION_PASSWORD`, `CACHE_PASSWORD`, `ETL_DB_PASSWORD`, `WAREHOUSE_PASSWORD` and `WAREHOUSE_READER_PASSWORD`. `up` bootstraps the database cluster and the replica set. On the first start it copies the old single-server `postgres-data` volume into the cluster once and leaves the old volume untouched.
- Map receives the `CACHE_*` settings from Compose but caches nothing and ignores them.
- `python3 scripts/lab.py db-status` shows the database members, their roles and replication lag. `python3 scripts/lab.py etl` runs one ETL pass now.
- Local tools bind to localhost only: the HAProxy statistics page at `http://localhost:7000` and the warehouse at `localhost:5434`.
- After startup: `python3 scripts/check_lab5.py` checks the configuration. Each grade is shown live as below; a script is used only where one request at a time can't show it.

| Grade | Shown by hand | Script |
| --- | --- | --- |
| 2–3 | The diagram in [ARCHITECTURE.md](ARCHITECTURE.md) | — |
| 4 | Care actions in Postman → `lab.py etl` → the `etl` container log lists rows per view → Grafana "Game analytics" shows them | — |
| 5 | Stop the primary in Docker Desktop → a replica logs `promoted self to leader`, the HAProxy page at `localhost:7000` moves, Postman requests keep working | `demo_lab5.py grade5` measures the failover |
| 6 | The same Postman GET twice: `X-Cache: MISS`, then `HIT`, with the service log showing `cache miss, read from database`, then `cache hit` | — |
| 7 | `X-Cache-Node` names the shard; stop that node and the key moves to the next node while other keys still `HIT` | `demo_lab5.py grade7` shows only the stopped node's keys move |
| 8 | Join a raid: the Monster Raid and Tamagotchi logs show both prepares, then the commit (`join transaction committed`); joining with a reserved pet shows the abort. With `MONSTER_RAID_JOIN_PREPARED_PAUSE_SECONDS` set in `.env` (Compose passes it to Monster Raid as `JOIN_PREPARED_PAUSE_SECONDS`), stopping the Monster Raid replica mid-join leaves both transactions in `pg_prepared_xacts` until another replica's leader resolves them | `demo_lab5.py grade8` runs all three |
| 9 | `GET /services/message-broker/v1/sagas/{battleId}` after a battle (completed) and after a failed accept (compensated); broker and participant logs share the `sagaId` | `demo_lab5.py grade9` checks compensation, broker persistence and a complete battle with worker takeover |

## Communication contract

Contract version **1.8.0** (Lab 5 adds the cache, replication, saga and warehouse contracts below, and the raid join's two-phase commit; 1.8.0 itself adds the optional `recipientPackages` routing field on `battle.finished.v1`, `pet.used.v1`, `pet.captured.v1` and `raid.finished.v1`, the `expiresIn` range of 60 to 86400 seconds for `APP_ENV=development`, and the rule that a `503 TASK_LIMIT_REACHED` or `DEPENDENCY_UNAVAILABLE` from an owner is not counted by circuit breakers). All eight services implement their portions.

- [`contracts/openapi.yaml`](contracts/openapi.yaml): every HTTP path, parameter, body, response and caller restriction (OpenAPI 3.1).
- [`contracts/events.schema.json`](contracts/events.schema.json): the ten event envelopes and payloads (JSON Schema).
- [`contracts/realtime.schema.json`](contracts/realtime.schema.json): the six guild chat and three live raid WebSocket frames (JSON Schema).
- [`contracts/field-dictionary.md`](contracts/field-dictionary.md): readable definitions of every request, response, event and frame type named in the tables below.
- [`contracts/game-rules.md`](contracts/game-rules.md): the numbers and formulas behind the contract.
- [`contracts/service-discovery.md`](contracts/service-discovery.md): instance registration, status endpoints, load balancing, circuit breakers, replicas and health alerts; Service Discovery's own routes are in [`contracts/service-discovery.openapi.yaml`](contracts/service-discovery.openapi.yaml).
- [`contracts/message-broker.md`](contracts/message-broker.md) (Lab 4): our own broker that replaces Kafka and carries service-to-service requests over gRPC; its gRPC API is [`contracts/proto/broker.proto`](contracts/proto/broker.proto) and its HTTP routes are in [`contracts/message-broker.openapi.yaml`](contracts/message-broker.openapi.yaml).
- [`contracts/replication.md`](contracts/replication.md) (Lab 5): the three-node PostgreSQL cluster (Patroni, etcd, HAProxy), the three-member MongoDB replica set and automatic failover.
- [`contracts/cache.md`](contracts/cache.md) (Lab 5): cache-aside per owner, authentication-data caching and the consistent-hash ring over three Valkey nodes; test vectors in [`contracts/cache-ring-vectors.json`](contracts/cache-ring-vectors.json).
- [`contracts/transactions.md`](contracts/transactions.md) (Lab 5): the battle saga coordinated by the Message Broker, and why it replaces two-phase commit.
- [`contracts/data-warehouse.md`](contracts/data-warehouse.md) (Lab 5): the warehouse star schema, the owners' `etl` views and the incremental ETL job.

### Rules

| Item | Rule |
| --- | --- |
| Addressing | Catalog paths are relative to the owning service; clients and services prefix them with Gateway `/services/{service}`. Public paths start with `/v1`; `/internal/v1` paths are for service-to-service calls only. |
| Format | `application/json`, UTF-8, camelCase keys. Unknown fields are rejected. IDs are UUID strings; versions are positive integers; times are RFC 3339 UTC (`2026-09-09T10:00:00Z`); currency is whole units up to 2^53 - 1. |
| User authentication | `Authorization: Bearer <accessToken>`. User Management issues RS256 JWTs valid for 15 minutes (900 s), or 12 hours with `APP_ENV=development`, where a refresh token also survives a second use within 30 s so two browser tabs can refresh together; Gateway verifies them with the JWKS endpoint and forwards a signed identity; services enforce resource permissions. Guild verifies the first WebSocket frame itself. Refresh tokens are opaque, rotated on use and valid for at most 30 days. |
| Roles | `player`: any authenticated user, with ownership or membership checked per resource. `moderator/admin`: a moderator of that package or a global admin. `admin`: global admin. Clients cannot grant roles. |
| Service authentication | `internal` routes require service mTLS and the OpenAPI caller allowlist. All routes pass through Gateway with a signed original caller. A player token alone cannot call them. |
| Idempotency | Every mutation sends a UUID `Idempotency-Key`, except authentication and location updates. The same key and body replays the stored outcome; a different body returns `409`. Keys are kept for at least 24 hours; settlement and provisioning IDs permanently. |
| Concurrency | `expectedVersion` and `expectedTurn` reject stale writes with `409`. Balances, reservations and raid HP change inside database transactions. |
| Pagination | `cursor?` and `limit?` (1 to 100, default 20) return `{items, nextCursor}`. Chat history uses `afterSequence` and `hasMore`. |
| Responses | Success codes are listed per endpoint; `204` has no body, `202` means work continues and the client polls, `101` is a WebSocket upgrade. Errors: `400` malformed, `401` unauthenticated, `403` forbidden, `404` missing, `409` conflict, `422` invalid value, `429` rate or cooldown limit, `503` dependency unavailable or task capacity reached, `504` task deadline exceeded. All errors use the `Error` body. |
| Timeouts and retries | Service-to-service calls time out after 2 seconds. Every service enforces 5-second tasks and 64 concurrent tasks by default, returning `503 TASK_LIMIT_REACHED` or `504 TASK_TIMEOUT`; health/readiness are exempt. All services implement these limits. After a timeout on a mutation, retry with the same key and read the state; never assume it failed. |
| Evolution | Optional fields may be added compatibly. Breaking HTTP changes get `/v2`; breaking events get a new type suffix. |

Example: `POST /v1/pets/{petId}/care` with a bearer token and an `Idempotency-Key`:

```json
{"actionId":"feed","expectedVersion":3}
```

A stale version returns `409`:

```json
{
  "error": {
    "code": "VERSION_CONFLICT",
    "message": "Refresh the pet before performing another action.",
    "requestId": "00000000-0000-4000-8000-000000000001",
    "details": [{"field":"expectedVersion","reason":"Current version is 4."}]
  }
}
```

### Data ownership and consistency

| Owner | Authoritative data | Reads from others |
| --- | --- | --- |
| User Management | accounts, sessions, friends and enemies, enrollments, global and local currency, boosts, holds, reward ledger | package status, combat rules, raid rewards (Registry) |
| Battle | challenges, loadouts, frozen inputs, turn and HP state, outcome, settlement progress | reserved pets (Tamagotchi), rules (Registry), wallet holds (User Management) |
| Tamagotchi | pets, primary and secondary references, care progression, XP, reservations, ownership transfers | enrollment (User Management), package rules (Registry) |
| Notification | device tokens, notification records, processed-event inbox | events (Message Broker), Firebase responses |
| Map | latest location per user, encounter state | profiles and relationships (User Management) |
| Monster Raid | raid instance, participants, HP, damage, timer, reward progress | monster and schedule snapshot (Registry), eligibility (Guild), frozen pets (Tamagotchi) |
| Guild | guilds, invitations, members and roles, chat messages and sequence | identity and relationships (User Management) |
| Package Registry | packages, moderators, immutable configurations, global rules, monsters, schedules | enrollment projection (User Management, through the Message Broker) |

There are no cross-database writes or foreign keys; IDs cross the API boundary and the owner validates them. The only cross-database reader is the Lab 5 ETL job, which reads each owner's published `etl` views from a replica with a read-only role ([data warehouse](contracts/data-warehouse.md)). A service that publishes an event writes the business change and an outbox row in one transaction; a worker publishes the outbox with a stable `eventId`. Consumers store processed event IDs in an inbox before acknowledging, and compare `aggregateVersion` so an old event never overwrites a newer state. Failed messages retry with backoff and then land in a dead-letter topic.

Cross-service workflows complete eventually. The battle workflow (3 and 4) is one long-running saga coordinated by the Message Broker ([transactions](contracts/transactions.md)); the others are driven by their owner:

1. **Enrollment and starter pet.** User Management commits the enrollment and emits `user.package-registered.v1`. Registry records the projection; Tamagotchi provisions exactly one starter per user and package. Until then `GET /v1/pets` may be empty.
2. **Care rewards.** Tamagotchi stores the action and calls User Management's local-reward endpoint with the action ID. User Management enforces the daily cap; `CareResult.localRewardStatus` stays `pending` until it settles. Retrying the care request never applies the stat change twice.
3. **Starting a battle.** On accept, Battle starts the battle saga in the Message Broker. The broker reserves currency and boosts for both users in User Management, then all four pets in Tamagotchi, then tells Battle to start combat. If a step fails, the broker releases the completed holds in reverse order and Battle records the battle as `cancelled`. Held pets cannot be cared for, reassigned or used elsewhere.
4. **Finishing a battle.** Battle signals the result to the saga. From then on the broker only moves forward: User Management moves the stake, Tamagotchi applies XP and transfers the loser's primary, and Battle records `finished` and emits `battle.finished.v1`. The battle shows `settling` until then. Every step is keyed by the battle ID and retried until it succeeds; a completed reward is never repeated or reversed.
5. **Raids.** Registry dispatches a due schedule with `raidId = scheduleId`. Monster Raid pins the configuration, reserves each joining member's primary, updates HP atomically per attack, and on victory settles currency once per raid and XP once per participant. Cancellation writes a tombstone so a late start cannot run; once victory settlement begins, cancellation returns `409`.

### Game rules in short

Full values and formulas are in [`contracts/game-rules.md`](contracts/game-rules.md).

- **Types:** `flame → nature → earth → electric → water → shadow → flame`. Attacking the next type deals 1.5×, the previous type 0.75×.
- **Battle:** each player stakes 10 global coins; the winner takes them and captures the loser's primary pet. Winner pets earn 100 XP, loser pets 40, split 60/40 between primary and secondary. `level = min(100, 1 + floor(xp / 100))`. Challenges expire after 5 minutes; turns last 30 seconds; timeout or forfeit loses.
- **Care:** at most 10 XP per action, 100 XP per pet per day and 100 local currency per user and package per day. Care bonuses in battle are capped at 10%.
- **Raids:** one attack per second per member; monster weakness 1.5×, resistance 0.75×, `armored` halves damage. Every participant with damage above zero receives the configured reward on victory.
- **Map and guilds:** strangers count as nearby within 6 meters when both locations are under 120 seconds old. A guild has at most 100 members.

### Endpoint catalog

Path parameters and listed bodies are required. `cursor?` and `limit?` are optional query parameters. Named types are defined in the [field dictionary](contracts/field-dictionary.md); every route also returns the shared error responses. Behavioral details per endpoint (who may call it, what is validated, what is atomic) are in the OpenAPI descriptions.

#### User Management

| Method and path | Caller | Body / query | Success | Purpose |
| --- | --- | --- | --- | --- |
| `POST /v1/auth/register` | public | `Register` | `201` `Session` | Create an account and its first enrollment |
| `POST /v1/auth/login` | public | `Login` | `200` `Session` | Create a session |
| `POST /v1/auth/refresh` | public | `Refresh` | `200` `Session` | Rotate the refresh token |
| `POST /v1/auth/logout` | public | `Refresh` | `204` | Revoke the refresh session |
| `GET /.well-known/jwks.json` | public | — | `200` `JWKS` | Public keys for token verification |
| `GET /v1/users/me` | player | — | `200` `User` | Own private profile |
| `PATCH /v1/users/me` | player | `ProfileUpdate` | `200` `User` | Change the username |
| `GET /v1/users/{userId}` | player | — | `200` `PublicUser` | Public profile of a user |
| `PUT /v1/users/me/packages/{packageId}` | player | — | `200` `Enrollment` | Enroll in a package (idempotent; publishes an event) |
| `POST /v1/friend-requests` | player | `FriendRequestInput` | `201` `FriendRequest` | Send a friend request |
| `GET /v1/friend-requests` | player | `cursor?`, `limit?` | `200` `FriendRequestPage` | Sent and received requests |
| `PUT /v1/friend-requests/{requestId}/decision` | player | `RequestDecision` | `200` `FriendRequest` | Recipient accepts or rejects |
| `DELETE /v1/friend-requests/{requestId}` | player | — | `204` | Sender cancels a pending request |
| `DELETE /v1/friends/{userId}` | player | — | `204` | Remove a friendship |
| `GET /v1/relationships` | player | `cursor?`, `limit?` | `200` `RelationshipPage` | Friends and enemies |
| `PUT /v1/enemies/{userId}` | player | — | `200` `Relationship` | Mark an enemy (removes a friendship) |
| `DELETE /v1/enemies/{userId}` | player | — | `204` | Remove an enemy mark |
| `GET /v1/wallet` | player | — | `200` `Wallet` | Currencies and available boosts |
| `GET /internal/v1/relationships` | internal | `userId`, `otherUserId` | `200` `Relationship` | Relationship between two users |
| `GET /internal/v1/users` | internal | `id` (1–100, repeated) | `200` `PublicUserList` | Public profiles for map entries |
| `GET /internal/v1/users/{userId}/relationships` | internal | `cursor?`, `limit?` | `200` `RelationshipPage` | Relationships for map visibility |
| `GET /internal/v1/users/{userId}/packages/{packageId}` | internal | — | `200` `Enrollment` | Verify an enrollment |
| `PUT /internal/v1/battle-holds/{battleId}` | internal | `BattleHoldInput` | `200` `Hold` | Reserve both stakes and boosts |
| `DELETE /internal/v1/battle-holds/{battleId}` | internal | — | `204` | Release a battle hold |
| `PUT /internal/v1/battle-settlements/{battleId}` | internal | `BattleMoneyResult` | `200` `WalletResult` | Apply the battle currency result |
| `PUT /internal/v1/raid-settlements/{raidId}` | internal | `RaidMoneyInput` | `200` `WalletResult` | Apply raid currency rewards |
| `PUT /internal/v1/local-rewards/{operationId}` | internal | `LocalRewardInput` | `200` `LocalRewardResult` | Apply one care-action reward |

#### Battle

| Method and path | Caller | Body / query | Success | Purpose |
| --- | --- | --- | --- | --- |
| `POST /v1/battles` | player | `BattleCreate` | `201` `Battle` | Challenge another player |
| `GET /v1/battles` | player | `cursor?`, `limit?` | `200` `BattlePage` | Own battles |
| `GET /v1/battles/{battleId}` | player | — | `200` `Battle` | Battle state and settlement |
| `POST /v1/battles/{battleId}/accept` | player | `BattleAccept` | `202` `Battle` | Opponent accepts; the broker's battle saga reserves holds, then combat starts |
| `POST /v1/battles/{battleId}/decline` | player | — | `200` `Battle` | Opponent declines |
| `DELETE /v1/battles/{battleId}` | player | — | `204` | Challenger cancels before combat |
| `POST /v1/battles/{battleId}/actions` | player | `BattleAction` | `200` `Battle` | Attack or forfeit |
| `PUT /internal/v1/battle-starts/{battleId}` | internal | `PetReservation` | `200` `Battle` | Saga step: start combat with the reserved pets (caller: Message Broker) |
| `PUT /internal/v1/battle-outcomes/{battleId}` | internal | `BattleOutcomeInput` | `200` `Battle` | Saga step: record `finished` or `cancelled` (caller: Message Broker) |

#### Tamagotchi

| Method and path | Caller | Body / query | Success | Purpose |
| --- | --- | --- | --- | --- |
| `GET /v1/pets` | player | — | `200` `PetRoster` | Owned pets and current primary |
| `GET /v1/pets/{petId}` | player | — | `200` `Pet` | One owned pet |
| `PUT /v1/pets/primary` | player | `PrimaryInput` | `200` `PetRoster` | Select the primary pet |
| `POST /v1/pets/{petId}/care` | player | `CareInput` | `200` `CareResult` | Perform a care action |
| `GET /v1/care-actions/{operationId}` | player | — | `200` `CareResult` | Care action and its reward status |
| `GET /v1/pet-types` | player | — | `200` `TypeCatalog` | The six types and the advantage cycle |
| `PUT /internal/v1/starter-pets/{operationId}` | internal | `StarterInput` | `200` `Pet` | Provision a starter pet exactly once |
| `PUT /internal/v1/pet-reservations/{activityId}` | internal | `PetReserveInput` | `200` `PetReservation` | Reserve pets and return frozen combat properties |
| `DELETE /internal/v1/pet-reservations/{activityId}` | internal | — | `204` | Release reserved pets without rewards |
| `PUT /internal/v1/pet-reservations/{activityId}/prepare` | internal | `PetReserveInput` | `200` `PetReservation` | Raid join two-phase commit, phase 1: prepare the reservation and vote (Lab 5) |
| `PUT /internal/v1/pet-reservations/{activityId}/commit` | internal | — | `204` | Phase 2: commit the prepared reservation |
| `PUT /internal/v1/pet-reservations/{activityId}/abort` | internal | — | `204` | Phase 2: roll the prepared reservation back |
| `PUT /internal/v1/pet-battle-settlements/{battleId}` | internal | `PetBattleResult` | `200` `PetResult` | Apply XP and transfer the loser's primary |
| `PUT /internal/v1/pet-raid-settlements/{activityId}` | internal | `PetRaidResult` | `200` `PetResult` | Apply raid XP and release the pet |

#### Notification

| Method and path | Caller | Body / query | Success | Purpose |
| --- | --- | --- | --- | --- |
| `PUT /v1/notification-devices/{deviceId}` | player | `DeviceInput` | `200` `Device` | Register or refresh a push device |
| `DELETE /v1/notification-devices/{deviceId}` | player | — | `204` | Remove a push device |
| `GET /v1/notifications` | player | `cursor?`, `limit?` | `200` `NotificationPage` | Own notifications |
| `PUT /v1/notifications/{notificationId}/read` | player | — | `200` `Notification` | Mark a notification as read |

#### Map

| Method and path | Caller | Body / query | Success | Purpose |
| --- | --- | --- | --- | --- |
| `PUT /v1/map/location` | player | `LocationInput` | `200` `LocationResult` | Report the current location |
| `GET /v1/map/location` | player | — | `200` `LocationInput` | Read your stored location |
| `DELETE /v1/map/location` | player | — | `204` | Stop sharing your location |
| `GET /v1/map/nearby` | player | `cursor?`, `limit?` | `200` `MapEntryPage` | Friends, enemies and strangers within 6 meters |

#### Monster Raid

| Method and path | Caller | Body / query | Success | Purpose |
| --- | --- | --- | --- | --- |
| `PUT /internal/v1/raids/{raidId}` | internal | `RaidStart` | `200` `Raid` | Start the raid for a schedule (`raidId` = `scheduleId`) |
| `DELETE /internal/v1/raids/{raidId}` | internal | — | `204` | Cancel a raid, recording a tombstone |
| `GET /v1/raids` | player | `guildId`, `cursor?`, `limit?` | `200` `RaidPage` | Raids of a guild you belong to |
| `GET /v1/raids/{raidId}` | player | — | `200` `Raid` | Raid state and results |
| `POST /v1/raids/{raidId}/participants` | player | `RaidJoin` | `201` `RaidParticipant` | Join with your primary pet |
| `POST /v1/raids/{raidId}/attacks` | player | — | `200` `Raid` | One attack, one-second cooldown per member |
| `GET /v1/raids/{raidId}/live` | public | — | `101` | Live raid WebSocket; negotiate it through the Gateway |

#### Guild

| Method and path | Caller | Body / query | Success | Purpose |
| --- | --- | --- | --- | --- |
| `POST /v1/guilds` | player | `GuildInput` | `201` `Guild` | Create a guild and become its leader |
| `GET /v1/guilds` | player | `cursor?`, `limit?` | `200` `GuildPage` | Guilds you belong to |
| `GET /v1/guilds/{guildId}` | player | — | `200` `Guild` | One of your guilds |
| `PATCH /v1/guilds/{guildId}` | player | `GuildInput` | `200` `Guild` | Edit a guild (leader or officer) |
| `GET /v1/guilds/{guildId}/members` | player | `cursor?`, `limit?` | `200` `MemberPage` | Guild members |
| `POST /v1/guilds/{guildId}/invitations` | player | `FriendRequestInput` | `201` `GuildInvite` | Invite a user (leader or officer) |
| `GET /v1/guild-invitations` | player | `cursor?`, `limit?` | `200` `GuildInvitePage` | Received invitations |
| `PUT /v1/guild-invitations/{invitationId}/decision` | player | `RequestDecision` | `200` `GuildInvite` | Accept or reject an invitation |
| `DELETE /v1/guild-invitations/{invitationId}` | player | — | `204` | Revoke a pending invitation |
| `PUT /v1/guilds/{guildId}/members/{userId}/role` | player | `RoleInput` | `200` `Member` | Change a member's role (leader) |
| `PUT /v1/guilds/{guildId}/leader` | player | `LeaderInput` | `200` `Guild` | Transfer leadership |
| `DELETE /v1/guilds/{guildId}/members/{userId}` | player | — | `204` | Leave, or remove a member |
| `GET /v1/guilds/{guildId}/messages` | player | `afterSequence?`, `limit?` | `200` `ChatHistory` | Replay chat history |
| `GET /v1/guilds/{guildId}/chat` | public | — | `101` | WebSocket upgrade for guild chat |
| `GET /internal/v1/guilds/{guildId}/members/{userId}/eligibility` | internal | — | `200` `Eligibility` | Raid eligibility of a member |
| `GET /internal/v1/guilds/{guildId}/members` | internal | `cursor?`, `limit?` | `200` `MemberPage` | Members for raid announcements |

#### Package Registry

| Method and path | Caller | Body / query | Success | Purpose |
| --- | --- | --- | --- | --- |
| `POST /v1/packages` | admin | `PackageInput` | `201` `Package` | Register a participating app |
| `GET /v1/packages` | public | `cursor?`, `limit?` | `200` `PackagePage` | Active packages |
| `GET /v1/packages/{packageId}` | public | — | `200` `Package` | Package metadata |
| `PATCH /v1/packages/{packageId}` | moderator/admin | `PackageUpdate` | `200` `Package` | Update metadata or status |
| `PUT /v1/packages/{packageId}/moderators/{userId}` | admin | — | `200` `Package` | Assign a moderator |
| `DELETE /v1/packages/{packageId}/moderators/{userId}` | admin | — | `204` | Remove a moderator |
| `POST /v1/packages/{packageId}/configurations` | moderator/admin | `PackageConfigInput` | `201` `PackageConfig` | Publish an immutable configuration |
| `GET /v1/packages/{packageId}/configurations/{configVersion}` | public | — | `200` `PackageConfig` | Read a pinned configuration |
| `GET /v1/packages/{packageId}/users` | moderator/admin | `cursor?`, `limit?` | `200` `EnrollmentPage` | Users enrolled in the package |
| `GET /v1/combat-rules/{rulesVersion}` | public | — | `200` `CombatRules` | Global combat and progression rules |
| `POST /v1/monsters` | admin | `MonsterInput` | `201` `Monster` | Create a monster |
| `GET /v1/monsters` | player | `cursor?`, `limit?` | `200` `MonsterPage` | Monster definitions |
| `GET /v1/monsters/{monsterId}` | player | — | `200` `Monster` | One monster |
| `GET /internal/v1/monsters/{monsterId}/versions/{monsterVersion}` | internal | — | `200` `Monster` | Pinned monster version |
| `POST /v1/raid-schedules` | admin | `ScheduleInput` | `201` `Schedule` | Schedule a guild raid |
| `GET /v1/raid-schedules` | admin | `cursor?`, `limit?` | `200` `SchedulePage` | Raid schedules |
| `GET /v1/raid-schedules/{scheduleId}` | admin | — | `200` `Schedule` | One schedule |
| `PUT /v1/raid-schedules/{scheduleId}/status` | admin | `ScheduleStatus` | `200` `Schedule` | Activate, deactivate or cancel |
| `GET /internal/v1/raid-schedules/{scheduleId}/versions/{scheduleVersion}` | internal | — | `200` `Schedule` | Pinned schedule version |

#### Message Broker

Admin routes of the [Message Broker](contracts/message-broker.md), reached through Gateway as `/services/message-broker/...`. Its event and request APIs are gRPC ([`contracts/proto/broker.proto`](contracts/proto/broker.proto)).

| Method and path | Caller | Body / query | Success | Purpose |
| --- | --- | --- | --- | --- |
| `GET /v1/topics` | admin | — | `200` | Topics with producers, consumer groups and counters (grade 7) |
| `GET /v1/topics/{topic}/messages` | admin | `fromOffset?`, `limit?` | `200` | Stored messages of one topic |
| `GET /v1/dlq` | admin | — | `200` | Dead letter channels with counts (grade 9) |
| `GET /v1/dlq/{topic}` | admin | `cursor?`, `limit?` | `200` | Dead-lettered messages with group, attempts and reason |
| `GET /v1/queues` | admin | — | `200` | Subscriber queues with instances, scores and breakers |
| `GET /v1/logs` | admin | `service?`, `instanceId?`, `level?`, `since?`, `until?`, `contains?`, `limit?` | `200` NDJSON | Download the system's logs from Loki (grade 4) |
| `GET /v1/sagas` | admin | `type?`, `state?`, `cursor?`, `limit?` | `200` | Sagas with state and current step (Lab 5, [transactions](contracts/transactions.md)) |
| `GET /v1/sagas/{sagaId}` | admin | — | `200` | One saga with every step attempt |

### Event contract

> **Lab 4:** events travel through our own [Message Broker](contracts/message-broker.md), with the same topic names, envelopes, producers and consumer groups as before. Kafka is no longer deployed.

Each event type has its own topic named after the type. The message key is `aggregateId`: within a consumer group the broker delivers the events of one key in publish order, so events about one request, pet, battle, raid or enrollment stay in order. Every consumer group receives each event, and one replica of the group gets each delivery. Consumers acknowledge only after durable processing; delivery is at least once, so they keep their inbox or processed-events tables. Producers publish from their outbox and retry with the same `eventId`, which the broker stores only once. Topics retain events for 7 days. A delivery that fails five times, or that its consumer rejects as invalid, moves to `<topic>.dlq`. The broker accepts each topic only from its listed producer.

Every message carries the `EventEnvelope` fields (`eventId`, `type`, `schemaVersion`, `occurredAt`, `producer`, `aggregateId`, `aggregateVersion`, `correlationId`) and a typed `data` object. Consumers validate both.

| Topic | Producer | Consumer groups | Data type |
| --- | --- | --- | --- |
| `user.package-registered.v1` | user-management | package-registry, tamagotchi | `UserPackageRegisteredV1Data` |
| `friend.requested.v1` | user-management | notification | `FriendRequestedV1Data` |
| `map.encountered.v1` | map | notification | `MapEncounteredV1Data` |
| `battle.requested.v1` | battle | notification | `BattleRequestedV1Data` |
| `battle.finished.v1` | battle | notification | `BattleFinishedV1Data` |
| `pet.used.v1` | tamagotchi | notification | `PetUsedV1Data` |
| `pet.captured.v1` | tamagotchi | notification | `PetCapturedV1Data` |
| `guild.invited.v1` | guild | notification | `GuildInvitedV1Data` |
| `raid.started.v1` | monster-raid | notification | `RaidStartedV1Data` |
| `raid.finished.v1` | monster-raid | notification | `RaidFinishedV1Data` |

Notification derives recipients from the payload: the recipient of a friend or guild request, the opponent of a battle request, both players of a finished battle, both users of an encounter, the owners involved in a pet use or capture, and the member snapshot of a raid. Clients never publish events or choose recipients.

**Per-package push routing.** The payloads of `battle.finished.v1`, `pet.used.v1`, `pet.captured.v1` and `raid.finished.v1` may carry `recipientPackages`, a map from a recipient's user ID to the non-empty list of package IDs of that user's pets in the event. For a recipient with an entry, Notification pushes only to that user's devices whose `package_id` is in the list, or to all of the user's devices when none is registered for those packages (for example the winner of a captured pet from a package they never joined); for a recipient with no entry it pushes to all of the user's devices (user-level events such as friend requests, guild invitations, encounters, battle requests and raid started never carry it). A producer omits users, or the whole field, when it does not know the packages. The inbox stays one list per user, and Notification accepts the field on every topic and never rejects an event because it is present or absent.

```json
{
  "eventId": "00000000-0000-4000-8000-000000000010",
  "type": "friend.requested.v1",
  "schemaVersion": "1",
  "occurredAt": "2026-09-09T10:00:00Z",
  "producer": "user-management",
  "aggregateId": "00000000-0000-4000-8000-000000000011",
  "aggregateVersion": 1,
  "correlationId": "00000000-0000-4000-8000-000000000012",
  "data": {
    "requestId": "00000000-0000-4000-8000-000000000011",
    "senderId": "00000000-0000-4000-8000-000000000013",
    "recipientId": "00000000-0000-4000-8000-000000000014"
  }
}
```

### Guild chat WebSocket contract

Ask the Gateway for the socket with `GET /v1/realtime/guilds/{guildId}/connection`; it checks guild membership and returns Guild's direct URL, `ws://<guild-origin>/v1/guilds/{guildId}/chat`, with a single-use `ticket` when `SOCKET_TICKETS_ENABLED` is on. The upgrade returns `101` but grants nothing yet: within five seconds the client must send `ChatAuthenticate` with that ticket in `accessToken`; the server verifies the ticket for this guild, uses it up and checks guild membership, then replies with `ChatAuthenticated`. A failed check, including a used ticket or an access token in ticket mode, sends `ChatError` and closes with code `1008`. Losing membership also closes the connection. With tickets off, `accessToken` is the player's access token and its expiry closes the socket; a ticket only opens the socket, which then stays open until the player leaves or loses membership.

| Direction | Frame | Content |
| --- | --- | --- |
| client to server | `ChatAuthenticate` | `{type:"authenticate", accessToken}` with the Gateway's socket ticket, or the access token with tickets off; must be the first frame |
| server to client | `ChatAuthenticated` | `{type:"authenticated", guildId, userId, latestSequence}` |
| client to server | `ChatSend` | `{type:"message.send", requestId, content}`; content is 1 to 2,000 characters |
| server to sender | `ChatAck` | `{type:"message.ack", requestId, message}` after the message is stored |
| server to members | `ChatCreated` | `{type:"message.created", message}` |
| server to client | `ChatError` | `{type:"error", requestId or null, code, message}` |

The server assigns sender, guild, timestamp and a per-guild increasing sequence. Resending the same `requestId` with the same content replays the acknowledgement; different content returns `IDEMPOTENCY_CONFLICT`. After a reconnect, call `GET /v1/guilds/{guildId}/messages?afterSequence=<last-seen>` until `hasMore` is false. Ping and pong use WebSocket control frames, and the server pings every 30 seconds. After a server failure such as a database failover, Guild closes the socket with `1013`: reconnect, replay the history with `afterSequence`, and resend unacknowledged messages with the same `requestId`.

### Live raid WebSocket contract

Ask the Gateway for the socket with `GET /v1/realtime/raids/{raidId}/connection`; it checks that the player may read the raid and returns Monster Raid's direct URL, `ws://<monster-raid-origin>/v1/raids/{raidId}/live`, with a single-use `ticket` when `SOCKET_TICKETS_ENABLED` is on. The upgrade grants nothing yet: within five seconds the client sends `RaidAuthenticate` with that ticket in `accessToken`, and the server verifies the ticket for this raid, uses it up and checks guild membership, then sends the first `RaidState`. A failed check, including a used ticket or an access token in ticket mode, sends `RaidError` and closes with `1008`; a dependency failure closes with `1011`. With tickets off, `accessToken` is the player's access token and its expiry closes the socket with `1008`; a ticket only opens the socket, which then stays open until the raid ends.

| Direction | Frame | Content |
| --- | --- | --- |
| client to server | `RaidAuthenticate` | `{type:"raid.authenticate", accessToken}` with the Gateway's socket ticket, or the access token with tickets off; must be the first frame |
| server to client | `RaidState` | `{type:"raid.state", raidId, status, hp, maxHp, version, endsAt, participants: [{userId, damageDealt}]}` |
| server to client | `RaidError` | `{type:"raid.error", code, message}` before closing |

The server sends a new `RaidState` whenever the raid's version changes, at most once a second, and only the newest state to a slow client. Attacks stay REST calls with their idempotency keys. When the raid is won, failed or cancelled, the server sends the final state and closes with `1000`. Ping and pong use WebSocket control frames. A full connection limit answers the upgrade with `503`.

## Contribution workflow

Agents must follow [AGENTS.md](AGENTS.md) for task setup, validation, commits, PRs and releases.

### Branches and merge rules

| Branch | Purpose | How changes arrive |
| --- | --- | --- |
| `main` | Stable code and releases; the default and only protected branch | Task PR, **2 approvals** in this common repository |
| `<type>/<scope>/<description>` | One task | Branched from the latest `main`; PR into `main` |

In this common repository, `main` requires two approving reviews from other collaborators, all review conversations resolved, a passing **Validate contracts** check and a branch that is up to date with its target. A new push dismisses earlier approvals. Direct pushes, force pushes and deletion of `main` are blocked, including for administrators.

Gateway and Service Discovery require two approvals. User Management, Battle, Guild, Package Registry, Tamagotchi, Notification, Map, Monster Raid and Message Broker use the same task-branch-to-`main` flow, with **no required approving reviews** while each private repository has a single maintainer (a PR with 0 approvals). Their `main` branches still require a PR and block force pushes and deletion.

- **Rebase and merge** focused PRs to keep a linear history.
- **Squash and merge** PRs with many commits or fix-up commits; use a Conventional Commit title.
- Service workflows publish validated merges to `main` as `MAJOR.MINOR.PATCH` and `latest`, and create the matching immutable Git tag. The major version is the lab: `2` for Lab 2 releases, `3` from Lab 3, `4` for broker-ready releases and `5` for Lab 5 releases (every service is on `5.x`). Image tags identify successive releases of this project. There is no separate integration or release branch. Compose pins each service to a released version: after a fix is validated, bump that service's pin in `compose.yaml` and its **Released** column in the table above on `main`, so the two always agree. One PR may batch several bumps.

### Branch naming

`<type>/<scope>/<short-description>`, lowercase with hyphens. Scope is a service name (`user-management`, `tamagotchi`, `battle`, `notification`, `map`, `monster-raid`, `guild`, `package-registry`, `gateway`, `service-discovery`, `message-broker`) or `common` for the shared repository. The issue number goes in the PR and the closing commit, not the branch.

| Type | Example |
| --- | --- |
| `feat` | `feat/battle/challenge-flow` |
| `fix` | `fix/tamagotchi/duplicate-rewards` |
| `docs` | `docs/common/contribution-rules` |
| `test` | `test/monster-raid/attack-cooldown` |
| `ci`, `refactor`, `chore` | `ci/common/contract-validation` |

Start from an updated `main`, keep commits focused, and open the PR against `main`. To update a PR, rebase your branch onto the target and push with `--force-with-lease`; never force-push `main` or someone else's branch. Delete the branch after it merges.

### Commits and pull requests

Commit titles are single-line Conventional Commits: `type(scope): imperative summary`, with types `feat`, `fix`, `docs`, `refactor`, `test`, `ci`, `chore` and an optional service scope. Reference the issue in the commit that completes it, for example `docs: define stack and API contracts (closes #2, closes #3)`. An issue closes when the commit reaches `main`.

Every PR uses the [PR template](.github/PULL_REQUEST_TEMPLATE.md), explains what changed and why, and links the related issue when one exists. Include validation results or compatibility notes when relevant. Reviewers check the diff against the shared contract; this common repository requires fresh approvals after new pushes.

### Validation and test coverage

The [Contract validation workflow](.github/workflows/validate-contracts.yml) runs on every PR to `main` and publishes the required **Validate contracts** check. It validates the OpenAPI and JSON Schema files, checks that this README lists every route and event and that the field dictionary defines every type, validates the examples, and confirms that malformed payloads are rejected. Run it locally with:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r .github/scripts/requirements.txt
.venv/bin/python .github/scripts/check_contracts.py
```

Service code needs **80% statement coverage and 70% branch coverage per service**, in both languages, enforced by each service's CI from its first implementation PR. Go measures statements with `go test -coverprofile=coverage.out ./...` and branches with `gobco`; TypeScript measures both with Vitest's coverage report. Generated code, dependencies and fixtures are excluded; application logic is not. A percentage alone is not enough: every PR that changes behavior adds or updates tests at the level where that behavior lives.

| Level | What it covers | Tooling |
| --- | --- | --- |
| Unit | Pure domain logic: damage and HP formulas, type multipliers, XP split and levels, cooldowns and timers, validation, cursor encoding. Table-driven, one row per case. | Go `testing`; Vitest |
| Handler / integration | Each endpoint through the real router against a test database or a fake repository: success, every documented error status, authorization and ownership, idempotent replay, version conflicts. | Go `net/http/httptest`; Fastify `inject()` |
| Contract | Request and response bodies validate against `contracts/openapi.yaml`; published events against `contracts/events.schema.json`. | OpenAPI or JSON Schema validator |
| Consumer / worker | Event consumers and outbox workers: duplicate delivery, out-of-order `aggregateVersion`, poison messages to the dead-letter topic, publisher retries. | Same as above |

Edge cases to cover whenever they apply: boundary values (zero, maximum, one past the limit), empty and full pages, missing and null optional fields, unknown IDs, expired tokens, the wrong caller, the same request repeated with the same and with a changed `Idempotency-Key`, a stale `expectedVersion`, dependency timeouts and `503`, and timers that expire mid-request. Test names describe scenario and outcome (`TestAttack_RejectsSecondClickWithinCooldown`). Tests inject a clock and build fresh fixtures; they never depend on wall-clock time or execution order. Skipped tests, `.only` and placeholder assertions count as missing tests. Never claim unrun checks passed; record limitations in the PR.

### Coding standards

These apply to every service in both languages; reviewers request changes for any anti-pattern, not only for bugs.

| Use | How it applies here |
| --- | --- |
| Layers: transport, application, domain, persistence | Handlers decode, validate, call an application function and encode. Game rules live in plain functions with no HTTP or SQL, so they are unit-testable. |
| Validate at the boundary | Every body, path and query value is checked against the contract before any logic; unknown fields are rejected. |
| Repository interface per aggregate | One component talks to the service's database (PostgreSQL or MongoDB); application code depends on an interface so tests can use a fake. |
| Explicit transactions | Multi-record operations (hold, settlement, configuration publication, inbox/outbox) run in one transaction opened by the application layer. |
| Shared middleware for cross-cutting behavior | Authentication, idempotency replay and error mapping are written once and applied to every route. |
| Outbox for events | Business change and event row are written together; a worker publishes. No direct publish from a handler. |
| Timeouts on every outbound call | Go `context.Context` deadlines; TypeScript `AbortSignal.timeout()`. |
| Typed configuration from the environment | Read once at startup into a validated object; refuse to start if something is missing. |
| Structured logs with request IDs | Every line carries the request ID and the relevant user, battle or raid ID. |
| Injected clock | Anything that reads time takes a clock dependency. |

| Avoid | Why |
| --- | --- |
| God handler | A function that parses, validates, queries, computes and publishes cannot be tested without HTTP and hides the rules. |
| Business logic in SQL | Reward and damage maths in queries drifts between the Go and TypeScript services and cannot be unit tested. |
| Shared database or cross-service tables | Breaks ownership; use the owner's API. |
| Chains of blocking calls | One failing link fails the request. Use one call per dependency, pinned snapshots and events for the rest. |
| Hardcoded configuration and magic numbers | URLs, stakes, cooldowns and limits belong in configuration or named constants tied to a rules version. |
| Swallowed or generic errors | Empty `catch`, ignored `err`, `500` for everything. Map every failure to a contract error code. |
| Non-idempotent mutations | A retry after a timeout must not apply a reward twice. |
| Wall-clock time in logic | Untestable and flaky; pass a clock. |
| Unbounded queries | Every list is paginated with the contract's `limit`. |
| Blocking the event loop or leaking goroutines | Degrades every concurrent request. |
| Copy-pasted validation, auth or idempotency | Belongs in shared middleware. |
| Premature abstraction | No generic frameworks or extra layers before a second concrete use exists. |
| Trusting client-supplied outcomes | The server computes damage, rewards, XP and distances; never accept them from a request. |

### Lab Extra: handling bug reports

Offenders open issues with the **Bug report (Lab Extra)** form ([testing guide](#testing-this-system-lab-extra-bug-bounty)). Labels: `bug`, `bounty`, `needs-repro`, `fix-released`, `validated`, and `service: <name>` for each of the 11 services (`service: gateway`, `service: service-discovery`, `service: message-broker`, `service: user-management`, `service: battle`, `service: map`, `service: monster-raid`, `service: guild`, `service: package-registry`, `service: tamagotchi`, `service: notification`).

1. **Triage within a day.** Add the `service: <name>` label, add `needs-repro` if the bug cannot be reproduced yet, and assign the owner: User Management, Battle, Gateway and Service Discovery to Alexei ([AlexDandy77](https://github.com/AlexDandy77)); Tamagotchi, Notification and Message Broker to Artur ([arturtugui](https://github.com/arturtugui)); Guild and Package Registry to Nicolae ([xnikug](https://github.com/xnikug)); Map and Monster Raid to Alexandru ([AlexandruRudoi](https://github.com/AlexandruRudoi)).
2. **Fix in the owning repository.** The fix goes through the usual PR in the service repository; its merge publishes the image `X.Y.Z`.
3. **Release.** Comment the fixed version on the ticket and add `fix-released`. The offender retests with the new image, through an `.env` override or the next pin, and closes the ticket (`validated`).
4. **Pin.** After validation, bump the service's pin in `compose.yaml` and its **Released** column in the [table](#run-locally) on `main`. One PR may batch several pin bumps.

### Versioning

Releases use Semantic Versioning, tagged on `main` as `vMAJOR.MINOR.PATCH`: breaking public contract change is major, compatible feature is minor, compatible fix is patch. Tags never move. Each lab reserves its major version (`2` to `5`; see [Contribution workflow](#contribution-workflow)) and service workflows increment patch versions on validated merges; do not create competing manual release tags. The HTTP contract's `info.version` tracks the contract itself; `/v1` changes only for breaking HTTP interfaces, and event types get a new suffix for incompatible payloads. Update contract, README and examples together whenever an interface changes.

### Repository hygiene

The lab rules are explicit: pushing `.env` files, exposing API keys or committing `node_modules` lowers the whole team's grade. Every repository has a `.gitignore` covering the list below before its first code commit.

- **Never commit:** secrets of any kind (`.env` and `.env.*` except `.env.example`, API keys, JWT signing keys, TLS keys, database passwords, Firebase service-account JSON, tokens in code or fixtures); installed dependencies (`node_modules/`, `.venv/`, Go module caches, `vendor/` unless agreed); build and run outputs (`dist/`, `build/`, `bin/`, binaries, coverage, logs, local database files, Docker volumes); editor and OS files (`.idea/`, `.vscode/` except agreed shared settings, `.DS_Store`); large or regenerable artifacts.
- **Always commit:** source, tests, documentation, `.env.example` with placeholders and a comment per variable, manifests and lockfiles (`go.mod`, `go.sum`, `package.json`, `package-lock.json`), Dockerfiles, compose files and CI configuration.
- **If a secret slips in:** rotate it immediately, rewrite the history of your task branch and push with `--force-with-lease`, and say so in the PR. A secret that reached `main` needs a coordinated history rewrite by the repository owner plus a new secret; deleting the file later is not enough.

Keep changes small enough to review well, and document each contributor's work through issues, commits and PRs.

Source: *FAF.PAD21.1 Autumn 2026, PAD_LAB_0_2026.pdf*, Lab 0 requirements (pages 2 to 4) and Topic 2: Tamagotchi Go (pages 8 to 11).
