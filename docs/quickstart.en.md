# Matter Reflex for Home Assistant

Keep Matter sensors and buttons working when Home Assistant or its Matter Server goes offline. The integration compiles labeled automations. A Seeed Studio XIAO ESP32-C6 joins the same Matter fabric, stores the rules, and sends direct rules to their targets during normal operation. For fallback rules, the ESP takes over when the ten-second lease expires.

## What you need

- Home Assistant with Matter and an IPv6 LAN. For a board joining Thread directly, obtain the active dataset for the mesh. [Choose Wi-Fi, Thread, or both](wifi-support.md)
- A XIAO ESP32-C6, a USB data cable, and either ESPHome Device Builder or a Linux checkout with rootless Podman. Both installation paths support Wi-Fi, Thread and combined mode on a fresh board. The build uses Espressif’s development attestation profile.

## First automation

1. For a fresh XIAO, use the [Device Builder or checkout instructions to choose a network and commission the board](wifi-support.md). For Thread with OTA use [xiao-esp32c6-ota.yaml](../examples/xiao-esp32c6-ota.yaml). For a commissioned board with the standalone partition layout use [xiao-esp32c6-existing-ota.yaml](../examples/xiao-esp32c6-existing-ota.yaml) and its backup and migration steps. Follow the [Thread OTA installation guide](../examples/README.md#thread-ota).
2. Copy [the integration](../custom_components/matter_reflex) to `config/custom_components/matter_reflex`, check the HA configuration and restart Core. Add the board to the ESPHome integration using its API encryption key and current network address. Under **Settings → Devices & services**, add **Matter Reflex**, select the commissioned board, and choose its encrypted ESPHome connection if prompted.
3. Use the [button example](../README.md#your-first-automation) with your own button and light entity IDs. Apply the **reflex** label to the enabled automation.
4. For ESP-first operation, add the **Reflex mode** condition to the automation, choose the ESP and **Direct reflex**, and save. Check the automation’s Activity for reported ESP runs. [Modes and advanced handlers](../README.md#direct-and-fallback-reflexes)
5. Check both the synchronization sensor and **Repairs**. The sensor confirms the accepted rule image reached the board. Repairs lists any automation excluded from that image.

The controller supports explicit Matter light, plug and shade targets. For example, it can switch a plug, adjust a dimmable light or send a shade to a fixed position. It stores up to 32 trigger–target associations. Conditions other than the Reflex handler selection, templates, area targets, color settings and complex action blocks require HA. To test the button rule on hardware, start with the lamp off. Check that all required peers are ready. Stop renewals by taking HA or its Matter Server offline and wait for the takeover LED or the USB log message `Lease state: active`. Double-press the button once. The light should turn on and **Executions** should increase by one. Restore HA or Matter Server and check for standby after renewal. The [test results](../README.md#simulator-tested-support) distinguish simulated capabilities from physical observations.

[Supported actions](../README.md#supported-actions) · [Contributing and local checks](../CONTRIBUTING.md) · [MPL-2.0](../LICENSE)
