#pragma once

enum class ThermalState { heat, cool, abort_job };

constexpr ThermalState thermal_state(unsigned temp, ThermalState previous) {
    if (previous == ThermalState::abort_job || temp == 0 || temp >= 80)
        return ThermalState::abort_job;
    if (temp >= 75 || (previous == ThermalState::cool && temp > 70))
        return ThermalState::cool;
    return ThermalState::heat;
}

static_assert(thermal_state(74, ThermalState::heat) == ThermalState::heat);
static_assert(thermal_state(75, ThermalState::heat) == ThermalState::cool);
static_assert(thermal_state(71, ThermalState::cool) == ThermalState::cool);
static_assert(thermal_state(70, ThermalState::cool) == ThermalState::heat);
static_assert(thermal_state(80, ThermalState::cool) == ThermalState::abort_job);
static_assert(thermal_state(0, ThermalState::heat) == ThermalState::abort_job);
