# Troubleshooting a Reflex automation

| What you see | What to check |
| --- | --- |
| Home Assistant discovers devices, but the Reflex setup form lists no boards | Check that the XIAO has been commissioned through this Home Assistant instance’s Matter integration and is running the Reflex firmware. Check the ESPHome USB log for Thread attachment and the commissioned node ID. |
| **Synchronized** is on, but a shortcut is missing | Open **Settings → System → Repairs**. If Reflex rejects an automation, it excludes the entire automation from the synchronized table. All modes require the **reflex** label on the automation. Check whether it is enabled, and the event type the button advertises. |
| **Synchronized** is on, but **Peers connected** is off | The rules and permissions are installed, but one or more Matter peer subscriptions are missing. Check the subscribed and required peer counts in downloaded diagnostics, then the USB log for discovery or CASE errors. Check the Thread connection, the border router’s DNS-SD discovery proxy, and the affected devices. A missing target can prevent an action even while HA can reach that device. |
| **Active** is off for a direct reflex | This indicator shows fallback takeover. Direct reflexes can run while it is off. Check synchronization and the automation’s Activity. |
| No encrypted ESPHome board is available during setup | Add the device to the ESPHome integration with API encryption and the `reflex_exchange` action. Use its current Thread IPv6 address. |
| **Synchronized** stays off | Open **Repairs** to see why synchronization failed. Check that Matter Server and the affected endpoints are available. If an access control list (ACL) update was rejected, check for a full list or concurrent changes before editing permissions. |
| An open door or wet leak detector has no effect on takeover | Check peer readiness. A sensor’s first valid report establishes its baseline. A new transition into the configured state after takeover triggers the command. |
| A press during an outage does nothing | Wait for the XIAO takeover LED or `Lease state: active` in the ESPHome USB log before pressing the button. Look for a rule result in the log. If the server recovered automatically, it may have renewed the lease. |
| The counter increases, but the target does not respond | The counter includes failed executions and counts each target’s rule separately. Check the `RuleExecuted` status if your controller exposes it. Local status codes `0x100`, `0x101`, and `0x102` indicate a missing session, an unknown state, and a transport error, respectively. |
| The XIAO is slow to take over after losing radio connectivity | Check Thread attachment and the peer subscription log. After one confirmed subscription the XIAO can reconnect directly to the saved IPv6 endpoint while discovery is offline. The button and its target each need a working mesh route and a fresh subscription. If an address changed, discovery must find it again. |

## Removing or replacing a board

1. Keep the board, HA, Matter Server and all affected devices online. Record your automation assignments. Disable any ESP-only automations that should stop completely.
2. In **Developer tools → Actions**, run `matter_reflex.prepare_removal` as an administrator. Select the Matter Reflex entry for the old board. Wait for the action to complete successfully. It requests an empty rule image, verifies its hash and removes permissions managed by this entry. Existing user grants are preserved.
3. If the action fails, keep the entry. Restore power or connectivity and run the action again. An unreachable board can still run stored rules. Keep it powered off until you can clear it safely.
4. If the action lists missing node IDs, check each one against your device records. Temporary outages or incomplete discovery can hide a device. Only after confirming that **all** listed devices were permanently removed, retry with those exact decimal IDs in **Permanently removed peers**. In YAML use a quoted string such as `acknowledge_removed_peers: "15, 99"`. This accepts the risk that grants may still exist. It does not revoke or verify them. The acknowledgement applies only to this attempt and cannot bypass a commissioned peer. Reflex keeps the records for cleanup if a device returns before deletion. Keep node IDs out of public logs.
5. After success, remove or replace the old handler conditions in HA. Check any advanced automations whose normal handler is None before enabling them again. Delete the Reflex entry and then remove the board from Matter and ESPHome if retiring the hardware.

Preparation persists across reloads. To cancel before deleting the entry, run `matter_reflex.resume` and wait for a fresh synchronization. Deleting the entry directly skips verification. Disabling or reloading the integration preserves stored rules, as does shutting down HA.

## Loading an integration update

After replacing the Python files under `custom_components/matter_reflex`,
restart Home Assistant Core to load the new code. Reloading the integration
or disabling and enabling its entry reruns setup in the same Python process.
For changes to a labeled automation, save it in Home Assistant and allow
Reflex to resynchronize. A Core restart is unnecessary for those changes.

## Migrating an HTTP connection

The HTTP client, firmware listener and transfer-key field have been removed. Install the encrypted ESPHome management profile and add its connection to Home Assistant. Then update the integration, restart Core and reconfigure the Matter Reflex entry to select the encrypted board. Follow the [ordered migration steps](../examples/README.md#upgrade-an-http-installation). Existing commissioning data and rules can be retained.

## Downloading Home Assistant diagnostics

Go to **Settings → Devices & services → Matter Reflex**, open the integration entry’s menu, and select **Download diagnostics**. The `data` section shows which transport synchronizes the rules (`matter` or `esphome`), whether the latest status is available, whether Reflex is active, whether the rules are synchronized, and how many rule results the XIAO has reported since startup. A value of `null` means the information is unavailable. During a server outage, the ESPHome USB log continues to report lease changes and the XIAO package logs each rule result.

Home Assistant reads a status snapshot when the board connects and verifies the rule hash after transferring rules. It listens for changes to the hash, active mode and execution count over Matter Server’s existing subscription. Once the server has delivered changes for all three attributes and can read them natively, activity can follow execution reports without periodic journal reads. If native reads become unreliable, Reflex wakes activity reporting. Boards with direct rules resume the 30-second journal fallback until native reads recover.

Status polling also depends on peer diagnostics and direct-source readiness. The base-status and peer-only diagnostic fallbacks use a five-minute refresh. Direct rules whose readiness reports are missing can require a status read every 30 seconds even when the last verified readiness mask is complete, or every four seconds while it is incomplete. Missing peers require 30-second recovery checks. The shortest required interval wins. When the required reports and readiness are confirmed and peers are healthy, steady operation needs no periodic status read.

During a Matter outage, the integration clears its previous status immediately on notification or within five seconds of detecting a closed local WebSocket. If the encrypted ESPHome connection can still reach the board, it reports a new snapshot and checks once more after the lease interval when the board was still in standby. Failed reads show unavailable and retry after one minute. The five-second check reads local client state and sends no network request.

For a public issue, attach the `data` section. Home Assistant adds metadata and repair details to the full file, which may include names or identifiers from your installation.

## Verifying an outage test

Choose a target whose state change you can see. Record its initial state, and the current execution count. During a controlled outage, wait for the `Lease state: active` log message, press the button and observe the target and USB rule result. After recovery, check that the board returns to standby, Home Assistant shows the rules as synchronized, and the device is available again.

One press that controls two lights and a shade can produce three results. If the counter increases by more than expected, record the button presses and their times before and after recovery. The counter alone cannot tell you which gesture produced a particular result.

## Peer connectivity

Firmware SoftwareVersion 7 (standalone 1.4.1) and the matching ESPHome component expose subscribed and required peer counts through encrypted management. Each distinct input or target node counts once, up to 64 peers. **Peers connected** is on when all required peers are subscribed, off while some are missing, and unavailable until a synchronized status with peer diagnostics is available. Firmware without these diagnostics keeps the indicator unavailable and does not create connectivity warnings.

**Synchronized** confirms the installed rules and permissions. It does not assert that every peer is reachable. If a synchronized board stays below its required subscription count for two minutes while the board’s Matter connection remains online, Reflex reads fresh status before raising a **Matter Reflex cannot reach required peers** Repair. Recovery, a rules change, board disconnect or integration unload clears the warning and resets its grace period. Unreported changes are polled every 30 seconds while peers are missing; a quiet healthy connection uses the existing event-driven status monitoring. Older controllers without reports may take up to five minutes to detect a new failure. A transient failure of supplemental ESPHome diagnostics is retried and does not erase the board’s known support for peer counts. Slow optional diagnostics cannot discard an otherwise valid native Matter status.

Peer diagnostics do not enable periodic activity-journal reads when the original status reports work. If the controller cannot forward peer-count reports, the peer-only fallback requests status every five minutes; the readiness checks described above can require earlier reads. That exchange keeps its normal management response; the optional diagnostics do not start separate 30-second activity fetches. Missing peers use the 30-second recovery checks described above. These are management reads to the Reflex board; they do not add probes to each peer. The firmware checks counts locally every 500 ms and reports the attribute only when it changes. The existing four-second lease interval is unchanged.

The counts measure peer subscriptions, not proof that a future command will succeed. Downloaded diagnostics include `subscribed_peers` and `required_peers`, without peer addresses or household names. Direct-mode ownership continues to use the existing source readiness mask; losing a target does not change who handles the input.
