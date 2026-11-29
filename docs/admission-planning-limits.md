# Admission is a planning calculation

`cooling.admission.admit` returns ADMIT, STAGGER or DENY under declared model
inputs. Its facility-power calculation uses the ladder's PUE, whose synthetic
climate archetypes describe the **fraction of a year** with free cooling.
This climate-average planning value is not a measurement or forecast of PUE
at the proposed start time. A finite, internally consistent ADMIT result does
not establish instantaneous peak electrical safety or authorize equipment use.

## A reproducible assumption check

Consider 80 running racks and a proposed 25-rack start, each at 100 kW/rack,
in an 11 MW hall. The default temperate, evaporative direct-to-chip rung has
PUE 1.0375. Its modeled 105-rack total is 10.89375 MW, so the start is ADMIT.
Without free cooling, that same rung's floor plus mechanical penalty gives
PUE 1.18 and 12.39 MW. That modeled total exceeds the hall feed.

| Synthetic configuration | Total facility MW after start | Hall feed MW | Verdict |
| --- | ---: | ---: | --- |
| Default climate-average PUE | 10.89375 | 11 | ADMIT |
| Economizer disabled explicitly | 12.39 | 11 | DENY |
| Same disabled economizer, larger declared feed | 12.39 | 13 | ADMIT |

Run from the repository root with the standard library only:

```sh
python - <<'PYTHON'
from dataclasses import replace
from math import isclose
from cooling.admission import Hall, Feeder, Start, admit
from cooling.ladder import rung

hall = Hall('h', 'f', rung('direct-to-chip'), 100, 80, 11)
start = Start('synthetic-example', {'h': 25})
feeders = {'f': Feeder('f', 100, 100)}
no_economizer = replace(
    hall, rung=replace(hall.rung, economizer_capable=False))
more_feed = replace(no_economizer, feed_mw=13)

for label, candidate, expected_mw, expected_verdict in (
    ('climate-average', hall, 10.89375, 'ADMIT'),
    ('no-economizer', no_economizer, 12.39, 'DENY'),
    ('larger-declared-feed', more_feed, 12.39, 'ADMIT'),
):
    result = admit(start, {'h': candidate}, feeders)
    total = candidate.facility_mw(105)
    assert isclose(total, expected_mw)
    assert result.verdict == expected_verdict
    print(label, f'{total:.5f} MW', result.verdict)
PYTHON
```

The disabled-economizer configuration is an explicit synthetic counterfactual,
not a new default, measured worst-hour envelope, or operational policy. The
larger feed is another declared scenario, not a claim that an existing feed can
be upgraded. The 100 MW feeder limits keep this example focused on hall
headroom; they are not facility specifications.

## Keep the boundaries separate

Hall running racks consume that hall's feed. Optional `running_mw` instead
represents other load on the shared feeder from halls outside the supplied
hall mapping; it consumes the feeder ceiling, not an arbitrary named hall's
feed. The feeder's incremental step limit remains separate from its steady
ceiling. Staggering cannot repair a steady capacity shortfall.

These arithmetic contracts do not supply plant measurements, telemetry
freshness, transient behavior, worst-hour thermal conditions or live capacity
reservations. Operational admission would need an explicitly justified current
or conservative power envelope and the facility's protective controls. This
example selects neither and changes no formulas, defaults or runtime authority.
