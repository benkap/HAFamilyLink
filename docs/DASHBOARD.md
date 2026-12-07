# Read-only Family Link dashboard

Add **Family Link usage** from the dashboard card picker, or paste this example into the raw dashboard editor. Replace the sample entity IDs with your per-device sensors. The integration registers the card automatically when the Home Assistant frontend is running.

```yaml
title: Family Link
views:
  - title: Screen time
    path: screen-time
    cards:
      - type: custom:familylink-usage-card
        days: 14
        sources:
          - name: Phone
            used: sensor.phone_daily_screen_time
            remaining: sensor.phone_screen_time_remaining
            limit: sensor.phone_daily_limit
            lock: switch.phone
            restriction: sensor.phone_next_restriction
          - name: Tablet
            used: sensor.tablet_daily_screen_time
            remaining: sensor.tablet_screen_time_remaining
```

Use one `used` sensor per device, with a value in minutes. The other fields are optional. The `lock` field uses the Family Link switch convention that `on` means unlocked. Set `history: false` to show the current summary alone. You can add an existing Home Assistant map card beside it for the Family Link tracker if you enable GPS tracking. [Location tracking](LOCATION_TRACKING.md)

History comes from Home Assistant Recorder. Striped bars mark missing or partial coverage and tooltips identify which. Select a recorded day for hourly estimates. Delayed Google sync can shift reported usage into later hours. The current day's total uses live sensor readings.

## Upstream credit

The dashboard layout and Recorder chart approach are adapted from noiwid/HAFamilyLink. The upstream MIT notice ships with the integration. [Dashboard source commit](https://github.com/noiwid/HAFamilyLink/commit/ee943493ec9a09154c10b40eeb9ef057afa5f8c0) · [Bundled MIT notice](../custom_components/familylink/UPSTREAM_LICENSE)
