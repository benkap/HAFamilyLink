# Location tracking that knows when it is out of date

A dot on a map can be old. This feature reads Google's measurement time, checks the source device, and stops presenting expired coordinates as current.

Open **Settings → Devices & services → Google Family Link Extended → Configure**.

| Setting | Default | What it controls |
|---|---:|---|
| Enable GPS location tracking | Off | Creates the tracker, battery and location-status entities; allows location reads. |
| Automatically refresh when stale | Off | Requests a new fix when the cached measurement is too old or unusable. Requires tracking to be enabled. |
| Location check interval | 300 seconds | How often to check Google for location, independently of usage and policy polling. Range: 30–3600 seconds. |
| Maximum location age | 300 seconds | How long to trust a measurement. Range: 30–3600 seconds. |

For example, check every **60 seconds** and accept measurements younger than **180 seconds**, while leaving normal integration polling at **300 seconds**. Expiry still happens at the maximum age; it does not wait for the next poll. A shorter maximum age than the check interval intentionally leaves periods where location is unknown.

## What happens on a check

1. Read Google's cached location with `DO_NOT_REFRESH`.
2. Validate the measurement time, coordinates, accuracy and source device.
3. If it is fresh, publish it without requesting a new fix.
4. If it is stale or unusable and automatic refresh is enabled, request a fix. Use `NORMAL` for Google's freshness policy, or `FORCE` when your maximum age is stricter.
5. Read the cache every five seconds while waiting, within Google's session timeout (40 seconds observed). The entire operation is capped at 60 seconds.

Success requires a usable, fresh measurement with a timestamp **newer than the previous accepted fix** and meeting the refresh session's minimum timestamp. Five seconds of clock skew are allowed for the session boundary and future-time check. Coordinates can stay identical: a stationary phone can still provide a new measurement.

**An HTTP 200, a `REFRESHING` response, or the same timestamp returned again is not confirmation of a new measurement.** A recent fix also does not independently prove that the phone is reachable right now.

## What Home Assistant shows

| Status sensor | Meaning | Tracker coordinates |
|---|---|---|
| 🟢 `fresh` | The accepted measurement is younger than your maximum age. | Published |
| 🟡 `stale` | The last accepted measurement has expired. | Removed; tracker becomes `unknown` |
| ⚪ `no_location` | No accepted measurement yet, or Google reports no location. | Not published |
| 🔴 `invalid` | The reported measurement failed validation. | Not published |

The **Location Status** diagnostic sensor separates measurement quality from `refresh_state`: `idle`, `refreshing`, `succeeded`, or `failed`. It also reports `last_error`, `invalid_reason`, refresh attempt/success times, Google's availability/refresh/reachability codes, source device ID and the measurement timestamp.

A refresh can fail while the previous fix is still young enough to use. In that case the status is `fresh` **and** `refresh_state` is `failed`. That is intentional. The failed attempt did not verify contact with the phone.

Last accepted coordinates remain in explicitly named `last_known_*` attributes for troubleshooting. They must not be treated as the current position. Location-derived battery becomes unavailable when the fix is unusable or expired. Google chooses the source device for the child; this feature cannot force a particular phone to supply the fix.

## Failure handling, kept small

- One operation per child. Scheduled overlap is skipped; a manual request during an operation reports `refresh_in_progress`.
- No new fix before the deadline reports `no_new_fix` (or `request_timeout` if the overall limit expires).
- Known failures include missing consent, no capable device, an unreachable device, quota exhaustion, network failure and expired authentication. Missing reachability metadata does **not** mean offline.
- After a failure, pause location requests for at least five minutes. A longer HTTP `Retry-After` is respected, including for manual calls. There is no exponential retry system.
- Log once per failure episode and once when a fresh measurement recovers. Inspect the child's diagnostic sensor for details. No new mobile alert automation is installed. Authentication errors use the existing HA authentication notice.
- Unloading or reconfiguring the integration cancels location timers and outstanding requests.

## Manual refresh

`familylink.refresh_location` requires tracking to be enabled and requests `FORCE`. It returns successfully only after a newer valid measurement arrives. Invalid targets fail; they never silently expand to all children. An omitted target refreshes the children already discovered by this integration, stopping if one fails.

```yaml
# Replace this with your actual Family Link tracker entity.
action: familylink.refresh_location
data:
  entity_id: device_tracker.example_child_family_link
```

## Battery, privacy and alerts

Cached reads contact Google's server; they do not explicitly ask the phone for a fix. Active refreshes may wake the phone, use GPS/network/battery, or show a Google notification. The battery cost and notification frequency have not been measured. Start with the defaults and shorten intervals only when useful.

This uses the existing Google authentication and ordinary location endpoint. **No stream, push connection, new credential store or background browser is added.** New location errors contain safe codes, not raw response bodies, cookies, addresses or coordinates. HA already stores location history and entity attributes; treat backups and exported diagnostics as private.

For arrival/departure automations, do not count recovery from `unknown`/`unavailable` as a confirmed arrival, check `location_quality`, require an appropriate accuracy and expected source device, and do not treat repeated reads of one timestamp as multiple confirmations. Consider a dwell period or separate newer measurements before notifying. This integration provides guarded measurements; it does not guarantee school-arrival detection or change your notification automations.
