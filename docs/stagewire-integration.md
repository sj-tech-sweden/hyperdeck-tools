# Stagewire integration API

A small, read-mostly REST surface under `/api/integration/stagewire` that lets
Stagewire discover Blackmagic devices, read live telemetry, and manage stream
profiles. It is mounted on **both** services (HyperDeck on port 8008, Web
Presenter on port 8009), so a caller only needs one base URL.

## Authentication (required)

Set the shared secret on the service process:

```bash
export STAGEWIRE_INTEGRATION_TOKEN='a-long-random-secret'
```

Every request must send `Authorization: Bearer <that-token>`. There is no
unauthenticated fallback: with the variable unset the routes return `503`, and
a missing/incorrect token returns `401`. The comparison is constant-time. The
secret is never logged or returned by any endpoint.

Example:

```bash
curl -H "Authorization: Bearer $STAGEWIRE_INTEGRATION_TOKEN" \
  http://localhost:8008/api/integration/stagewire/state
```

## Endpoints

### `GET /discovery`

Runs the **existing** subnet scanners (HyperDeck port 9993, Web Presenter port
9977) and returns `{"devices": [...], "scanned_at": "..."}`. Each device has:

| Field | Notes |
| --- | --- |
| `id` | Stable id: `hyperdeck:<serial>` / `webpresenter:<unique-id>` when the device reports one, otherwise `hyperdeck:<ip>` / `webpresenter:<ip>`. |
| `type` | `hyperdeck` or `web_presenter`. |
| `ip`, `port` | Device address (port is the control port for its type). |
| `identifiers` | `ip` plus `serial`, `mac` and/or `unique_id` when reported. |
| `model` | From `device info` (HyperDeck) or `IDENTITY` (Web Presenter); `Unknown` if unavailable. |
| `capabilities` | Base transport features plus the model's known setting keys from `model_capability_profiles.json`. |
| `last_seen` | UTC ISO-8601 time of this scan. |

### `GET /state`

Read-only snapshot of the two daemon caches; it never contacts a device.
`{"devices": [...], "snapshot_at": "..."}`. Fields the current hardware does
not report are present as `null` rather than omitted:

- HyperDeck: `transport_state`, `connected`, `remaining_recording_seconds`,
  `disk_health`, `transfer_progress`.
- Web Presenter: `stream_status`, `streaming`, `bitrate`, `dropped_frames`.

Values are copied from an allow-list, so secrets that might be present in a
cache entry are never exposed.

### `GET /streaming-profiles`

Lists the destinations stored in `app/backend/stream_profiles.json` with a
positional `slot`, `name`, `platform`, `protocol` (`rtmp`/`srt`), primary/backup
ingest URLs, `quality`, `video_mode`, `bitrate`, `active_slot` and a `secrets`
object. The `secrets` object contains booleans (`primary_key`,
`backup_key`, `srt_passphrase`, `srt_backup_passphrase`) — **raw keys and
passphrases are never returned**.

### `PUT /streaming-profiles/{slot}`

Creates or partially updates one profile. `slot` is the zero-based index in
the file; sending `slot == len(profiles)` appends, anything larger is a `404`.
Omitted fields are preserved, so rotating a key does not require resending the
whole profile. An explicit `null` or empty string clears a field.

```bash
curl -X PUT -H "Authorization: Bearer $STAGEWIRE_INTEGRATION_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"platform":"Custom","quality":"Streaming High","primary_url":"rtmp://ingest.example/live","primary_key":"super-secret"}' \
  http://localhost:8008/api/integration/stagewire/streaming-profiles/0
```

Secrets are written to `stream_profiles.json` through the same atomic JSON
writer the Web Presenter UI uses, so the existing profile-apply engine keeps
working. The response is redacted and logs contain only the slot number.
Generic `primary_url`/`backup_url` are mapped to `srt_primary`/`srt_backup`
automatically when the profile protocol is `srt`.

### `POST /sync/labels`

Accepts `{"labels": [{"source": "...", "label": "...", "multiview": {...}}]}`
and stores it in `app/backend/stagewire_labels.json` with a timestamp. This is
a passive hand-off for Stagewire source labels / MultiView metadata: no device
is configured and no secret is involved.
