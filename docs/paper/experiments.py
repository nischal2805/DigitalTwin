"""Extra experiments for the paper. Run from backend/:  python ../docs/paper/experiments.py
Writes docs/paper/experiments.json"""
import json, sys, time, os, tempfile
import numpy as np, pandas as pd, lightgbm as lgb
from sklearn.metrics import average_precision_score, log_loss
from app import config
from app.ml.train import build_dataset, LGB_PARAMS, _ap_tiebreak
from app.ml.datagen import split_runs
from app.ml.features import FEATURES, KINDS
from app.ml.evaluate import event_metrics, static_flags
from app.engine.health import HealthEngine
from app.twin.physics import ASSET_IDS, ALL_TAGS, Twin
OUT = {}
R = lambda x: None if x is None else round(float(x), 4)

# ---------- A + B: dataset-level
df = build_dataset(config.N_RUNS, config.SEED)
sp = split_runs(config.N_RUNS, config.SEED)
tr, va, te = [df[df.run_id.isin(sp[k])].copy() for k in ("train", "val", "test")]
# Engine flags on test runs
for a in ASSET_IDS: te[f"eng_flag:{a}"] = False; te[f"eng_p:{a}"] = 0.0
for rid, g in te.groupby("run_id", sort=False):
    eng = HealthEngine(); ps = {a: [] for a in ASSET_IDS}
    for _, r in g.iterrows():
        vals = {k: r[k] for k in ALL_TAGS}; exp = {k: r["exp:" + k] for k in ALL_TAGS}
        o = eng.update(vals, exp)
        for a in ASSET_IDS: ps[a].append(o[a]["p"])
    for a in ASSET_IDS:
        te.loc[g.index, f"eng_p:{a}"] = ps[a]; te.loc[g.index, f"eng_flag:{a}"] = np.array(ps[a]) >= 0.5
levels = {}
for a in ASSET_IDS:
    v = te[te[f"valid:{a}"]]
    em = event_metrics(te, a, f"eng_flag:{a}")
    em["pr_auc"] = average_precision_score(v[f"y:{a}"], v[f"eng_p:{a}"])
    em.pop("leads"); levels[a] = em
OUT["engine"] = levels

def fit_eval(a, cols):
    trv, vav, tev = tr[tr[f"valid:{a}"]], va[va[f"valid:{a}"]], te[te[f"valid:{a}"]]
    pos = max(int(trv[f"y:{a}"].sum()), 1)
    clf = lgb.LGBMClassifier(**LGB_PARAMS, metric="None", scale_pos_weight=(len(trv) - pos) / pos, random_state=config.SEED)
    clf.fit(trv[cols], trv[f"y:{a}"], eval_set=[(vav[cols], vav[f"y:{a}"])], eval_metric=_ap_tiebreak,
            callbacks=[lgb.early_stopping(80, first_metric_only=True, verbose=False)])
    p_all = clf.predict_proba(te[cols])[:, 1]
    tt = te.copy(); tt["abl_flag"] = p_all >= 0.5
    em = event_metrics(tt, a, "abl_flag")
    return {"pr_auc": R(average_precision_score(tev[f"y:{a}"], clf.predict_proba(tev[cols])[:, 1])),
            "detection": em["detection_rate"], "median_lead": em["median_lead"], "fa_per_1000": R(em["false_alarms_per_1000"])}
abl = {}
for a in ASSET_IDS:
    allc = FEATURES[a]
    groups = {"raw": [c for c in allc if c.endswith("|raw")] + ["grade", "throughput", "slab_resid"],
              "raw+resid": [c for c in allc if c.endswith(("|raw", "|resid"))] + ["grade", "throughput", "slab_resid"],
              "no_slope": [c for c in allc if not c.endswith("|slope20")],
              "full": allc}
    abl[a] = {k: fit_eval(a, c) for k, c in groups.items()}
    print(a, abl[a], flush=True)
OUT["ablation"] = abl

# ---------- C: end-to-end scenarios
os.environ["LLM_PROVIDER"] = "none"; config.LLM_PROVIDER = "none"
config.DATA_DIR = type(config.DATA_DIR)(tempfile.mkdtemp())
from app.live import Live
SC = {"S1": "R1", "S2": "CB", "S4": "R2", "S5": "F1"}
def run(seed, sc, asset, grade, approve):
    lv = Live(); lv.twin = Twin(seed=seed, grade=grade, throughput=0.95)
    for _ in range(40): lv.tick()
    lv.inject({"scenario": sc}); t_inj = lv.twin.t; alert_t = fail_t = None; dec = False; prevented = False
    for _ in range(260):
        m = lv.tick()
        al = [x for x in lv.alerts.values() if x["asset"] == asset and x["status"] == "open"]
        if alert_t is None and any(x["asset"] == asset for x in lv.alerts.values()): alert_t = lv.twin.t
        if approve and al and not dec:
            try: lv.decide({"alert_id": al[0]["id"], "decision": "approve"}); dec = True
            except ValueError: lv.decide({"alert_id": al[0]["id"], "decision": "modify", "action": "planned_maintenance"}); dec = True
        if lv.twin.failed[asset]: fail_t = lv.twin.t; break
        if dec and lv.impact["failures_prevented"] > 0: prevented = True; break
    return {"inj": t_inj, "alert": alert_t, "fail": fail_t, "prevented": prevented}
scen = {}
for sc, a in SC.items():
    base = [run(200 + s, sc, a, s % 3, False) for s in range(8)]
    act = [run(200 + s, sc, a, s % 3, True) for s in range(8)]
    leads = [b["fail"] - b["alert"] for b in base if b["alert"] and b["fail"]]
    ttd = [b["alert"] - b["inj"] for b in base if b["alert"]]
    lead_fault = [b["fail"] - b["inj"] for b in base if b["fail"]]
    scen[sc] = {"asset": a, "n": 8, "alerted": sum(1 for b in base if b["alert"]), "failed_no_action": sum(1 for b in base if b["fail"]),
                "mean_lead_before_fail": R(np.mean(leads)) if leads else None, "min_lead": min(leads) if leads else None,
                "mean_inj_to_alert": R(np.mean(ttd)) if ttd else None, "mean_inj_to_fail": R(np.mean(lead_fault)) if lead_fault else None,
                "prevented_with_approval": sum(1 for b in act if b["prevented"]), "failed_with_approval": sum(1 for b in act if b["fail"])}
    print(sc, scen[sc], flush=True)
OUT["scenarios"] = scen

# ---------- D: latency + S3 + S6
lv = Live(); lat, tt = [], []
for _ in range(120):
    t0 = time.perf_counter(); lv.tick(); tt.append((time.perf_counter() - t0) * 1000); lat.append(lv.ml.last_latency_ms)
OUT["latency_ms"] = {"ml_mean": R(np.mean(lat[10:])), "ml_p95": R(np.percentile(lat[10:], 95)), "tick_mean": R(np.mean(tt[10:])), "tick_p95": R(np.percentile(tt[10:], 95))}
lv = Live()
for _ in range(40): lv.tick()
lv.inject({"scenario": "S6"}); seq = []
for _ in range(60):
    m = lv.tick(); seq.append((lv.twin.t, m["ai"]["level"]))
first2 = next(t for t, l in seq if l == 2); back1 = next(t for t, l in seq if t > first2 and l == 1)
OUT["s6"] = {"outage_ticks": 30, "fallback_tick": first2, "recovered_tick": back1, "inject_tick": 40}
lv = Live()
for _ in range(40): lv.tick()
lv.inject({"scenario": "S3"}); ms = [lv.tick() for _ in range(40)][15:]
OUT["s3"] = {"review_frac": R(np.mean([m["risks"]["R1"]["trust"]["review"] for m in ms])), "max_risk": R(max(m["risks"]["R1"]["p"] for m in ms)),
             "failed": lv.twin.failed["R1"]}
json.dump(OUT, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "experiments.json"), "w"), indent=1)
print("done")
