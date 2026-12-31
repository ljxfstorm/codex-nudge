# When to redeem a reset credit

Automatic redemption covers unattended usage. A credit that survives the
current weekly window stays available for the user to spend later. The
watcher reevaluates it when the reported weekly deadline changes.

## Decision

Redemption requires send mode and an explicit expiry lead time. Consider
only the earliest available, supported credit with a known future expiry.
Use the ordinary Codex weekly window on both weekly-only and dual-window
accounts. The window selected for a wake request is independent.

| Condition, in order | Action |
| --- | --- |
| Account or weekly deadline is uncertain | Wait for another observation |
| Credit expires at or after the weekly reset | Keep it |
| Before the lead time | Redeem only at 100% weekly usage with ordinary usage denied |
| Inside the lead time | Redeem at or above the configured weekly usage threshold (default 20%) |
| Below the threshold | Keep checking until expiry |

A five-hour limit alone cannot trigger early redemption. With a 15-minute
lead, a credit expiring in two hours can be used now if weekly quota is
exhausted and the weekly reset is tomorrow. If the weekly reset is in one
hour, keep the credit and reassess after that reset.

Recheck the same credit and quota under the credential lock before saving
a new intent. A manual redemption must never redirect that intent to the
next credit. [Recovery](architecture.md#到期兑换与恢复) follows the saved
credit and idempotency key even when the observed usage has changed.

## Why allow a credit to expire?

Suppose 10% is used and the weekly reset is six hours away. Assuming prompt
activation, redeeming now starts a week ending in 168 hours. Waiting gives a
refill in six hours and another at hour 174. Redeeming moves that later
boundary six hours earlier, but gives up the refill at hour six.

If the account stays idle for six hours, both paths have full quota at that
point. If work consumes 30 percentage points in those hours, redeeming leaves
70% at hour six while waiting leaves 100%. The cost depends on when work
arrives. Time to reset alone cannot tell us which choice will serve more work.

## Why 20%?

The threshold limits small refills while leaving room for unexpected demand.
In synthetic workloads a 4% floor often spent a credit for little immediate
benefit. A 50% floor reduced that risk but missed more opportunities to
avoid interruptions. The default is a compromise. These workloads do not
establish an optimal threshold for any particular account.

A larger allowance scales both the refill and the quota potentially lost.
Plan size alone does not justify a different percentage. A threshold tied to
elapsed time would also assume that past consumption predicts future demand.
The watcher uses one configurable percentage and needs no usage history.
Setting it to zero removes the usage floor inside the lead time. The weekly
deadline check still applies.
