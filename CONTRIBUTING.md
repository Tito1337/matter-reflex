# Contributing to Matter Reflex

The Python compiler decides whether Home Assistant can delegate an entire automation. The C++ firmware must then reproduce its actions using the information available during an outage. A change on either side can affect how the other behaves.

Write documentation, source comments, command-line messages and examples in English. Home Assistant interface translations belong in `custom_components/matter_reflex/translations/`.

## Check staged changes for secrets

Keep household Thread datasets, Wi-Fi credentials and API keys in local provisioning files. Use `!secret` references in shared ESPHome YAML. Run `pre-commit install` once per clone to enable the Gitleaks hook. With the Gitleaks CLI installed, you can also check staged changes directly.

```sh
gitleaks git --pre-commit --staged --redact=100
```

CI scans the commit history on pushes and pull requests. It reports the file, line, rule and commit. If a live credential reached a remote, rotate it even if a later commit removed it.

## Start with the ESPHome example

From a Linux checkout with Bash and rootless Podman, validate the [example node](examples/extend-node.yaml) and its downstream text sensor. The helper pulls the current stable ESPHome toolchain on first use, generates disposable credentials and cleans up its temporary build. CI intentionally tracks the current stable ESPHome and Home Assistant images to catch upstream compatibility regressions. Record the exact tested versions for releases. You can run it without a board or access to a household Thread network.

```sh
tools/check-esphome
tools/check-esphome compile extend-node
```

To validate the fresh-board configuration, run `tools/check-esphome config xiao-esp32c6`. To test an OTA layout, replace `extend-node` with `xiao-esp32c6-ota` or `xiao-esp32c6-existing-ota`. For a build you intend to flash, use your own secrets and the [installation guide](examples/README.md). To add Reflex to a project of your own, follow the [component guide](docs/esphome-component.md).

## Where to make a change

| Change | Start here |
| --- | --- |
| YAML settings, diagnostics or callbacks | [ESPHome schema and code generation](components/matter_reflex/__init__.py) and [C++ adapter](components/matter_reflex/matter_reflex.cpp) |
| New board or a component consuming Reflex events | [Board-independent package](examples/reflex.yaml) and [downstream text sensor](examples/demo_components/reflex_last_result/) |
| Gesture handling and command results | [Rule engine](components/matter_reflex/reflex_engine.cpp), [peer connections](components/matter_reflex/reflex_peers.cpp) and [Matter runtime](components/matter_reflex/reflex_runtime.cpp) |
| Supported HA automations, permissions or lease renewal | [Compiler](custom_components/matter_reflex/compiler.py), [ACL handling](custom_components/matter_reflex/acl.py) and [HA runtime](custom_components/matter_reflex/runtime.py) |
| Rule format shared by Python and C++ | [Wire format](custom_components/matter_reflex/wire.py) and [contract tests](tests/contract/) |

Send feature and bug-fix pull requests to `main`. ESPHome is the firmware development path. To reproduce the last standalone baseline in a separate checkout, run `git worktree add --detach ../matter-reflex-standalone 0e9c56b4fe3036556d6ad686c24dd8ca7d0d0703`.

The standalone build remains available during migration. Before retiring it, record a fresh XIAO commissioning, an encrypted OTA update over Thread that preserves the same node and rules, and a physical button controlling its target during a Matter Server outage on that installation. [Hardware procedure and observations](examples/README.md#thread-ota)

The ESPHome firmware exposes encrypted native-API management; HTTP management and its transfer-key provisioning have been removed. The standalone emulator uses the encrypted Matter rules cluster. Its disposable controller loads `tests/lab/reflex-cluster.mjs` before constructing its model map, so the firmware regression exercises native frame writes, status, readiness and result events without a separate management server.

## Check the integration and shared engine

From a Linux checkout with rootless Podman, build the Home Assistant test image first. Run `./dev ha-build` again to refresh it from the upstream `stable` image. The software tests run without a USB board, a Home Assistant instance, or Thread credentials.

```sh
./dev ha-build
./dev ha python -m pytest -q
./dev ha ruff check custom_components components examples/demo_components tests tools
```

Run the contract test in Bash to check that the two components agree. The first command in the pipeline uses the integration’s Python compiler to compile the README example and three additional actions. The second runs the C++ engine on your development machine to decode and execute those rules. The test covers a 64-bit Matter identifier, a negative brightness step, a shade set to 75%, and a native toggle with unknown target state.

```bash
set -o pipefail
./dev ha python - < tests/contract/encode.py | ./dev idf bash tools/test-engine
```

Run `./dev test-sensors` to exercise the [contact and motion examples](examples/sensor-automations.yaml) plus leak and environmental rules on an offline Matter.js network. This uses the HA test image and a host C++17 compiler with static linking, falling back to the pinned IDF image if g++ is absent. The host engine processes subscription reports with a deterministic lease clock. The simulated peers execute the resulting commands.

For independent virtual buttons, lamps and blinds, the [Matter outage lab](tests/lab/README.md) includes an offline protocol check, a disposable Home Assistant fabric, and an outage scenario for a commissioned XIAO.

The contract run also checks the firmware lease deadline. Run `./dev test-lease` to commission a pair of simulated nodes with the pinned Matter Server SDK and verify that each named action arrives in a single encrypted UDP datagram. Podman pulls the test image on first use. The test runs without network access or household credentials.

If you change the firmware or SDK, also build the application for the microcontroller. Linking checks CHIP API compatibility and size limits that the host-side engine test does not cover.

```sh
./dev matter idf.py -C firmware build
./dev matter idf.py -C firmware size
```

### Choose a test tier

| When | What runs | How to run it |
| --- | --- | --- |
| Pull requests, pushes to `main`, nightly at 03:23 UTC, and manual runs | One Linux job runs pytest with branch coverage for the HA integration, writes the coverage report to the job summary, and runs lint, the host C++ engine, Matter lease and sensor contracts, and the in-memory peer smoke test. New commits cancel superseded runs for the same event and ref. | [Project checks](.github/workflows/checks.yml) |
| HA commissioning or controller recovery changes | The nightly job also commissions both peers through a disposable Home Assistant and exercises their automations across a Matter Server restart. Manual runs can select the HA commissioning checkbox. | `./dev lab smoke-ha` after building the HA test image, or [Project checks](.github/workflows/checks.yml). |
| Firmware ownership, Thread or takeover changes | Weekly on Sunday at 02:41 UTC, the actual C6 firmware runs on virtual Thread in direct, fallback and advanced modes. Manual runs select a mode (or all three) and Thread, Wi-Fi or combined transport. | `./dev lab takeover --mode direct` or the [ESP32-C6 firmware workflow](.github/workflows/firmware.yml). |
| ESPHome component, example, partition, helper, dataset generator, development wrapper or workflow changes | Matching pull requests validate Thread, Wi-Fi, combined and extension configurations, then compile the XIAO OTA profile. New commits cancel superseded runs on the same PR. Manual runs compile one selected profile or all seven workflow profiles and run independently. | `tools/check-esphome compile extend-node` or the [ESPHome workflow](.github/workflows/esphome.yml). |

For local builds and the hardware verification sequence see the [XIAO profiles](examples/README.md).

### Preserve monitoring transition contracts

`StatusMonitor.poll_interval()` selects the normal status cadence from report
confidence, source readiness and missing peers. A wake event explicitly requests
a fresh read; a timer expiry rechecks whether polling is still needed. Failed
reads retain their one-minute retry, and outage standby snapshots retain their
one-time lease-expiry check.

`worker_refresh_pending` covers both waiting for the refresh lock and transport
I/O. A worker in either phase schedules its own next read. An external refresh
that loses confidence wakes a sleeping worker; required-report confidence loss
also wakes Activity even if the returned snapshot is identical or the read
fails. Optional peer confidence alone never starts journal polling. Lifecycle
and readiness wakes during a pending read remain queued for immediate handling.
Cancellation propagates and releases only the lock owned by the cancelled task.

The virtual-clock cases in `tests/test_diagnostic_traffic.py` check management
request budgets, burst retention, retries and overlapping refreshes. Keep these
contracts separate from image-bound source ownership, lease renewal and the
peer Repair grace period when changing the monitoring loops.

## Adding a Matter target

1. Record the device type, cluster, accepted commands, and capabilities of the Home Assistant entity. A single plug may expose both a switch for its power output and several configuration settings.
2. Describe the expected behavior when the target’s state is known, unknown, or stale. For example, a relative brightness step on a lit lamp requires a reported level.
3. Test that the compiler accepts a supported configuration and rejects an unsupported automation in full. Check the required permissions on each endpoint and compatibility with existing rule images.
4. If the rule format or behavior changes, extend the [contract test](tests/contract) and document what happens on upgrade. In the pull request, list the tests you ran on hardware and the versions you used.

## Reporting a problem

Include the versions of Home Assistant Core, Matter Server, the integration, and the firmware. Give the source and target device models, describe the gesture, and explain what you expected and what actually happened. A minimal automation with anonymized entity IDs often helps others reproduce the problem. For an outage, include the Reflex mode during the press and the change in the execution counter. [Open an issue](https://github.com/Tito1337/matter-reflex/issues)

Keep flash dumps, API keys, Thread datasets, and pairing codes out of issues and commits. They can expose private information. Redact device identifiers and household names from log excerpts as well. The [troubleshooting guide](docs/troubleshooting.md) lists the observations to include.

## Release checklist

- Record the integration version, firmware SoftwareVersion, ESPHome package revision, supported rule formats and exact tested HA, Matter Server and ESPHome versions.
- Run Project checks with HA commissioning, compile all workflow profiles and exercise the takeover modes. Review the scheduled runs for regressions.
- Verify both checkout and pinned Device Builder installation paths. Check the package and component references resolve to the intended revisions.
- Record hardware evidence separately, including upgrade, rollback, preserved commissioning, handback and any untested capabilities.
- Update the compatibility notes and changelog. Review the release diff for private files, tag the verified commit and publish the matching release notes.
