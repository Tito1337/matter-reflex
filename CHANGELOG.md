# Changelog

## Unreleased

### Breaking change for multiple boards

Before upgrading, add an enabled, top-level **Reflex mode** condition to each label-only automation on a fabric with several Reflex boards. Choose **Fallback reflex** and select the board that should take over. Keep the **reflex** label. Check that every board has synchronized before upgrading. An unreachable board can continue running an old copy.

After the upgrade, ambiguous rules are excluded from every board on the fabric at the next successful sync. Home Assistant continues running them while online and raises a Repair. Their outage protection stops until you select a board and synchronize. Disabled entries and entries being retired count until deleted. Single-board installations keep label-only fallback.

### Changes

- [Prepare for removal](docs/troubleshooting.md#removing-or-replacing-a-board) clears stored rules and checks managed permissions before you delete a board. Resume restores synchronization if you change your mind.
- Synchronization failures are reported before the retry delay. A new image now waits for permission cleanup before reporting success.
