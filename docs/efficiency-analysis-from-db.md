# Verifying a curve with your own data

The integration measures two things for each battery. They answer different questions:

| Metric | Measures | Where |
|---|---|---|
| **Dispatch fidelity** | Delivered ÷ commanded energy, on the AC side: does the battery do what it is told? | `dispatch_fidelity` attribute of the calibration sensors |
| **Efficiency correction** | SoC change ÷ planned SoC change: does the curve match? | *Charge / Discharge Efficiency Correction* sensors per battery |

## Reading the corrections

Never judge one direction on its own. Look at the product:

```
measured RTE ≈ curve RTE × charge_correction × discharge_correction
```

Several causes push the two directions apart, and cancel in the product:

- a configured capacity larger than the real one;
- a battery that charges and discharges with different efficiency, on a symmetric curve;
- a SoC estimate of the BMS that drifts with the direction, common on LFP.

A correction at its upper limit (`1.05`) makes the product a lower bound.

| Finding | Meaning | Action |
|---|---|---|
| Product below 1 | Round trip worse than the curve | Lower the curve by that factor, divided over both directions |
| Product about 1, charge well above discharge | Capacity, asymmetry or SoC drift | Do a full discharge test before changing the capacity |
| Fidelity 0.94–1.0 | Follows its commands | None |
| Charge fidelity about 0.89 above 90 % SoC | Taper near full | Normal for LFP; fill in the [derating fields](configuration.md#soc-dependent-power-derating) |

**Full discharge test:** discharge at constant power from 100 % to the minimum SoC. Divide the
energy on the discharge counter by the efficiency at that power, and compare with the SoC
drop.

## Measured results

Fidelity in September 2026, one Marstek Venus A:

| Direction | SoC | Fidelity |
|---|---|---|
| discharge | 10–90 % | 0.91–0.94, independent of SoC |
| charge | 10–80 % | 0.99 |
| charge | above 90 % | 0.89 |

Corrections in October 2026, two Venus A units on a curve that was 4.92 % too high:

| Battery | charge | discharge | product |
|---|---:|---:|---:|
| Marstek 1 | 1.050 (at the limit) | 0.838 | ≥ 0.88 |
| Marstek 2 | 0.960 | 0.945 | 0.91 |

The round trip was therefore 9–12 % below that curve, at 80–82 %, which is the
[published Venus A curve](efficiency-curves.md#marstek-venus-a). The difference between the
directions on Marstek 1 is specific to that unit, since Marstek 2 is the same model.

## Fidelity per SoC band from the recorder

The attribute gives one number. For a breakdown, query the hourly statistics in
`home-assistant_v2.db`. Replace the four entity IDs and the date:

```sql
WITH s AS (
    SELECT m.statistic_id AS id, st.start_ts, st.mean, st.sum
    FROM statistics st JOIN statistics_meta m ON m.id = st.metadata_id
    WHERE st.start_ts >= strftime('%s', '2026-08-01')
),
hourly AS (
    SELECT sp.start_ts, sp.mean AS setpoint_w, soc.mean AS soc_pct,
           dis.sum - LAG(dis.sum) OVER (ORDER BY sp.start_ts) AS dis_kwh,
           chg.sum - LAG(chg.sum) OVER (ORDER BY sp.start_ts) AS chg_kwh
    FROM s sp
    JOIN s soc ON soc.start_ts = sp.start_ts AND soc.id = 'sensor.battery_soc'
    JOIN s dis ON dis.start_ts = sp.start_ts AND dis.id = 'sensor.battery_discharged'
    JOIN s chg ON chg.start_ts = sp.start_ts AND chg.id = 'sensor.battery_charged'
    WHERE sp.id = 'sensor.battery_controller_battery_setpoint_my_battery'
)
SELECT CASE WHEN setpoint_w > 0 THEN 'discharge' ELSE 'charge' END AS direction,
       CAST(soc_pct / 10 AS INT) * 10 AS soc_band,
       COUNT(*) AS hours,
       ROUND(AVG(CASE WHEN setpoint_w > 0 THEN dis_kwh ELSE chg_kwh END
                 / (ABS(setpoint_w) / 1000.0)), 3) AS fidelity
FROM hourly
WHERE ABS(setpoint_w) > 300
  AND CASE WHEN setpoint_w > 0 THEN dis_kwh ELSE chg_kwh END > 0.01
GROUP BY direction, soc_band
ORDER BY direction, soc_band;
```

The setpoint is an hourly mean, so expect errors of about 5 %. Hours missing from one of the
sensors distort the hour after them.
