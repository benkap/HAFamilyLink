
# Google Family Link – API Analysis (consolidated)

> **Goal**: document observed endpoints, useful capabilities, **exact response structure** (particularly `timeLimit` & `appliedTimeLimits`), and provide a **robust parsing guide** + test scenarios.
> **Context**: deductions confirmed from sanitized captures (logs/dumps) and the Family Link interface. This document targets _client_ exploitation (reading), not complete reverse engineering of the proprietary protocol.

---

## ⚠️ Warning
- The API is **not public** and may change without notice.
- Formats are **proto/JSON-like** with many **positional** arrays (index-sensitive).
- The examples below are **reliable** within the observed scope, but remain subject to evolution on Google's side.

---

## 🔐 Authentication & required headers (observed)

- `Authorization: SAPISIDHASH <hash>`
- `X-Goog-AuthUser: 0`
- `X-Goog-Api-Key: <key>`
- `Content-Type: application/json+protobuf` (or `application/json protobuf` depending on tool)
- `x-goog-ext-223261916-bin: ...`
- `x-goog-ext-202964622-bin: ...`
- `x-goog-ext-198889211-bin: ...`

> These `x-goog-ext-*` vary by session / browser. Keep as-is on client side, without logging in clear text.

---

## 🧭 Endpoints (read)

| Capability / Domain | Endpoint | Query / Notes |
|---|---|---|
| **Family members** | `/kidsmanagement/v1/families/mine/members` | Returns list of family members with `userId`, `profile.displayName`, `memberSupervisionInfo.isSupervisedMember`. |
| **Restrictions** (device policies) | `/kidsmanagement/v1/people/{childId}/restrictions:listByGroups` | Returns restrictions by groups (e.g. DISALLOW_ADD_USER, DISALLOW_DEBUGGING_FEATURES, etc.). |
| **Global settings (settings menu)** | `/kidsmanagement/v1/people/settingResources` | List of settings "sections" (Play, YouTube, Chrome/Web, Search, Communication, Assistant, Gemini, App limits, Location, Devices). |
| **Location – activation screen** | `/kidsmanagement/v1/people/{childId}/location/settings` *(via settingResources path)* | Information text + explanations per device. |
| **Family member photos** | `/kidsmanagement/v1/families/mine/familyMembersPhotos` | `pageSize`, `supportedPhotoOrigins=...` (GOOGLE_PROFILE, FAMILY_MEMBERS_PHOTO, etc.). |
| **Notifications** | `/kidsmanagement/v1/people/me/notificationElements?clientCapabilities=CAPABILITY_TIMEZONE&userTimeZone=Europe/Paris` | Events (e.g. _New app installed_). |
| **Apps & usage** | `/kidsmanagement/v1/people/{childId}/appsandusage?capabilities=CAPABILITY_APP_USAGE_SESSION&capabilities=CAPABILITY_SUPERVISION_CAPABILITIES` | List of apps (package, name, icon, devices) + **appUsageSessions** with daily screen time per app. |
| **Location** | `/kidsmanagement/v1/families/mine/location/{childId}?locationRefreshMode=...&supportedConsents=SUPERVISED_LOCATION_SHARING` | Child's GPS location + **battery level** of source device. |
| **TimeLimit (scheduling)** | `/kidsmanagement/v1/people/{childId}/timeLimit?capabilities=TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME&timeLimitKey.type=SUPERVISED_DEVICES` | **Scheduling** Bedtime & Schooltime + **global switches** (ON/OFF) via "revisions". |
| **AppliedTimeLimits (applied state)** | `/kidsmanagement/v1/people/{childId}/appliedTimeLimits?capabilities=TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME` | **Daily state per device**: daily limits, active windows, allowed/consumed aggregates, **bonus overrides**. |

> Other endpoints exist without being exhaustive here (capability list not public). This doc covers those necessary for reading **bedtime/schooltime/daily-limit** & app usage/notifications/photos.

---

## 🔧 Endpoints (write/control)

| Capability / Domain | Method | Endpoint | Payload Format | Notes |
|---|---|---|---|---|
| **Block/Unblock app** | POST | `/kidsmanagement/v1/people/{childId}/apps:updateRestrictions` | `[childId, [[[packageName], [1]]]]` for block<br>`[childId, [[[packageName], []]]]` for unblock | `[1]` = block, `[]` = unblock |
| **Set per-app time limit** | POST | `/kidsmanagement/v1/people/{childId}/apps:updateRestrictions` | `[childId, [[[packageName], null, [minutes, 1]]]]` for set<br>`[childId, [[[packageName]]]]` to disable limit<br>`[childId, [[[packageName], null, null, [1]]]]` for unlimited time | `minutes` = daily limit (0 = blocked), disable = follows device limits, unlimited = ignores device limits |
| **Device lock/unlock** | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverrides:batchCreate` | `[null, childId, [[null, null, action_code, deviceId]], [1]]` | `action_code`: 1=LOCK, 4=UNLOCK |
| **Add time bonus** | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverrides:batchCreate` | `[null, childId, [[null, null, 10, deviceId, null, null, null, null, null, null, null, null, null, [[bonus_seconds, 0]]]], [1]]` | Type 10 = time bonus. Bonus **replaces** normal time (doesn't add). |
| **Set today's daily limit duration** | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverrides:batchCreate` | `[null, childId, [[null, null, 8, deviceId, null, null, null, null, null, null, null, [2, minutes, day_code]]], [1]]` | Type 8 = set daily limit duration override. **CRITICAL**: `day_code` MUST match current day (see Day Codes table below) |
| **Apply bedtime override** | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverrides:batchCreate` | `[null, childId, [[null, null, 9, null, null, null, null, null, null, null, null, null, [2, [startH, startM], [endH, endM], day_code]]], [1]]` | Type 9 = bedtime override. Format: `[status, [startHour, startMin], [endHour, endMin], day_code]`. Status 2=enabled. |
| **Set recurring bedtime window** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [[null, null, null, [[day_code, [startH, startM], [endH, endM]]]], null, null, null, []], null, [1]]` | Updates the weekly bedtime window for one day. |
| **Toggle recurring bedtime day** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [[null, null, [[day_code, state]], null], null, null, null, []], null, [1]]` | `state`: 2=ON, 1=OFF for the weekday. |
| **Set recurring daily limit minutes** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [null, [[2, null, null, [[day_code, minutes]]]]], null, [1]]` | Updates the weekly daily limit minutes for one day. |
| **Toggle recurring daily limit day** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [null, [[2, null, [[day_code, state]], null]]], null, [1]]` | `state`: 2=ON, 1=OFF for the daily limit weekday. |
| **Set recurring school time window** | N/A | N/A | N/A | Not implemented in this fork. School time schedule rows are parsed for read-only visibility, but recurring school time schedule writes were not the focus of this work and the write shape has not been verified. |
| **Apply school time today** (recommended, issue #111) | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverrides:batchCreate` | `[null, childId, [[null, null, 9, null, null, null, null, null, null, null, null, null, [action, [startH, startM], [endH, endM], null, [weekday, "579e5e01-...rule_uuid"]]]], [1]]` | Type 9 + schooltime rule reference at `[4]` (weekday 1-7, rule UUID). **action: 2=enable, 1=disable**. This is what the web app sends when the "Today" toggle is changed; it is the only call that actually locks/unlocks the device for the current day. Toggling the weekly policy alone (next row) is not enough — see issue #111. |
| **Cancel time bonus / Remove school time override** | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverride/{overrideId}?$httpMethod=DELETE` | No body | Google API convention: POST with $httpMethod=DELETE. The web app calls this before creating an opposite-action school time override (so you don't end up with stacked overrides on the same day). |
| **Apply bedtime today** (recommended, issue #113) | POST | `/kidsmanagement/v1/people/{childId}/timeLimitOverrides:batchCreate` | `[null, childId, [[null, null, 9, null, null, null, null, null, null, null, null, null, [action, [startH, startM], [endH, endM], "CAEQxx"]]], [1]]` | Type 9 + bedtime day_code at `[3]` (CAEQAQ=Mon … CAEQBw=Sun). **action: 2=enable, 1=disable**. Mirrors the "Ce soir seulement" / Tonight-only dialog in the web app. The bedtime override uses the day_code string instead of school time's `[weekday, rule_uuid]` tuple. |
| **Toggle bedtime weekly policy** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [[null, null, null, null], null, null, null, [null, [["487088e7-38b4-4f18-a5fb-4aab64ba9d2f", state]]]], null, [1]]` | UUID `487088e7-...` = bedtime policy.<br>state: 2=ON, 1=OFF. ⚠️ **Like school time, this only flips the weekly switch.** The bedtime slot already running tonight is not cancelled. The web app pairs this PUT with **Apply bedtime today** (above) when the user confirms "Apply changes to today as well?". |
| **Toggle school time weekly policy** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [[null, null, null, null], null, null, null, [null, [["579e5e01-8dfd-42f3-be6b-d77984842202", state]]]], null, [1]]` | UUID `579e5e01-...` = school time policy.<br>state: 2=ON, 1=OFF. ⚠️ **This only flips the weekly switch — it does NOT apply a change to the current day.** If today has no weekly slot, nothing happens on the child device. To actually lock/unlock today, use **Apply school time today** (above). |
| **Enable/Disable daily limit** | PUT | `/kidsmanagement/v1/people/{childId}/timeLimit:update?$httpMethod=PUT` | `[null, childId, [null, [[state, null, null, null]]], null, [1]]` | state: 2=ON, 1=OFF |

### Policy UUIDs (hardcoded)
- **Bedtime (Downtime)**: `487088e7-38b4-4f18-a5fb-4aab64ba9d2f`
- **School time (Evening limit)**: `579e5e01-8dfd-42f3-be6b-d77984842202`

### timeLimitOverrides:batchCreate action codes
- **1**: LOCK device / DISABLE school time today (when used with type 9 + schooltime rule)
- **4**: UNLOCK device
- **8**: SET daily limit duration (per device)
- **9**: SET bedtime / school time schedule (per child)
- **10**: ADD time bonus (per device)

### Bedtime daily override pattern (issue #113)

Bedtime suffers from the same desync problem school time had (#111): toggling the weekly switch alone does not always reach the child device, because the weekly slot already in progress can carry forward unchanged. The web app addresses this by always pairing the weekly PUT with a per-day override, just like school time but with a different reference encoding.

**Difference vs. school time.** The override payload references the day with the opaque `CAEQxx` day_code (Monday=`CAEQAQ`, …, Sunday=`CAEQBw`), NOT a `[weekday_int, rule_uuid]` tuple. The type code is still `9`.

**Toggle bedtime ON (web app):**
1. `PUT /people/{childId}/timeLimit:update?$httpMethod=PUT` with `[null, childId, [[null,null,null,null], null,null,null, [null, [["487088e7-…bedtime_uuid", 2]]]], null, [1]]`
2. `POST /people/{childId}/timeLimitOverrides:batchCreate` with `[null, childId, [[null,null,9, null,null,null,null,null,null,null,null,null, [2, [start_h,start_m], [end_h,end_m], "CAEQxx"]]], [1]]`

Where `[start_h, …]` and `[end_h, …]` are today's weekly bedtime hours.

**Toggle bedtime OFF (web app):** same as above but weekly state=1 and override action=1.

**Single-day toggle ("Ce soir seulement" / Tonight only dialog):** only step 2 is sent; the weekly PUT is skipped. Picking action 1 or 2 controls whether tonight is suspended or active without changing the weekly policy.

**No DELETE step (write side).** When *writing*, the client posts a new override for the day without deleting the previous one. The web app behaves the same.

**⚠️ Overrides ACCUMULATE — they are not replaced (verified live 2026-06-19).** Contrary to the earlier assumption that the server keeps only the latest override per day_code, the `GET .../timeLimit` response returns **all** historical type-9 overrides, **including several with the same day_code and conflicting actions, in non-chronological list order**. Live example for one day (`CAEQBQ`): action 2, 1, 1, 2 at increasing `item[1]` timestamps. The effective one is the **most recent by `item[1]` (epoch-ms string)** — selecting by list position reads a stale override and makes the switch ignore a fresh "Only today" toggle (the actual #113 regression found on-device).

**Reading the override back (today-effective state).** The same per-day override is echoed in the `GET .../timeLimit` response, so the bedtime switch's "is it on today?" must be read from there — **not** from the weekly revisions, which only describe the weekly policy. In the response (unwrapped `response_data[1]`), the override list lives near the end as items shaped:
```
[override_uuid, ts, 9, '', '', None,None,None, profile_id, None,None,None, [action, [startH,startM], [endH,endM], "CAEQxx"]]
```
- `item[2] == 9` marks a bedtime override; the trailing 4-element list is the payload.
- `payload = [action, [h,m], [h,m], day_code]` — `action` 2=ON / 1=OFF, `day_code` the `CAEQxx` string.
- Resolution rule: start from the weekly revision state, then **among all overrides for today's day_code, the one with the largest `item[1]` timestamp wins** (overrides accumulate — see warning above). An "Only today" OFF override therefore correctly shows the switch OFF even though no enabled window is present, which the `appliedTimeLimits` window-scan heuristic could not detect (issue #113). `async_get_time_limit` parses this and returns `bedtime_enabled_today`; the coordinator prefers it over the `appliedTimeLimits`-derived value.

### School time daily override pattern (issue #111)

**Problem.** Calling `timeLimit:update` to flip the school time weekly switch (`579e5e01-…` ↔ state 1/2) only changes the weekly policy. If the current weekday has no slot in the weekly schedule, the child device sees no change. The official Family Link web app gets around this by creating a **daily override** on top of the weekly policy whenever the user toggles "Today".

**Enable school time now (until 23:59):**
1. `POST /people/{childId}/timeLimitOverrides:batchCreate` with body:
   ```
   [null, childId,
     [[null, null, 9, null, null, null, null, null, null, null, null, null,
       [2, [now_h, now_m], [23, 59], null, [iso_weekday, "579e5e01-…rule_uuid"]]]],
     [1]]
   ```
   `action=2` enables, `iso_weekday` is 1=Monday … 7=Sunday in the child's local time.

**Disable school time now (until 23:59):**
1. (Optional cleanup) `GET /people/{childId}/timeLimit?capabilities=TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME&timeLimitKey.type=SUPERVISED_DEVICES`, scan the override list (entries with type code `9` at index `[2]` and a `[weekday, rule_uuid]` reference at `payload[4]`), and for any matching today's weekday + schooltime rule, send `POST /people/{childId}/timeLimitOverride/{uuid}?$httpMethod=DELETE`.
2. Then `POST /people/{childId}/timeLimitOverrides:batchCreate` with the same body as above but `action=1`.

This DELETE → CREATE pattern mirrors what the web app emits when unchecking the "Today" toggle and avoids leaving stacked, conflicting overrides on the same day.

### Day Codes (CAEQ* - for daily limit)
The `day_code` in the daily limit payload encodes the day of the week. **You MUST use the code corresponding to the current day** for the change to take effect immediately.

| Day | Code | ISO weekday |
|---|---|---|
| Monday | `CAEQAQ` | 1 |
| Tuesday | `CAEQAg` | 2 |
| Wednesday | `CAEQAw` | 3 |
| Thursday | `CAEQBA` | 4 |
| Friday | `CAEQBQ` | 5 |
| Saturday | `CAEQBg` | 6 |
| Sunday | `CAEQBw` | 7 |

> ⚠️ **Important**: If you send a day code that doesn't match the current day, the API will create an override for that day instead of the current day, resulting in **no visible change** to the daily limit. Always compute the day code dynamically based on the current date.

---

## 🧱 Data models — observed keys

### 1) `timeLimit` — **Scheduling** (theoretical)
- Contains **time slots** for each day + **revisions** indicating the **global ON/OFF** state of Bedtime & Schooltime.
- **Response structure**: Wrapped format `[[metadata], [real_data]]`
  - Real data is at index `[1]` of the response (call it `data`)
  - `data[0]` = **scheduling block**: `[stateFlag, [<flat list of schedule tuples>], createdMs, updatedMs, 1]`
    - ⚠️ `data[0][0]` is the **integer** global stateFlag (`2`=ON / `1`=OFF), **not** a nested list — do **not** guard on `isinstance(data[0][0], list)`.
    - `data[0][1]` is **one flat list** holding **both** Bedtime (`CAEQ*`) **and** School time (`CAMQ*`) window tuples, intermixed. Split them by the code prefix, not by position.
  - `data[1]` = **daily-limit (minutes) config**: `[[stateFlag, [6,0], [<CAEQ* minutes tuples>], createdMs, updatedMs]]`. These inner tuples carry **minutes** (`[code, day, stateFlag, minutes, …]`), **not** `CAMQ*` time windows — school time windows are **not** here (a previous implementation read `data[1][0][2]` for school time and always found nothing).
  - Last element (`data[-1]`): Revisions (exactly 4 elements: `[policyId, type_flag, state_flag, [sec, nanos]]`)
- Two families of window tuples, both inside `data[0][1]`:
  - **Bedtime**: **`CAEQ*`** entries (per day)
  - **Schooltime**: **`CAMQ*`** entries (per day)

#### 1.1. `CAEQ*` tuples (Bedtime / Downtime)
```
["CAEQAQ"|"CAEQAg"|..., day, stateFlag, [startH,startM], [endH,endM], createdEpochMs, updatedEpochMs, policyId]
```
- `day`: 1..7 (Monday..Sunday)
- `stateFlag`: **2 = ON**, **1 = OFF** (for this day)
- `start/end`: local hours (24h)
- `policyId`: internal identifier (e.g. `487088e7-...`) — useful for cross-referencing with "revisions"

#### 1.2. `CAMQ*` tuples (Schooltime)
```
["CAMQAS..."|..., day, stateFlag, [startH,startM], [endH,endM], createdEpochMs, updatedEpochMs, policyId]
```
- Same semantics as `CAEQ*`, for the **Schooltime** domain.

#### 1.3. "Revisions" block (global ON/OFF states)
At the end of response, a block of tuples indicates the global state of switches:
```
[ policyId, type, state, [sec, nanos] ]
```
- `type`: **1 = Bedtime**, **2 = Schooltime**
- `state`: **2 = ON**, **1 = OFF**
- `policyId`: corresponds to the `policyId` seen in `CAEQ*/CAMQ*` tuples

> The **very first integer** of the 1st large block **often** reflects the global Bedtime state (`2` when ON, `1` when OFF). Don't rely on it alone: use **revisions** as the source of truth.

---

### 2) `appliedTimeLimits` — **Applied state today (per device)**
- Each **device** appears in a **block**. Inside, we find:
  - **Daily limit (minutes)** as a **`CAEQBg`** tuple with a **minutes value**.
  - **Bedtime** (window) via **`CAEQBg`** tuple but **with hours `[start],[end]`** (yes, same root key, different content).
  - **Schooltime** via a **`CAMQ*`** tuple (e.g. `CAMQBi...`) with **hours** and `stateFlag`.
  - **Lock state & Bonus override** at position `[0]` of each device block
  - **Normal daily-quota remaining** at position `[19]` (milliseconds as string)
  - **Normal daily-quota consumed** at position `[20]` (milliseconds as string)
  - For the verified Galaxy captures, `[19] + [20]` exactly equalled the
    configured daily quota. These are applied-quota counters, not necessarily
    identical to calendar-day usage from the separate `appsandusage` endpoint.

#### 2.1. Daily limit (per device & per day)
```
["CAEQBg", day, stateFlag, minutes, createdEpochMs, updatedEpochMs]
```
- `stateFlag`: **2 = ON**, **1 = OFF**
- `minutes`: daily quota (e.g. `120` for 2h)
- **ON** if `stateFlag == 2` **AND** `minutes > 0`

#### 2.2. Bedtime (applied window this day, per device)
```
["CAEQBg", day, stateFlag, [startH,startM], [endH,endM], createdEpochMs, updatedEpochMs, policyId]
```
- `stateFlag`: **2 = ON**, **1 = OFF**
- Hours in the tuple. Crosses midnight if `end < start`.

#### 2.3. Schooltime (applied window this day, per device)
```
["CAMQBi...", day, stateFlag, [startH,startM], [endH,endM], createdEpochMs, updatedEpochMs, policyId]
```
- `stateFlag`: **2 = ON**, **1 = OFF**

#### 2.4. Lock state & Bonus override (position [0] of device block)
Position `[0]` of each device block contains either:
- **Lock state**: `[null, null, action_code, device_id]`
  - `action_code`: **1 = LOCKED**, **4 = UNLOCKED**
- **Bonus override**: `[override_id, timestamp, 10, device_id, ..., [[bonus_seconds]]]`
  - Type **10** indicates time bonus
  - Bonus seconds at position `[0][13][0][0]` (string format: e.g., `"1800"` for 30 minutes)
  - **IMPORTANT**: Bonus **replaces** normal daily limit time (doesn't add to it)
  - The override contains the **granted** bonus duration. No decrementing
    bonus-remaining field has been verified in `appliedTimeLimits`.
  - The integration derives an estimated remaining value from usage-counter
    deltas while preserving the granted duration separately. This is still
    **not** a proven API countdown and only advances when Google refreshes its
    counters.
  - `override_id` is a UUID used to cancel the bonus via DELETE endpoint

#### 2.5. Normal daily-quota accounting (positions [19] and [20])
- Position `[19]` contains the remaining amount against the normal daily quota
  in **milliseconds** as a **string**.
- Position `[20]` contains the consumed amount against the normal daily quota
  in **milliseconds** as a **string**.
- Example: `"3600000"` = 60 minutes = 1 hour
- Convert with `int(device_data[position]) / 60000` when sub-minute precision
  matters, or `// 60000` for the integration's integer-minute entities.
- Both counters can be `0` when the daily limit is off, even if a minute value
  still exists in a policy tuple.
- Observed invariant when the daily quota is enabled:
  `int(device_data[19]) + int(device_data[20]) == daily_limit_minutes * 60000`.

Sanitized live captures:

| Capture | Bonus | `[19]` remaining | `[20]` consumed | Sum |
| --- | ---: | ---: | ---: | ---: |
| 2026-08-12 | 60 min active | 4,751,520 ms | 648,480 ms | 5,400,000 ms |
| 2026-08-13 | none | 2,586,976 ms | 2,813,024 ms | 5,400,000 ms |

- **Outdated hypothesis:** position `[19]` may be decrementing bonus remaining.
  The active-bonus capture disproved this because `[19]` reported 79.192
  minutes while the granted bonus was 60 minutes.
- The `appsandusage` endpoint is separate and can have different refresh or
  rollover timing. Avoid labelling `[20]` as authoritative calendar-day usage.

#### 2.6. Daily limit activation rules
Daily limit is considered **active** if ALL conditions are met:
1. Tuple day matches **current day of week** (1=Monday, 7=Sunday)
2. Tuple appears at **index < 10** (active position, not historical config)
3. `stateFlag == 2` (enabled)

> **Note**: `appliedTimeLimits` may summarize several **policies** but doesn't guarantee a perfect "flatten". Rely on the **current day** and present tuples for **ON/OFF detection**.

---

## 🧭 Indexing (critical positions)

### Time window tuples (bedtime/schooltime)
```
[ key, day(1), stateFlag(2), start(3), end(4), createdMs(5), updatedMs(6), policyId(7) ]
```
- `stateFlag ∈ {1,2}`
- `start/end`: 2-tuples `[hh,mm]`

### Daily limit (minutes)
```
[ "CAEQBg", day(1), stateFlag(2), minutes(3), createdMs(4), updatedMs(5) ]
```

### Revisions (timeLimit, end of response)
```
[ policyId(0), type(1), state(2), [sec(3).0, nanos(3).1] ]
```

> In some dumps, additional fields precede/follow (null, zeros, timestamps) — **never index absolutely** on the entire line, but **locate the root key** (`"CAEQ..."`/`"CAMQ..."`) then parse **relatively**.

---

## ✅ Scenario matrix (verified)

| Scenario | Bedtime (global) | Schooltime (global) | Daily limit |
|---|---:|---:|---:|
| 1. Bedtime ON, School ON, Daily ON | `timeLimit: revisions → type=1, state=2` | `revisions → type=2, state=2` | `appliedTimeLimits: ["CAEQBg", d, 2, minutes>0]` |
| 2. Bedtime OFF, School ON, Daily ON | `revisions → type=1, state=1` | `revisions → type=2, state=2` | same (ON) |
| 3. Bedtime OFF, School OFF, Daily ON | `revisions → type=1, state=1` | `revisions → type=2, state=1` | same (ON) |
| 4. Daily OFF (per device) | (as previous) | (as previous) | `appliedTimeLimits: ["CAEQBg", d, 1, minutes]` **or** day aggregates at `0` |

> **Note**: the **scheduling** (the `CAEQ*/CAMQ*` tuples in `timeLimit`) remains **present** even if the **global switch** is OFF. It's the **global state** (revisions) that arbitrates application.

---

## 🧪 Parsing — Recommended algorithm (pseudo-code)

```python
def parse_time_limit(payload):
	# 1) Extract Bedtime (CAEQ*) and Schooltime (CAMQ*) scheduling
	bedtime = extract_schedules(payload, key_prefix="CAEQ")
	school  = extract_schedules(payload, key_prefix="CAMQ")

	# 2) Read global ON/OFF state via revisions (source of truth)
	globals = extract_revisions(payload)  # { bedtime: on/off, school: on/off }

	return {
		"bedtime_schedules": bedtime,   # [{day,start,end,policyId,stateFlag}]
		"schooltime_schedules": school, # same
		"global": globals               # {"bedtime": True/False, "schooltime": True/False}
	}

def parse_applied_time_limits(payload, today_day):
	devices = []
	for dev in iterate_devices(payload):
		daily = find_tuple(dev, key="CAEQBg", day=today_day, form="minutes")
		bed   = find_tuple(dev, key="CAEQBg", day=today_day, form="window")
		school= find_tuple(dev, key_prefix="CAMQ", day=today_day, form="window")

		devices.append({
			"device_id": extract_device_id(dev),
			"daily_limit_on": daily and daily.stateFlag == 2 and daily.minutes > 0,
			"daily_limit_minutes": daily.minutes if daily else 0,
			"bedtime_on": bed and bed.stateFlag == 2,
			"bedtime_window": bed and (bed.start, bed.end),
			"schooltime_on": school and school.stateFlag == 2,
			"schooltime_window": school and (school.start, school.end),
			"allowed_used_ms": extract_aggregates(dev)  # optional
		})
	return devices
```

**Interpretation rules**:
- `stateFlag == 2` → **ON**, `1` → **OFF** (valid for all tuple families).
- `minutes > 0` required to consider the **daily limit** active.
- **Hours** are local (Europe/Paris if user context; beware of DST).
- Windows `start > end` **cross midnight** (e.g. 20:30 → 07:30).

---

## 👨‍👩‍👧‍👦 Family Members (`families/mine/members`)

Returns the list of all family members (parents and supervised children).

### Response structure
```json
{
  "members": [
    {
      "userId": "123456789",
      "profile": {
        "displayName": "Child Name",
        "photoUrl": "https://..."
      },
      "memberSupervisionInfo": {
        "isSupervisedMember": true
      }
    }
  ]
}
```

### Key fields
- `userId`: Unique identifier for the family member (used as `childId` in other endpoints)
- `profile.displayName`: Display name
- `memberSupervisionInfo.isSupervisedMember`: Boolean indicating if this is a supervised child

---

## 📍 Location (`families/mine/location/{childId}`)

### Evidence and scope — 2026-09-08

The refresh modes, positional fields and enums below were identified in Google's [web client build 20260824.04_RC00](https://familylink.google.com/versions/20260824.04_RC00/main.dart.js). Authenticated requests in the preceding investigation verified the three supported named modes, refresh-session metadata and advancing measurement timestamps. This is observed private-API behavior, not a supported Google developer contract. The implementation is tested offline using synthetic fixtures; a powered-off phone, real quota exhaustion, and battery/notification cost were not measured.

### Request

```http
GET https://kidsmanagement-pa.clients6.google.com/kidsmanagement/v1/families/mine/location/CHILD_ID?locationRefreshMode=FORCE&supportedConsents=SUPERVISED_LOCATION_SHARING
```

Use the existing authenticated client session. Do not put real cookies, hashes, account IDs or captured family data into examples, fixtures or logs.

| Enum value | Name | Observed meaning |
|---:|---|---|
| 0 | `REFRESH_MODE_UNSPECIFIED` | Defined by the client; not used or live-tested here. |
| 1 | `DO_NOT_REFRESH` | Read cached location without explicitly requesting a device fix. |
| 2 | `NORMAL` | Request a refresh subject to Google's freshness policy. |
| 3 | `FORCE` | Request a new fix with a stricter session minimum timestamp. |

**Correction:** `REFRESH` is not a valid name and returned HTTP 400. The strings `NORMAL`, `FORCE`, and `DO_NOT_REFRESH` were accepted. This was an invalid enum name, not evidence that Google rejects all string enum values.

### Response schema

The response is a positional protobuf JSON array. The location member is at `response[1]`; indexes in the tables below are relative to that member.

| Member index | Field | Interpretation |
|---|---|---|
| `[0]` | Child ID | Must match the requested child. |
| `[1]` | Availability | Enum below. |
| `[2]` | Location | Measurement and source device; may be absent. |
| `[3]` | Refresh session | Session metadata; may be absent. |
| `[4]` | Refresh status | Enum below; not proof of a new measurement. |
| `[5]` | Reachability | Enum below; missing is unknown, not offline. |
| `[6]` | Reachability info | Additional metadata; currently unused. |

| Location index (`member[2]`) | Field | Type / notes |
|---|---|---|
| `[0]` | Coordinates | `[latitude, longitude]` |
| `[1]` | Measurement timestamp | Epoch milliseconds, commonly a numeric string. Use this to determine age. |
| `[2]` | Accuracy | Metres, commonly a numeric string; missing does not mean zero metres. |
| `[3]` | Freshness threshold | Milliseconds; `"300000"` observed. This was previously labelled unknown. |
| `[4]` | Family place | Optional `[id, name, address]` |
| `[5]` | Reverse-geocoded display name | Optional address/display text |
| `[6]` | `mudId` | Source device ID; match a device belonging to this child. |
| `[7]` | Wearable metadata | Optional; currently unused. |
| `[8]` | Battery | `[percentage, status]`; charging-status interpretation remains unconfirmed. |

| Session index (`member[3]`) | Field | Notes |
|---|---|---|
| `[0]` | Session ID | Do not log the raw identifier. |
| `[1]` | Start timestamp | Epoch milliseconds. |
| `[2]` | Minimum success timestamp | Epoch milliseconds; the target threshold for a successful refresh. |
| `[3]` | Refreshing-state timeout | Milliseconds; `40000` observed. |
| `[4]` | Any device reachable | Server metadata, not independent proof of a new fix. |
| `[5]` | Action context | Currently unused. |
| `[6]` | Device reachability | Currently unused. |

Synthetic structural example (all identifiers and coordinates invented):

```json
[
  [null, "1735689600000"],
  [
    "CHILD_ID",
    1,
    [[0.0, 0.0], "1735689300000", "25", "300000", null, null, "DEVICE_ID", null, [80, 1]],
    ["SESSION_ID", "1735689600000", "1735689600000", "40000", true, null, null],
    3,
    2
  ]
]
```

This example describes an older cached measurement while a refresh is in progress. The envelope/session time must **not** replace the measurement time.

### Status enums

| Field | Values identified in the web client |
|---|---|
| Availability | `0` unknown, `1` available, `2` no location report, `3` missing consents |
| Refresh status | `0` unknown, `1` already fresh, `2` insufficient quota, `3` refreshing, `4` no capable device |
| Reachability | `0` unknown, `1` unreachable, `2` reachable |

These are schema findings. Identifying an error enum does not mean that failure was reproduced on a real device. HTTP 401 is handled as expired authentication; HTTP 429 respects `Retry-After`. Error response bodies are never included in the new location error messages.

### Freshness and success are different questions

- In observed `NORMAL` sessions, the minimum-success timestamp was approximately session start minus Google's 300,000 ms freshness threshold. In `FORCE` sessions it matched session start.
- `NORMAL` can legitimately report `ALREADY_FRESH` even when a user's tighter maximum age rejects the fix. The integration uses `FORCE` for that stricter policy.
- A request can return HTTP 200 and the previous location while work continues. A newer timestamp with unchanged coordinates is valid; changed coordinates alone are insufficient.
- The integration checks both the configured maximum age and advancement beyond the prior accepted timestamp. It also checks the session minimum, with a five-second clock-skew tolerance. Observed phone/server skew was small; five seconds is an implementation allowance, not a Google guarantee.
- If no newer acceptable measurement arrives within the bounded wait, report failure. Preserve last-known data only as explicitly labelled diagnostics; do not renew its lifetime.
- Battery belongs to Google's returned source device. This child-scoped endpoint does not offer a verified way to force a chosen phone instead of another supervised device.

### Stream investigation: intentionally unused

The preceding investigation also verified `/families/location/stream?childIds=CHILD_ID`. It returned finite, chunked JSON containing event batches (`[[events]]`), rather than establishing a proven permanent push subscription. A stream success event could describe an old fix. It therefore did not remove the need for measurement-timestamp guards or independently establish contact with the phone.

The feature uses unary requests and bounded cached follow-ups. No stream connection, stream retry loop or stream-specific event parser is added. Stream event/error enums must not be applied to the unary response's numeric fields.

See [location feature behavior](LOCATION_TRACKING.md) and `tests/test_location.py` for the implemented policy and offline failure tests.

---

## 🧷 Apps & Usage (`appsandusage`)

### Response structure
The endpoint returns three main sections:
1. **`apps`**: List of installed applications
2. **`deviceInfo`**: List of supervised devices
3. **`appUsageSessions`**: Daily screen time per app

### Apps list
- **App list** (package, label, icon, devices). Example item:
```
[ packageName, appName, iconUrl, [], installedEpochMs, null, 0, 1, null, null, deviceCount, [deviceIds...], stateFlag ]
```
- `stateFlag` (at end): per-app status on supervision side (observed 1/2).
- `supervisionSetting.hidden`: Boolean indicating if app is blocked

### Device info
- Contains device metadata: `deviceId`, `displayInfo.friendlyName`, `displayInfo.model`, `displayInfo.lastActivityTimeMillis`
- `capabilityInfo.capabilities`: Array of device capabilities

### App usage sessions
Each session represents daily usage for one app:
```json
{
  "date": {
    "year": 2025,
    "month": 1,
    "day": 17
  },
  "usage": "1809.5s",
  "appId": {
    "androidAppPackageName": "com.example.app"
  }
}
```
- `usage`: Format `"XXX.Xs"` where XXX is seconds (can have decimals)
- Parse: `float(usage.replace("s", ""))` to get seconds
- Sum all sessions for a given date to get total daily screen time

---

## ⏱️ Per-App Time Limits (`apps:updateRestrictions`)

### Endpoint
`POST /kidsmanagement/v1/people/{childId}/apps:updateRestrictions`

### Payload Format
```
[childId, [[[packageName], null, [minutes, enabled_flag]]]]
```

### Parameters
| Position | Field | Type | Description |
|----------|-------|------|-------------|
| `[0]` | childId | string | Child's user ID |
| `[1][0][0][0]` | packageName | string | Android package name |
| `[1][0][1]` | (reserved) | null | Always null for time limits |
| `[1][0][2][0]` | minutes | int | Daily limit in minutes (0-1440) |
| `[1][0][2][1]` | enabled_flag | int | 1 = enabled, 0 = disabled |

### App Restriction States

Google Family Link supports 4 distinct states for per-app restrictions:

| State | Payload | Description |
|-------|---------|-------------|
| **Blocked** | `[childId, [[[packageName], [1]]]]` | App completely unavailable |
| **App limit off** | `[childId, [[[packageName]]]]` | App follows device daily limits |
| **Set limit** | `[childId, [[[packageName], null, [minutes, 1]]]]` | App has its own time restriction |
| **Unlimited time** | `[childId, [[[packageName], null, null, [1]]]]` | App ignores device limits entirely |

### Examples

**Set 60 minutes daily limit for TikTok:**
```json
["childId", [[["com.zhiliaoapp.musically"], null, [60, 1]]]]
```

**Set limit to 0 minutes (completely blocked for today):**
```json
["childId", [[["com.zhiliaoapp.musically"], null, [0, 1]]]]
```

**Disable app limit (app follows device limits):**
```json
["childId", [[["com.zhiliaoapp.musically"]]]]
```

**Set app to unlimited time (ignores device limits):**
```json
["childId", [[["com.zhiliaoapp.musically"], null, null, [1]]]]
```

### Response
```json
[[null, "transaction_id_or_timestamp"]]
```
Returns a transaction ID/timestamp on success.

### Notes
- This endpoint is the same as block/unblock app but with different payload structure
- Setting a limit on an app without an existing limit will create the limit
- `minutes: 0` with `enabled_flag: 1` means **0 minutes allowed** (completely blocked for today)
- To **disable** the app limit (app follows device limits), use `[childId, [[[packageName]]]]` without the time limit array
- To set **unlimited time** (app ignores device limits), use `[childId, [[[packageName], null, null, [1]]]]` — the `[1]` flag at position 3 enables unlimited mode
- The limit is **per-app, per-child** (not per-device)
- Updated limits are reflected in `sensor.<child>_apps_with_time_limits`

---

## 📣 Notifications (`notificationElements`)
- E.g. "New app installed" with **timestamp** (`["timestamp_seconds", nanos]`) and **links** to the concerned app (`/member/{childId}/app/{package}`).
- `clientCapabilities=CAPABILITY_TIMEZONE` + `userTimeZone=Europe/Paris` recommended for local timestamps.

---

## 🖼️ Family photos (`familyMembersPhotos`)
- Response: `[ personId, null, photoUrl, origin, familyId, optionalColor ]`
- `supportedPhotoOrigins=`: `GOOGLE_PROFILE`, `FAMILY_MEMBERS_PHOTO`, `DEFAULT_SILHOUETTE`, `CHILD_DEFAULT_AVATAR`, `UNKNOWN_PHOTO_ORIGIN`.

---

## ❗ Key points & client best practices

- **Don't hardcode indexes** on the entire line: _match the root key_ (`"CAEQ..."` / `"CAMQ..."`) then interpret **relatively**.
- **Tolerance to `null`/missing fields**: provide `get()`/`try` on positions.
- **Hours**: always **normalize** `[hh,mm]` (0–23 / 0–59); handle **midnight** (`end < start`).
- **Timezones & DST**: convert epoch ms → local `datetime`; prefer timezone-aware utilities.
- **Secrets**: never log auth/key headers; mask in diagnostics.
- **Rate limiting**: bounded retries (429/5xx) + backoff + jitter; 401/403 → reauth/config.
- **Bonus time behavior**: Bonus **replaces** normal daily-limit availability
  rather than adding to the displayed normal remainder. The override supplies
  the granted duration, not a verified live countdown. The integration derives
  estimated remaining time from the larger valid delta of the per-device
  position `[20]` counter and `appsandusage`, persists the per-override baseline,
  and handles counter rollover. Callers must still treat the result as an
  estimate at Google's refresh granularity.
- **Daily limit detection**: Only active if tuple day matches current weekday AND tuple index < 10 AND stateFlag == 2
- **timeLimit response**: Always unwrap from `response[1]` (real data), `response[0]` is metadata
- **Revisions identification**: Exactly 4 elements `[uuid, type_flag, state_flag, timestamp]`, filter by length to avoid confusion with schedules (7+ elements)
- **Policy UUIDs**: Hardcoded per policy type (bedtime, schooltime), same across all accounts
- **Device control**: Use action codes (1=LOCK, 4=UNLOCK) not boolean values
- **Set daily limit day code**: The CAEQ day code in `set_daily_limit` payload **MUST match the current day** (CAEQAQ=Monday...CAEQBw=Sunday). Using a hardcoded code will create an override for the wrong day!

---

## 🧪 Tests (recommended)
- **Fixtures** - Basic scenarios:
  1. Bedtime ON + School ON + Daily ON
  2. Bedtime OFF + School ON + Daily ON
  3. Bedtime OFF + School OFF + Daily ON
  4. Daily OFF (per device), with comparison between 2 devices
- **Fixtures** - Advanced scenarios:
  5. Device locked (action_code = 1)
  6. Device unlocked (action_code = 4)
  7. Time bonus active (type 10, with bonus_seconds)
  8. Time bonus + daily limit (verify bonus replaces, not adds)
  9. Daily limit tuple at index > 10 (should be ignored as historical)
  10. Daily limit tuple for different day (should be ignored)
- **Asserts** - Basic:
  - `daily_limit_on`, `daily_limit_minutes` correct per device/day.
  - `bedtime_on`, `schooltime_on` + windows `[start,end]`.
  - Mapping `revisions` (type=1/2 → state=2/1).
- **Asserts** - Advanced:
  - Lock state detection from position [0][2]
  - Bonus override parsing from position [0][13][0][0]
  - Normal daily-quota consumed counter parsing from position [20]
  - Bonus tracking: granted duration remains separate; estimated remaining is
    derived from per-device usage deltas, persisted per override, and marked
    with source/quality metadata
  - Daily limit activation: only if day==current AND index<10 AND state==2
  - timeLimit unwrapping: data at response[1]
  - Revision filtering: exactly 4 elements

---

## 📝 Quick glossary
- **CAEQ***: Bedtime or Daily family (depending on payload: minutes vs window).
- **CAMQ***: Schooltime family.
- **stateFlag**: 2=ON, 1=OFF.
- **policyId**: rule identifier (link with revisions).

---

## ❓ Known gaps / Openings
- **Exhaustive capability list**: not public; document **as you use**.
- **Complete proto schema**: not available; remain defensive on parsing side.
- **Bonus remaining**: No decrementing bonus-remaining field has been verified.
  Position `[19]` is normal daily-quota remaining, not bonus remaining. The
  integration now supplies a persisted usage-delta estimate with rollover and
  replacement handling, but its accuracy is limited by Google's chunky refresh
  cadence and the semantics of the observed counters.
- **Other override types**: Only types 1, 4, 8, 10 documented. Other types may exist.
- **Schooltime schedule updates**: Recurring weekly write support is intentionally not implemented here. This fork parses school time schedules for read-only display and supports today's school time override flow, but the weekly school time write endpoint shape is not verified.
- **Daily limit per-device enable/disable**: Currently only global ON/OFF documented, per-device toggle may exist.
- **App blocking granularity**: Whitelist/blacklist modes not fully explored. Per-app time limits now documented (see section above).

---

*Last update: 2026-08-13, based on sanitized endpoint captures and Family Link UI observations. PRs welcome if you observe variants.*
