# Kill switch left on

**Alert:** `GatewayKillSwitchLeftOn` (ticket): a kill switch has been on for 2 hours. Carries `gw_switch`.

## What it means

Someone turned on a switch during an incident and it is still on. Switches are stored in SQLite and
survive restarts, so a forgotten one can keep traffic on a dearer tier, a provider unused, a tenant
blocked or the cache off for days.

It may still be needed. Find out before turning it off.

## Check

1. Which switches are on: `/admin/status`, field `switches` (see [README](README.md#before-you-start)).

2. Who changed it and when: every change is logged at warning level with the full new state.

   ```
   grep "kill switches changed" <gateway log>
   ```

3. Is the reason gone? Check the alert or incident it was set for. Examples:
   - `disabled_providers`: is the provider's error rate back to normal? See [provider-call-errors.md](provider-call-errors.md).
   - `blocked_tenants`: has the owner fixed the loop? See [tenant-budget.md](tenant-budget.md).
   - `cache_off`: is the fix for the wrong hits deployed? See [cache-wrong-hits.md](cache-wrong-hits.md).

## Turn it off

One switch at a time, then watch for a few minutes:

```
curl -s -X PATCH localhost:8000/admin/switches -H "Authorization: Bearer $GW_ADMIN_TOKEN" -H 'content-type: application/json' -d '{"force_tier": null}'
```

| `gw_switch` | Body to send |
|---|---|
| `stop_all` | `{"stop_all": false}` |
| `force_tier` | `{"force_tier": null}` |
| `disabled_providers` | `{"disabled_providers": []}` |
| `blocked_tenants` | `{"blocked_tenants": []}` |
| `cache_off` | `{"cache_off": false}` |

The response shows the new state of every switch.

## If it must stay on

Write down why and until when in the incident notes. The alert keeps firing while it is on; silence it in
your alert manager for that period rather than raising the 2-hour threshold.
