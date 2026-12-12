# How Matter Reflex decides who acts

```mermaid
flowchart TD
    Editor[HA labeled automations] --> Compile[Resolve Matter devices and compile rules]
    Compile --> Grant[Grant required peer permissions]
    Grant --> Verify[Install and verify the rule image]
    Verify --> Prune[Remove obsolete managed permissions]
    Prune --> Sync[Synchronized]
    HA[HA runtime] -->|Renew every four seconds via Matter Server| ESP[ESP32-C6]
    Source[Button or sensor] -->|Reports| ESP
    Source -->|Via Matter Server| HA
    ESP -->|Direct rules always, fallback after lease expiry| Target[Actuator]
    HA -->|HA-owned triggers via Matter Server| Target
    ESP -->|Image hash, readiness and results| HA
```

## From editor to flash

The [compiler](../custom_components/matter_reflex/compiler.py) resolves registry entries and checks device capabilities. Each accepted automation contributes a complete set of rows. An unsupported automation produces a Repair. An incomplete Matter interview can defer the whole update so a transient discovery gap does not erase working rules.

The [wire format](../custom_components/matter_reflex/wire.py) orders rows by rule ID. This order also determines which bit in the readiness mask describes each row. Always interpret the mask with its image hash. The integration keeps both the last observed and candidate maps so it can recover after a lost commit response.

The [ACL manager](../custom_components/matter_reflex/acl.py) journals intended permission changes and verifies writes. The [firmware](../components/matter_reflex/reflex_runtime.cpp) checks the identity of the fabric and local node when restoring an image. It decodes a candidate before replacing active rules. Cleanup of obsolete permissions follows confirmation of the new hash. A failure during cleanup can leave the new image running while HA retries.

## Ownership and monitoring

- In fallback mode HA normally handles triggers. The board keeps its subscriptions warm. It can act on fresh triggers after ten seconds without renewal. Sensor samples establish a baseline and lease expiry never replays a crossing.
- In direct mode the board can act even while HA renews the lease. HA checks the installed image and source readiness for the triggering automation. If the reciprocal lease expires, HA can resume execution. A missing target alone does not transfer ownership.
- The [monitor](../custom_components/matter_reflex/status.py) binds to the current Matter client and node. It rejects reads from an earlier connection generation. A readiness loss can clear bits immediately. A gain requires a read paired with the image hash.
- Confirmed reports allow event-driven updates. Missing reports, missing peers and failed reads have different polling intervals. See [diagnostic timing](troubleshooting.md#downloading-home-assistant-diagnostics). Peer diagnostics are independent of the execution journal.
- Firmware groups results by run. The HA Activity view aggregates outcomes for the targets of an automation. The board journal holds 32 results and can rotate before HA reads them.

## Execution limits

The board stores independent trigger-to-target commands. It does not implement HA's queue, restart, cancellation or parallel scheduling semantics. The compiler accepts the standard automation modes when the rest of the automation is supported. Use HA for actions whose correctness depends on order or concurrency.

A press can succeed for one target and fail for another. There is no rollback or coordinated retry. The board can reject relative changes while awaiting an updated level or power report. A native toggle can execute without a cached level. Prefer explicit on and off commands where duplicate toggles during handoff would be disruptive.

The lease measures reachability. It cannot guarantee exactly one delivery across a partition. A trigger can be missed while a lease expires or handled twice when HA and the board disagree about reachability.
