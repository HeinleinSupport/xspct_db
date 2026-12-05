# HTTP API Reference

All query endpoints require authentication via the configured API key header
(default: `X-Api-Key`).

## Health Endpoints

### `GET /`

Returns `200 Hello, world`. Used for liveness probes.

### `GET /ping`

Returns `200 Pong`. Lightweight health check.

---

## Metrics

### `GET /metrics`

Returns Prometheus-compatible text metrics. The endpoint is disabled by default and,
once enabled, always requires a dedicated metrics key or HTTP Basic credentials.
See [Prometheus metrics](metrics.md) for activation, authentication and example queries.

**Metrics exposed:**

| Metric | Type | Description |
|--------|------|-------------|
| `xspct_db_requests_total` | counter | All incoming requests |
| `xspct_db_requests_known_total` | counter | Requests where the user was found |
| `xspct_db_requests_unknown_total` | counter | Requests where the user was not found |
| `xspct_db_local_cache_hits_total` | counter | L1 in-process cache hits |
| `xspct_db_local_cache_misses_total` | counter | L1 in-process cache misses |
| `xspct_db_response_cache_hits_total` | counter | Response cache hits (query-json / rspamd-settings) |
| `xspct_db_response_cache_misses_total` | counter | Response cache misses |
| `xspct_db_redis_hits_total` | counter | Positive Redis cache hits |
| `xspct_db_redis_misses_total` | counter | Redis cache misses |
| `xspct_db_redis_negative_hits_total` | counter | Negative cache hits |
| `xspct_db_foreground_overloaded_total` | counter | Requests rejected because all foreground slots were busy |
| `xspct_db_requests_timeout_total` | counter | Requests that exceeded the configured timeout |
| `xspct_db_background_completed_total` | counter | Background tasks that finished successfully |
| `xspct_db_background_rejected_total` | counter | Background tasks cancelled because no background slot was free |
| `xspct_db_background_errors_total` | counter | Background tasks that raised an unhandled exception |
| `xspct_db_query_requests_total{query="…"}` | counter | Queries executed per backend |
| `xspct_db_query_duration_seconds_total{query="…"}` | counter | Accumulated query time per backend |

---

## Query Endpoints

The canonical path prefix is `/v1/`; legacy paths (`/query/v1/{user}`,
`/query-json/v1`, `/rspamd-settings/v1`) are accepted for backwards compatibility.

Both lookup options default to `false` and apply to all three endpoints:

- `xspct_db_lowercase_keys: true` lowercases ASCII letters in lookup addresses before rewriting
  and normalizes the rewritten address too. Response keys are lowercase; backend attribute values keep their case.
  When changing this option, restart the service and invalidate or let its Redis object-cache entries expire.
  Do not share the same Redis object-cache database between instances using different casing modes.
- `xspct_db_subaddress_fallback: true` tries `alice@mailexample.test` after a successful lookup
  of `alice+tag@mailexample.test` found no match, but before trying a configured domain wildcard.
  The exact address always takes precedence; backend errors are not treated as misses.
  This setting does not change whether the mail transport accepts tagged addresses.

Independent of both options, the LDAP and MySQL backends attribute a row that the database matched
in another case to the address that was queried: a search for `Alice@mailexample.test` that returns
`alice@mailexample.test` finds that user, and the primary key stays as stored. An exact match wins;
when several rows differ from the queried address in case only and none matches exactly, the query
fails with `500` instead of guessing.

### `GET /v1/query/{user}`

Look up a single user across all configured query backends.
The L1 in-process cache is consulted first, then Redis (L2) when enabled, then the backend.

**Authentication:** `X-Api-Key` header (or the configured header name)

**Path parameter:** `user` – the email address or username to look up (URL-encoded)

**Body encoding:** The response format is controlled by content negotiation (see
[Body encoding](#body-encoding) below).  Send `Accept: application/msgpack` to receive a
msgpack-encoded response.

**Response (user found):**

```json
{
  "users": {
    "alice@mailexample.test": {
      "mail": "alice@mailexample.test",
      "uid": "alice",
      "aliases": ["a.smith@mailexample.test"]
    }
  }
}
```

**Response (user not found):**

```json
{"users": {}}
```

Returns `401 Unauthorized` on bad/missing API key.
Returns `500` on backend errors.
Returns `503 Service Overloaded` when all foreground query slots are busy.
Returns `504 Request Timeout` when the per-request timeout is exceeded.

---

### `POST /v1/query-json`

Batch lookup for multiple users in a single request.
The response cache (`xspct_db_response_cache`) is consulted first when enabled; on a miss the
result is stored for subsequent identical requests.
Redis (L2) is **not** consulted or populated for batch requests.

**Authentication:** `X-Api-Key` header

**Body encoding:** Request and response bodies can be JSON or msgpack (see
[Body encoding](#body-encoding) below).
JSON and msgpack responses for the same user set are cached under separate keys.

**Request body:**

```json
{
  "users": [
    "alice@mailexample.test",
    "bob@mailexample.test"
  ]
}
```

**Response:**

```json
{
  "users": {
    "alice@mailexample.test": {
      "mail": "alice@mailexample.test",
      "uid": "alice"
    },
    "bob@mailexample.test": {}
  }
}
```

Users not found in any backend are returned with an empty dict.
Returns `400 Bad Request` when the user list exceeds `xspct_db_query_json_max_users` (default 500).
Returns `401 Unauthorized` on bad/missing API key.
Returns `500` on backend errors.
Returns `503 Service Overloaded` when all foreground query slots are busy.
Returns `504 Request Timeout` when the per-request timeout is exceeded.

---

### `POST /v1/rspamd-settings`

Returns an Rspamd settings blob for use with the Rspamd HTTP settings module.
The response cache (`xspct_db_response_cache`) is consulted first when enabled; on a miss the
result is stored for subsequent identical requests.  The cache key is built from the fields
listed in `xspct_db_response_cache.rspamd_key_fields`; `from`, `from-mime`, `user` and `rcpts` are
always part of it, because they decide which users are looked up.

**Authentication:** `X-Api-Key` header

**Body encoding:** Request and response bodies can be JSON or msgpack (see
[Body encoding](#body-encoding) below).

**Request body** (all fields optional):

```json
{
  "uid": "<rspamd-session-uid>",
  "from": "sender@mailexample.test",
  "from-mime": "sender@mailexample.test",
  "user": "sender@mailexample.test",
  "rcpts": ["recipient@mailexample.test"],
  "mta-name": "postfix",
  "mta-host": "mail.example.com",
  "ip": "203.0.113.1",
  "settings-name": "inbound",
  "settings-id": "abc123"
}
```

**Response** (`application/json`):

```json
{
  "actions": {
    "reject": 15,
    "greylist": 8,
    "add header": 13
  },
  "flags": [],
  "groups_disabled": [],
  "symbols_disabled": ["DKIM_SIGNED"],
  "symbols": ["SETTINGS_API_TEST_RESPONSE"],
  "settings_data": {
    "users": {
      "sender@mailexample.test": {
        "mail": "sender@mailexample.test",
        "uid": "sender",
        "aliases": ["s.smith@mailexample.test"]
      }
    },
    "aliases": {"s.smith@mailexample.test": "sender@mailexample.test"}
  },
  "settings_error": []
}
```

Fields with `null` values (`groups_enabled`, `symbols_enabled`) are omitted from the response (`exclude_none=True`).

`from` is the envelope sender, `from-mime` the address of the `From` header and `user` the
authenticated user; the user is looked up only when it is an address.

`settings_data` contains all users found for these addresses and the recipients
mapped by primary key, plus a reverse alias map.  It is an empty object when no users are found.
By default addresses and the keys of `users` and `aliases` keep their case. With
`xspct_db_lowercase_keys: true` the addresses of the request are lowercased before they are
looked up, and so are the keys of `users` and `aliases` (and the primary keys they refer to); that
means the ASCII letters, like Lua's `lower()` in the consumer. The entries keep their values.
`from-mime` and `user` must be strings or `null`; other types return `400`. Alias lists have no duplicates. Returns `400 Bad Request` when the request has more recipients than
`xspct_db_rspamd_max_rcpts` (default 500; 0 turns the limit off).

`settings_error` lists the failures of the backend queries. It is empty when no error was
detected. A non-empty list means that `settings_data` may be incomplete (some of the queries
failed); such a response is not stored in the response cache. When the backend failed and no user could be
answered, the endpoint returns `503 Backend Unavailable` instead. Two users that share the same
alias are reported in the list too (`settings_data aliases are ambiguous: two users share an alias`);
the alias then points to the user whose primary key sorts first (aliases from the alias fields take
precedence over the addresses that were looked up).

For each address matched by the service, the endpoint checks which exported user Lua would read.
It follows Lua's order: exact user or alias for each spelling (original, lowercase and lowercase
without `+tag`), then caseless matches, then the `@domain` alias. If Lua could read a different
user, or lowercasing would collapse two exported user keys, the endpoint returns
`503 Backend Unavailable`. It does not cache the response or fresh backend results, but existing
Redis entries may still be copied into L1. This check does not assign policies to addresses
that had no match on the service side.

Returns `400 Bad Request` for an invalid body or when the request has too many recipients.
Returns `401 Unauthorized` on bad/missing API key.
Returns `503 Backend Unavailable` when the backend queries failed and nothing could be answered.
Returns `503 Service Overloaded` when all foreground query slots are busy.
Returns `504 Request Timeout` when the per-request timeout is exceeded.

---

## Body encoding

All query endpoints support both **JSON** (default) and **msgpack** (`pip install
"xspct_db[msgpack]"`).  Content negotiation follows this precedence:

1. **`Accept` header** — if it contains `application/msgpack` or `application/x-msgpack` the
   response is msgpack-encoded.  `application/json` forces JSON.
2. **`Content-Type` mirroring** — if the `Accept` header gives no clear preference, the
   response format mirrors the request `Content-Type`.
3. **Default** — JSON.

Supported MIME types for both request and response: `application/msgpack`,
`application/x-msgpack`.

If `msgpack` is not installed and a client requests msgpack encoding, the server returns
`406 Not Acceptable`.

**Example — send and receive msgpack:**

```bash
python3 -c "
import msgpack, sys
sys.stdout.buffer.write(msgpack.packb({'users': ['alice@mailexample.test']}))
" | curl -s -X POST http://localhost:11350/v1/query-json \
     -H 'X-Api-Key: your-key' \
     -H 'Content-Type: application/msgpack' \
     --data-binary @- | python3 -c "import msgpack,sys; print(msgpack.unpackb(sys.stdin.buffer.read()))"
```

**Example — JSON request, msgpack response:**

```bash
curl -s -X POST http://localhost:11350/v1/query-json \
     -H 'X-Api-Key: your-key' \
     -H 'Content-Type: application/json' \
     -H 'Accept: application/msgpack' \
     -d '{"users": ["alice@mailexample.test"]}' | python3 -c "import msgpack,sys; print(msgpack.unpackb(sys.stdin.buffer.read()))"
```
