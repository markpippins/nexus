# First WorkRequest proof — planner build plan

The plan is a structured planner output, not hand-written prose:

- Artifact: `docs/workrequest-first-proof-build-plan.json`
- Schema: `nexus.planner.build_plan.v1`
- Planner code: `python/tackle/planner_build_plan.py`, invoked from
  `python/tackle/planner.py --emit-build-plan`
- Source steering: planner agent record `f9ddc873-dc56-41c5-9ef6-7e54761c8da9`

Regenerate the artifact from the steering record with:

```bash
python3 python/tackle/planner.py --emit-build-plan \
  --steering-record f9ddc873-dc56-41c5-9ef6-7e54761c8da9 \
  --build-plan-output docs/workrequest-first-proof-build-plan.json
```
