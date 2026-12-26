# Thermal-Throttling Collective Cascade & Useful Capacity per Facility MW

`cooling/thermal_goodput.py` extends `cooling-pue-ladder` from facility PUE alone to coherent-cluster useful capacity (`useful_accelerators_per_facility_mw`).

## Why PUE Alone Misleads at 72–150+ kW/Rack
- High-density coherent racks add CDU pumping and chiller auxiliary power (`cdu_aux_fraction_of_it`) to facility power.
- When an ambient temperature excursion or CDU pump failover pushes a subset of racks above their thermal ceiling, clock throttling cascades across the synchronous collective training gang (`NVLink` / `InfiniBand` / `ICI`).
- Multi-site inventories, undated provenance, and counts exceeding `max_accelerators_per_fabric` are refused fail-closed.

## Run

```bash
python3 -m unittest discover -s tests -p 'test_thermal_goodput.py' -v
```

All outputs are labelled `SIMULATED`; cooling ceilings are dated `ASSUMPTION` parameters.
