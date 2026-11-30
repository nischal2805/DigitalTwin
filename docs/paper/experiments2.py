"""Policy B: operator approves the AI recommendation, then escalates to planned maintenance when the AI raises an
emergency recommendation (risk >= 0.9). Run from backend/:  PYTHONPATH=. python ../docs/paper/experiments2.py"""
import json, os, tempfile
import numpy as np
os.environ["LLM_PROVIDER"] = "none"
from app import config
config.LLM_PROVIDER = "none"; config.DATA_DIR = type(config.DATA_DIR)(tempfile.mkdtemp())
from app.live import Live
from app.twin.physics import Twin
SC = {"S1": "R1", "S2": "CB", "S4": "R2", "S5": "F1"}
def run(seed, sc, asset, grade):
    lv = Live(); lv.twin = Twin(seed=seed, grade=grade, throughput=0.95)
    for _ in range(40): lv.tick()
    lv.inject({"scenario": sc}); dec = esc = False; rec0 = None
    for _ in range(300):
        lv.tick()
        al = [x for x in lv.alerts.values() if x["asset"] == asset and x["status"] == "open"]
        if al and not dec:
            r = lv.last["risks"][asset]
            from app.llm import service as llm
            rec0 = llm.recommend(asset, r, lv._suspect_sensor(r))
            try: lv.decide({"alert_id": al[0]["id"], "decision": "approve"})
            except ValueError: lv.decide({"alert_id": al[0]["id"], "decision": "modify", "action": "planned_maintenance"})
            dec = True
        if dec and not esc and lv.last["risks"][asset]["p"] >= 0.9 and lv.twin.h[asset] > 0 and lv.twin.state == "RUNNING":
            lv.do_action("planned_maintenance", asset); esc = True
        if lv.twin.failed[asset]: return {"failed": True, "rec": rec0, "esc": esc}
        if lv.impact["failures_prevented"] > 0: return {"failed": False, "rec": rec0, "esc": esc, "saved": lv.impact["avoided_downtime_min"]}
    return {"failed": False, "rec": rec0, "esc": esc, "saved": 0}
out = {}
for sc, a in SC.items():
    rs = [run(200 + s, sc, a, s % 3) for s in range(8)]
    out[sc] = {"asset": a, "n": 8, "prevented": sum(1 for r in rs if not r["failed"]), "failed": sum(1 for r in rs if r["failed"]),
               "escalated": sum(1 for r in rs if r["esc"]), "rec": rs[0]["rec"]}
    print(sc, out[sc], flush=True)
json.dump(out, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "experiments2.json"), "w"), indent=1)
