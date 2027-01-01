"""Tests for zero_grid_controller.py."""

import pytest

from custom_components.battery_controller.battery_model import BatteryConfig
from custom_components.battery_controller.zero_grid_controller import (
    ZeroGridController,
    ZeroGridControllerConfig,
    create_zero_grid_controller,
)


@pytest.fixture
def battery_config():
    return BatteryConfig(
        capacity_kwh=10.0,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        min_soc_percent=10.0,
        max_soc_percent=90.0,
    )


@pytest.fixture
def controller_config():
    return ZeroGridControllerConfig(
        deadband_w=50.0,
    )


@pytest.fixture
def controller(controller_config, battery_config):
    return ZeroGridController(controller_config, battery_config)


class TestZeroGridMode:
    """Tests for zero_grid control mode."""

    def test_importing_triggers_discharge(self, controller):
        """When importing from grid, discharge battery."""
        target = controller.calculate_battery_setpoint(
            current_grid_w=1000,  # Importing 1 kW
            current_soc_kwh=5.0,
            dp_schedule_w=0,
            mode="zero_grid",
        )
        # Should discharge (negative) to compensate. One tick covers `loop_gain`
        # of the error; see test_converges_on_full_compensation for the rest.
        assert target < 0
        assert target == pytest.approx(-1000 * controller.config.loop_gain, abs=10)

    def test_exporting_triggers_charge(self, controller):
        """When exporting to grid, charge battery."""
        target = controller.calculate_battery_setpoint(
            current_grid_w=-2000,  # Exporting 2 kW
            current_soc_kwh=5.0,
            dp_schedule_w=0,
            mode="zero_grid",
        )
        assert target > 0
        assert target == pytest.approx(2000 * controller.config.loop_gain, abs=10)

    def test_zero_grid_at_zero(self, controller):
        """No grid exchange -> no battery action."""
        target = controller.calculate_battery_setpoint(
            current_grid_w=0,
            current_soc_kwh=5.0,
            dp_schedule_w=0,
            mode="zero_grid",
        )
        assert target == 0.0

    def test_clamp_to_max_discharge(self, controller):
        """A sustained large import should settle at max discharge, not past it."""
        for _ in range(30):
            target = controller.calculate_battery_setpoint(
                current_grid_w=8000,  # 8 kW import, never satisfied
                current_soc_kwh=5.0,
                dp_schedule_w=0,
                mode="zero_grid",
            )
            controller.reset_setpoint(target)
        assert target == pytest.approx(-5000)  # Max discharge

    def test_soc_limit_prevents_discharge(self, controller):
        """At min SoC, don't discharge further."""
        target = controller.calculate_battery_setpoint(
            current_grid_w=2000,
            current_soc_kwh=1.0,  # At min SoC (10% of 10 kWh)
            dp_schedule_w=0,
            mode="zero_grid",
        )
        assert target == 0.0  # Can't discharge

    @staticmethod
    def _run_loop(controller, load_w, lag_ticks, ticks=60):
        """Drive the loop against a steady load, with `lag_ticks` meter delay.

        Returns the setpoint after each tick. The grid meter sees the load plus
        whatever the battery was told to do `lag_ticks` cycles ago, which is how
        a still-ramping inverter or an independently polled meter behaves.
        """
        applied = [0.0] * (lag_ticks + 1)
        history = []
        for _ in range(ticks):
            grid_w = load_w + applied[-1 - lag_ticks]
            target = controller.calculate_battery_setpoint(
                current_grid_w=grid_w,
                current_soc_kwh=5.0,
                dp_schedule_w=0,
                mode="zero_grid",
            )
            controller.reset_setpoint(target)
            applied.append(target)
            history.append(target)
        return history

    def test_converges_on_full_compensation(self, controller):
        """A steady load is fully compensated once the loop has settled."""
        history = self._run_loop(controller, load_w=2000.0, lag_ticks=0)
        assert history[-1] == pytest.approx(-2000.0, abs=1.0)

    @pytest.mark.parametrize("lag_ticks", [1, 2])
    def test_converges_despite_meter_lag(self, controller, lag_ticks):
        """The loop settles even when the meter trails the setpoint.

        With unity gain this recurrence sits exactly on the stability boundary:
        one tick of lag produced a permanent six-tick oscillation between 0 and
        twice the load, and two ticks swung the battery between full charge and
        full discharge against a completely steady load.
        """
        history = self._run_loop(
            controller, load_w=2000.0, lag_ticks=lag_ticks, ticks=200
        )
        early = history[10:30]
        tail = history[-20:]

        def spread(values):
            return max(values) - min(values)

        # Decaying, not sustained: unity gain holds the early amplitude forever.
        assert spread(tail) < 0.1 * spread(early), "loop is still oscillating"
        assert tail[-1] == pytest.approx(-2000.0, abs=20.0)

    def test_loop_gain_below_unity(self, controller):
        """Guard the stability condition itself, not just its symptoms."""
        assert 0.0 < controller.config.loop_gain < 1.0

    def test_soc_limit_prevents_charge(self, controller):
        """At max SoC, don't charge further."""
        target = controller.calculate_battery_setpoint(
            current_grid_w=-2000,
            current_soc_kwh=9.0,  # At max SoC (90% of 10 kWh)
            dp_schedule_w=0,
            mode="zero_grid",
        )
        assert target == 0.0  # Can't charge


class TestFollowScheduleMode:
    """Tests for follow_schedule control mode."""

    def test_follows_dp_schedule(self, controller):
        """Should follow DP schedule exactly."""
        target = controller.calculate_battery_setpoint(
            current_grid_w=1000,  # Ignored in follow_schedule
            current_soc_kwh=5.0,
            dp_schedule_w=2000,  # DP says charge at 2kW
            mode="follow_schedule",
        )
        assert target == pytest.approx(2000)

    def test_follows_discharge_schedule(self, controller):
        target = controller.calculate_battery_setpoint(
            current_grid_w=0,
            current_soc_kwh=5.0,
            dp_schedule_w=-3000,  # DP says discharge at 3kW
            mode="follow_schedule",
        )
        assert target == pytest.approx(-3000)

    def test_schedule_clamped_to_max(self, controller):
        target = controller.calculate_battery_setpoint(
            current_grid_w=0,
            current_soc_kwh=5.0,
            dp_schedule_w=8000,  # Beyond max charge
            mode="follow_schedule",
        )
        assert target == pytest.approx(5000)


class TestUnknownMode:
    """Unknown mode is a safe fallback (returns 0)."""

    def test_unknown_mode_returns_zero(self, controller):
        target = controller.calculate_battery_setpoint(
            current_grid_w=1000,
            current_soc_kwh=5.0,
            dp_schedule_w=2000,
            mode="unknown_mode",
        )
        assert target == 0.0


class TestIdleMode:
    """Tests for idle control mode (preserve battery for peak pricing)."""

    def test_idle_no_discharge_when_importing(self, controller):
        """When grid is importing, idle mode should NOT discharge battery."""
        target = controller.calculate_battery_setpoint(
            current_grid_w=1000,  # Importing 1 kW from grid
            current_soc_kwh=5.0,
            dp_schedule_w=0,
            mode="idle",
        )
        assert target == 0.0  # Preserve battery capacity

    def test_idle_does_nothing_with_pv_surplus(self, controller):
        """Idle mode does nothing, even with PV surplus."""
        target = controller.calculate_battery_setpoint(
            current_grid_w=-2000,  # Exporting 2 kW (PV surplus)
            current_soc_kwh=5.0,
            dp_schedule_w=0,
            mode="idle",
        )
        assert target == 0.0  # True idle: no charge, no discharge

    def test_idle_zero_grid_no_action(self, controller):
        """When grid is balanced, idle mode does nothing."""
        target = controller.calculate_battery_setpoint(
            current_grid_w=0,
            current_soc_kwh=5.0,
            dp_schedule_w=0,
            mode="idle",
        )
        assert target == 0.0

    def test_idle_ignores_dp_schedule(self, controller):
        """Idle mode ignores DP schedule completely."""
        target = controller.calculate_battery_setpoint(
            current_grid_w=1000,
            current_soc_kwh=5.0,
            dp_schedule_w=-5000,  # DP says discharge hard
            mode="idle",
        )
        assert target == 0.0  # Idle overrides everything


class TestManualMode:
    """Tests for manual control mode."""

    def test_manual_charge_setpoint(self, controller):
        """Manual charge setpoint (negative from user = positive internal = charge)."""
        # coordinator._get_manual_setpoint_w() negates user value before passing here
        # so dp_schedule_w=3000 means "charge at 3000W" internally
        target = controller.calculate_battery_setpoint(
            current_grid_w=0,
            current_soc_kwh=5.0,
            dp_schedule_w=3000,  # internal: positive = charge
            mode="manual",
        )
        assert target == 3000.0

    def test_manual_discharge_setpoint(self, controller):
        """Manual discharge setpoint (positive from user = negative internal = discharge)."""
        # coordinator._get_manual_setpoint_w() negates user value before passing here
        # so dp_schedule_w=-2000 means "discharge at 2000W" internally
        target = controller.calculate_battery_setpoint(
            current_grid_w=0,
            current_soc_kwh=5.0,
            dp_schedule_w=-2000,  # internal: negative = discharge
            mode="manual",
        )
        assert target == -2000.0

    def test_manual_respects_soc_limits(self, controller):
        """Manual mode still respects SoC limits."""
        target = controller.calculate_battery_setpoint(
            current_grid_w=0,
            current_soc_kwh=1.0,  # At min SoC (10% of 10 kWh)
            dp_schedule_w=-3000,  # internal: discharge → blocked
            mode="manual",
        )
        assert target == 0.0  # Blocked by SoC limit


class TestDeadband:
    """Tests for deadband hysteresis."""

    def test_within_deadband_no_change(self, controller):
        # Set previous target
        controller._last_target_w = 1000
        result = controller.apply_deadband(target_w=1020)
        assert result == 1000  # Within 50W deadband

    def test_exceeds_deadband_changes(self, controller):
        # Set previous target
        controller._last_target_w = 1000
        result = controller.apply_deadband(target_w=1100)
        assert result == 1100  # Exceeds 50W deadband

    def test_first_call_no_deadband(self, controller):
        # First call with _last_target_w = 0
        result = controller.apply_deadband(target_w=1000)
        assert result == 1000  # No previous target, apply new target


class TestGetControlAction:
    """Tests for get_control_action."""

    def test_returns_dict(self, controller):
        action = controller.get_control_action(
            current_grid_w=500,
            current_soc_kwh=5.0,
            current_battery_w=0,
            dp_schedule_w=1000,
            mode="hybrid",
        )
        assert isinstance(action, dict)
        assert "target_power_w" in action
        assert "target_power_kw" in action
        assert "action_mode" in action
        assert "soc_percent" in action

    def test_action_mode_charging(self, controller):
        action = controller.get_control_action(
            current_grid_w=-2000,
            current_soc_kwh=5.0,
            current_battery_w=0,
            dp_schedule_w=0,
            mode="zero_grid",
        )
        assert action["action_mode"] == "charging"

    def test_action_mode_discharging(self, controller):
        action = controller.get_control_action(
            current_grid_w=2000,
            current_soc_kwh=5.0,
            current_battery_w=0,
            dp_schedule_w=0,
            mode="zero_grid",
        )
        assert action["action_mode"] == "discharging"

    def test_soc_percent_calculation(self, controller):
        action = controller.get_control_action(
            current_grid_w=0,
            current_soc_kwh=5.0,
            current_battery_w=0,
            dp_schedule_w=0,
            mode="manual",
        )
        assert action["soc_percent"] == pytest.approx(50.0)


class TestCreateZeroGridController:
    """Tests for create_zero_grid_controller factory."""

    def test_creates_controller(self, battery_config):
        config = {
            "zero_grid_deadband_w": 100.0,
            "zero_grid_response_time_s": 10.0,
        }
        controller = create_zero_grid_controller(config, battery_config)
        assert isinstance(controller, ZeroGridController)
        assert controller.config.deadband_w == 100.0

    def test_uses_defaults(self, battery_config):
        controller = create_zero_grid_controller({}, battery_config)
        assert isinstance(controller, ZeroGridController)
        assert controller.config.deadband_w == 50.0


class TestSetpointMemory:
    """Tests for the internal setpoint memory accessor and reset."""

    def test_last_target_w_reflects_last_action(self, controller):
        controller.get_control_action(
            current_grid_w=1000,
            current_soc_kwh=5.0,
            current_battery_w=0,
            dp_schedule_w=0,
            mode="zero_grid",
        )
        # Importing 1 kW -> discharge one gain-step of it; memory tracks the
        # applied target.
        assert controller.last_target_w == pytest.approx(
            -1000 * controller.config.loop_gain, abs=10
        )

    def test_reset_setpoint_forces_memory(self, controller):
        controller._last_target_w = -1500.0
        controller.reset_setpoint(-200.0)
        assert controller.last_target_w == pytest.approx(-200.0)

    def test_reset_setpoint_defaults_to_zero(self, controller):
        controller._last_target_w = 1234.0
        controller.reset_setpoint()
        assert controller.last_target_w == 0.0


class TestZeroDeadband:
    """T7: deadband_w=0 must not cause division or crash."""

    def test_zero_deadband_does_not_crash(self, battery_config):
        """With deadband=0 the controller runs without errors."""
        config = ZeroGridControllerConfig(
            deadband_w=0.0,
        )
        controller = ZeroGridController(config, battery_config)
        target = controller.calculate_battery_setpoint(
            current_grid_w=500.0,
            current_soc_kwh=5.0,
            dp_schedule_w=0.0,
            mode="zero_grid",
        )
        assert isinstance(target, float)

    def test_zero_deadband_setpoint_always_updates(self, battery_config):
        """With deadband=0 every call updates the setpoint (no hysteresis)."""
        config = ZeroGridControllerConfig(
            deadband_w=0.0,
        )
        controller = ZeroGridController(config, battery_config)
        # First call: compensate 100 W grid import
        t1 = controller.calculate_battery_setpoint(
            current_grid_w=100.0,
            current_soc_kwh=5.0,
            dp_schedule_w=0.0,
            mode="hybrid",
        )
        # Second call: slightly different grid power
        t2 = controller.calculate_battery_setpoint(
            current_grid_w=101.0,
            current_soc_kwh=5.0,
            dp_schedule_w=0.0,
            mode="hybrid",
        )
        # Both calls should return finite values without raising
        assert isinstance(t1, float)
        assert isinstance(t2, float)


def test_get_control_action_zero_capacity_does_not_crash():
    """A zero-capacity battery config must not raise ZeroDivisionError."""

    from custom_components.battery_controller.zero_grid_controller import (
        ZeroGridController,
        ZeroGridControllerConfig,
    )

    controller = ZeroGridController(
        ZeroGridControllerConfig(),
        BatteryConfig(capacity_kwh=0.0),
    )
    action = controller.get_control_action(
        current_grid_w=500.0,
        current_soc_kwh=0.0,
        current_battery_w=0.0,
        dp_schedule_w=0.0,
        mode="zero_grid",
    )
    assert action["soc_percent"] == 0.0


def test_idle_is_not_held_at_a_sub_deadband_setpoint(battery_config):
    """Idle means 0 W even when the previous setpoint was inside the deadband."""
    controller = ZeroGridController(
        ZeroGridControllerConfig(deadband_w=200.0), battery_config
    )
    controller.reset_setpoint(150.0)

    action = controller.get_control_action(0.0, 5.0, 0.0, 0.0, "idle")

    assert action["target_power_w"] == 0.0


def test_soc_limit_stop_is_not_held_by_the_deadband(battery_config):
    """At max SoC a small leftover charge setpoint must drop to zero."""
    controller = ZeroGridController(
        ZeroGridControllerConfig(deadband_w=200.0), battery_config
    )
    controller.reset_setpoint(150.0)

    action = controller.get_control_action(
        -500.0, battery_config.max_soc_kwh, 0.0, 0.0, "zero_grid"
    )

    assert action["target_power_w"] == 0.0


@pytest.mark.parametrize("offset_w", [100.0, 0.0, -100.0])
def test_zero_grid_settles_at_the_offset(battery_config, offset_w):
    """The loop regulates the meter to the offset (positive = import)."""
    controller = ZeroGridController(
        ZeroGridControllerConfig(deadband_w=0.0, offset_w=offset_w), battery_config
    )
    load_w = 1000.0
    for _ in range(30):
        controller.get_control_action(
            current_grid_w=load_w + controller.last_target_w,
            current_soc_kwh=5.0,
            current_battery_w=0.0,
            dp_schedule_w=0.0,
            mode="zero_grid",
        )

    assert load_w + controller.last_target_w == pytest.approx(offset_w, abs=1.0)
