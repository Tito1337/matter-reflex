#pragma once
#include "reflex_engine.h"
#include <lib/core/DataModelTypes.h>
#include <nvs.h>

namespace reflex_peers {
// Called under CHIP lock, including subscription and invocation callbacks.
void configure(chip::FabricIndex fabric, const reflex::Rules &rules, nvs_handle_t storage);
struct Readiness {
    unsigned ready, total;
    // One atomic attribute: subscribed in the low byte, required in the high byte.
    uint16_t packed() const { return static_cast<uint16_t>((total << 8) | ready); }
};
Readiness readiness();
uint32_t direct_ready_mask();
void tick();
void set_subscription_listener(void (*listener)(uint64_t node));
} // namespace reflex_peers
