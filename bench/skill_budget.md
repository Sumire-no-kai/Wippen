# How much can a description budget save?

Decision rule recorded before the measurement, 2026-12-30. Try a
2,048-byte budget for complete descriptions, keeping every name.
Consider it only if the loader shrinks by at least 25% at 50 and 200
skills, all sizes preserve every name and collision winner, at least
95% of description probes select the right skill immediately, and the
mean extra load count per description probe is at most one. Reject a
startup increase over 20% at 200 entries.

## Method

Run `python -m bench.skill_budget`. Generate short English and Chinese
descriptions and one duplicate name in a higher-priority directory.
Use [SkillCatalog](../wippen/tools/extensions.py) and its real loader.
Keep sorted descriptions through the last one that fits. Later rows
show names only. The enum remains intact. Size is the UTF-8 length of
compact JSON for the loader's name, description and parameters. Startup
runs from catalog construction through rendering the definition.
Alternate the order and take nine timings per variant.

Try every exact name and a distinctive literal from each description.
A description probe needs a single correct visible match to count as
immediate. For a miss, try hidden entries in enum order, charging one
extra load for each wrong body. Read each real body once and reuse it
for these independent cold-lookup simulations. Verify the local bundle
wins the collision.

## Results

Measured on 2026-12-30 at 6b802f7 on an idle machine, macOS arm64, Python 3.13. Entries
give **full / limited** values. Extra loads are per description probe,
including probes with no extra reads.

| Skills | Bytes | Median startup (ms) | Immediate description hits | Mean extra loads |
|---:|---:|---:|---:|---:|
| 10 | 1,345 / 1,345 | 1.73 / 1.74 | 10 / 10 | 0 / 0 |
| 50 | 5,925 / 3,650 | 7.73 / 7.85 | 50 / 24 | 0 / 6.5 |
| 200 | 23,100 / 7,700 | 30.37 / 30.17 | 200 / 24 | 0 / 77 |

Every name remained available, including the local override. All
description probes eventually resolved. At 200 skills the smaller
listing saved two thirds of the bytes but left only 12% of description
probes immediately answerable. Keep full descriptions. Both variants
read the same metadata, so small startup differences can reflect timing
noise. These probes test information available for selection. They do
not predict model accuracy or how many calls a model would make.
