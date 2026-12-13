// Read the real compiler image and check commands, including rapid actions.
#include "reflex_engine.h"
#include <algorithm>
#include <array>
#include <cassert>
#include <iostream>
#include <iterator>
#include <vector>

#ifdef NDEBUG
#error "Contract checks require assertions"
#endif

// Exercise the same post-dispatch state changes as the board, without
// assuming the network delivers a command or a report between presses.
static void burst(const reflex::Rule &toggle, const reflex::Rule &step) {
    reflex::Rules rules{};
    rules.count = 4;
    rules.rows[0] = toggle;
    rules.rows[1] = step;
    rules.rows[2] = step;
    rules.rows[2].id = 99;
    rules.rows[3] = step;
    rules.rows[3].id = 100;
    ++rules.rows[3].target_ep;
    reflex::State states[reflex::kMaxRules] = {{1, 200}, {1, 64}, {1, 64}, {1, 64}};
    reflex::Command cmd{};
    assert(reflex::resolve(step, states[1], cmd) && cmd.op == 3 && cmd.value == 128);
    reflex::invalidate_after_dispatch(rules, states, step, cmd);
    // Both rules on this lamp must wait. Other endpoints can still act.
    assert(states[1].on == 1 && states[1].level == -1);
    assert(!reflex::resolve(step, states[1], cmd));
    assert(!reflex::resolve(rules.rows[2], states[2], cmd));
    assert(reflex::resolve(rules.rows[3], states[3], cmd) && cmd.value == 128);
    assert(states[0].on == 1 && states[0].level == 200);
    assert(reflex::resolve(toggle, states[0], cmd) && cmd.op == reflex::kNativeToggle);
    reflex::invalidate_after_dispatch(rules, states, toggle, cmd);
    assert(states[0].on == -1 && states[0].level == 200);
    assert(reflex::resolve(toggle, states[0], cmd) && cmd.op == reflex::kNativeToggle);
    // A fresh level alone suffices when power did not change.
    states[1].level = 128;
    assert(reflex::resolve(step, states[1], cmd) && cmd.op == 3 && cmd.value == 191);

    // From Off, both fields change. A level report alone is insufficient.
    states[1] = {0, 0};
    assert(reflex::resolve(step, states[1], cmd) && cmd.op == 3 && cmd.value == 64);
    reflex::invalidate_after_dispatch(rules, states, step, cmd);
    assert(states[1].on == -1 && states[1].level == -1);
    states[1].level = 64;
    assert(!reflex::resolve(step, states[1], cmd));
    states[1].on = 1;
    assert(reflex::resolve(step, states[1], cmd) && cmd.value == 128);

    // Saturation leaves a valid report untouched.
    states[1] = {1, 254};
    assert(reflex::resolve(step, states[1], cmd) && cmd.op == 3 && cmd.value == 254);
    reflex::invalidate_after_dispatch(rules, states, step, cmd);
    assert(states[1].on == 1 && states[1].level == 254);
}

static void legacy_toggle_and_cover(const reflex::Rule &toggle, const reflex::Rule &cover) {
    reflex::Rules rules{};
    rules.count = 2;
    rules.rows[0] = toggle;
    rules.rows[1] = cover;
    reflex::State states[reflex::kMaxRules] = {{1, 200}, {0, 150}};
    reflex::Command cmd{};
    assert(reflex::resolve(toggle, states[0], cmd) && cmd.op == 0);
    reflex::invalidate_after_dispatch(rules, states, toggle, cmd);
    assert(states[0].on == -1 && states[0].level == 200);
    assert(!reflex::resolve(toggle, states[0], cmd));
    states[0].on = 0;
    assert(reflex::resolve(toggle, states[0], cmd) && cmd.op == 1);
    assert(reflex::resolve(cover, states[1], cmd) && cmd.op == reflex::kCoverPosition);
    reflex::invalidate_after_dispatch(rules, states, cover, cmd);
    assert(states[1].on == 0 && states[1].level == 150);
}

int main() {
    const std::vector<uint8_t> image(std::istreambuf_iterator<char>(std::cin), {});
    reflex::Rules rules{};
    assert(reflex::decode(image.data(), image.size(), rules));
    assert(rules.count == 7);
    std::array<const reflex::Rule *, 7> seen{};
    for (size_t i = 0; i < rules.count; ++i) {
        const auto &r = rules.rows[i];
        assert(reflex::matches(r, 0x123456789ABCDEF0ULL, 2, 6, 2));
        assert(r.target_ep == 1 && r.target >= 40 && r.target <= 46);
        assert(r.direct == (r.target == 41));
        seen[r.target - 40] = &r;
        reflex::Command command{};
        assert(reflex::resolve(r, {1, 200}, command));
        switch (r.target) {
        case 40: assert(command.op == 3 && command.value == 178); break;
        case 41:
            assert(r.op == reflex::kNativeToggle);
            assert(reflex::resolve(r, {-1, -1}, command) && command.op == reflex::kNativeToggle);
            break;
        case 42: assert(command.op == reflex::kCoverPosition && command.value == 2500); break;
        case 43:
            assert(r.op == 4 && r.value == -128);
            assert(command.op == 3 && command.value == 73);
            assert(reflex::resolve(r, {1, 73}, command) && command.op == 0);
            assert(reflex::resolve(r, {0, -1}, command) && command.op == 0);
            break;
        case 44:
            assert(r.op == 5 && r.value == 25);
            // Each new report supplies the input for the next press.
            assert(reflex::resolve(r, {0, -1}, command) && command.op == 3 && command.value == 64);
            assert(reflex::resolve(r, {1, 64}, command) && command.op == 3 && command.value == 128);
            assert(reflex::resolve(r, {1, 128}, command) && command.op == 3 && command.value == 191);
            assert(reflex::resolve(r, {1, 191}, command) && command.op == 3 && command.value == 254);
            assert(reflex::resolve(r, {1, 254}, command) && command.op == 3 && command.value == 254);
            break;
        case 45:
            assert(r.op == 5 && r.value == -25);
            assert(reflex::resolve(r, {1, 254}, command) && command.op == 3 && command.value == 191);
            assert(reflex::resolve(r, {1, 191}, command) && command.op == 3 && command.value == 128);
            assert(reflex::resolve(r, {1, 128}, command) && command.op == 3 && command.value == 64);
            assert(reflex::resolve(r, {1, 64}, command) && command.op == 0);
            break;
        case 46:
            assert(r.op == 2);
            assert(!reflex::resolve(r, {-1, 200}, command));
            assert(reflex::resolve(r, {0, -1}, command) && command.op == 1);
            assert(reflex::resolve(r, {1, -1}, command) && command.op == 0);
            break;
        }
        if (r.op == 4 || r.op == 5) {
            // On lamps need both reports to resolve relative actions.
            assert(!reflex::resolve(r, {-1, -1}, command));
            assert(!reflex::resolve(r, {-1, 200}, command));
            assert(!reflex::resolve(r, {1, -1}, command));
            assert(!reflex::resolve(r, {1, 255}, command));
        }
    }
    assert(std::all_of(seen.begin(), seen.end(), [](auto row) { return row != nullptr; }));
    burst(*seen[1], *seen[4]);
    legacy_toggle_and_cover(*seen[6], *seen[2]);
}
