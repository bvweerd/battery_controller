# Glossary

**AC-coupled / DC-coupled**
:   Whether a PV array has its own inverter, or feeds the DC bus of the battery inverter. See
    [the configuration](configuration.md#ac-coupled-versus-dc-coupled).

**Arbitrage**
:   Storing energy when it is cheap and using it when it is expensive.

**Commitment filter**
:   Keeps an active charge or discharge for the rest of its price period.

**Cold-start curve**
:   The built-in consumption pattern used until your own is learned: about 3500 kWh a year,
    0.4 kW on average, with a morning and an evening peak.

**Degradation cost**
:   The price of battery wear per full cycle.

**DP (dynamic programming)**
:   The optimization method: it computes the best action for every time step and SoC, from the
    end of the horizon backwards. See [the algorithm](algorithm.md).

**Feed-in price**
:   What you receive for exported energy.

**GHI (global horizontal irradiance)**
:   Solar radiation on a horizontal surface, in W/m².

**Horizon**
:   The period the optimizer plans, up to 36 hours. It moves along with every run.

**Household load (gross load)**
:   Everything the house uses, from the grid, PV or the battery.

**Micro-cycle and oscillation filter**
:   Clean-up of the plan after the DP: very small blocks, and trades that do not cover their
    cost.

**Net load**
:   Household load minus PV.

**RTE (round-trip efficiency)**
:   Energy out divided by energy in over a full cycle. 90 % is about 94.87 % in each direction.

**Shadow price (λ)**
:   The value of one more kWh in the battery now. Available as **Shadow Price of Storage**.

**SoC (state of charge)**
:   How full the battery is, in % or kWh.

**Stand-down**
:   Holding the battery at 0 W because an input is missing. See
    [when the battery is stood down](inverter-control.md#when-the-battery-is-stood-down).

**Terminal condition**
:   The value given to energy left at the end of the horizon.

**Zero-grid control**
:   Real-time control that keeps the grid exchange near zero.
