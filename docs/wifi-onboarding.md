# Wi-Fi onboarding experiment for the XIAO ESP32-C6

Use a **fresh lab board on an isolated network**. This experiment tests whether
one factory image can work for different households without embedding a Wi-Fi
password or a shared Home Assistant API key. Keep the existing profiles for
deployed boards. Flashing a factory image can erase credentials, fabrics and rules.

## Try it

1. From the repository root, run `./dev esphome compile examples/xiao-wifi-improv.yaml`.
   The build uses the local Reflex component. The proposed browser test is to
   install `examples/.esphome/build/matter-reflex/build/firmware.factory.bin`
   over USB in [ESPHome Web](https://web.esphome.io/).
2. Supply Wi-Fi over Improv Serial. Look for the MAC-suffixed device in Home
   Assistant and add the ESPHome integration. Allow HA to set an encryption key.
   Wait for the encrypted reconnection before setting up Reflex. The provisioning
   window lasts ten minutes from boot. Power-cycle to retry an expired window.
3. Read the device-specific Matter manual code or QR payload from the local
   serial log. Keep both private. Commission the device **already on the network**
   with a lab Matter controller that accepts development certificates. In our
   simulator we supplied the manual code or decoded QR text to HA's
   `matter/commission` with `network_only` enabled. This profile has no BLE
   commissioning or Thread radio support.
4. Configure Matter Reflex in HA. Use encrypted ESPHome management if the
   controller does not support the vendor cluster. Check that the rules sync
   and survive a restart.

## Limits and recovery

- **First enrollment is unauthenticated.** Another client on the network can
  claim the API key. Reflex rejects rule reads and writes until an API key is
  active. This check cannot establish which client claimed the key.
- There is no OTA service. Recovery requires USB. Use a fresh lab image and
  re-enroll after erasing a test device. The two-slot partition layout alone
  does not provide updates.
- The prototype needs physical testing of the browser and serial handoff,
  camera scanning, enrollment expiry, ownership and recovery. No release
  binary or hosted installer is provided.

Run `tools/check-esphome config xiao-wifi-improv` for the opt-in and rejection
tests. Run `tools/check-esphome compile xiao-wifi-improv` for a disposable build.
