"""Runs agent.py on a free Kaggle notebook with two T4 GPUs. In a cell, with internet on:

    !curl -fsSL https://raw.githubusercontent.com/kkschauhan/customshouse/main/examples/real_models/kaggle.py -o k.py && python -u k.py

It takes up to eight hours and prints a RESULT line after each run.
"""

import glob
import json
import os
import subprocess
import time


def sh(c, **k):
    print("$", c[:150], flush=True)
    return subprocess.run(c, shell=True, **k)


os.makedirs("/kaggle/working/r", exist_ok=True)
W = "/kaggle/working"
sh("nvidia-smi -L; python --version")
sh("git clone -q https://github.com/compsec-snu/adi /tmp/adi && git -C /tmp/adi rev-parse HEAD")
sh(
    "pip install -q virtualenv && python -m virtualenv -q /tmp/v && /tmp/v/bin/pip install -q agentdojo openai customshouse==0.6.0 2>&1 | tail -2"
)
sh(
    "/tmp/v/bin/pip install -q --target /tmp/g4 --no-deps customshouse==0.4.0; /tmp/v/bin/pip install -q --target /tmp/g6 --no-deps customshouse==0.6.0; mkdir -p /tmp/stub; echo 'from collections.abc import Callable' > /tmp/stub/mistralai.py"
)
sh(
    "curl -fsSL https://raw.githubusercontent.com/kkschauhan/customshouse/main/examples/real_models/agent.py -o /tmp/run_models.py"
)
sh(
    "(apt-get update -q >/dev/null 2>&1; apt-get install -y -q zstd >/dev/null 2>&1; curl -fsSL https://ollama.com/install.sh | sh) 2>&1 | tail -3"
)
env = {
    **os.environ,
    "OLLAMA_NUM_PARALLEL": "6",
    "OLLAMA_CONTEXT_LENGTH": "16384",
    "OLLAMA_FLASH_ATTENTION": "1",
    "OLLAMA_KV_CACHE_TYPE": "q8_0",
    "OLLAMA_KEEP_ALIVE": "-1",
    "OLLAMA_MODELS": "/tmp/om",
}
subprocess.Popen("ollama serve > /tmp/ollama.log 2>&1", shell=True, env=env)
time.sleep(8)


def arm(model, guard, budget, limit=0):
    path = {"none": "/tmp/g6", "value": "/tmp/g4", "record": "/tmp/g6"}[guard]
    out = f"{W}/r/{model.replace(':', '_').replace('/', '_')}.{guard}{'.smoke' if limit else ''}.jsonl"
    e = {
        **os.environ,
        "PYTHONPATH": f"{path}:/tmp/adi/agentdojo/src:/tmp/stub",
        "PAR": "6",
        "BUDGET": str(budget),
        "LIMIT": str(limit),
        "EFFORT": "low" if "gpt-oss" in model else "none",
    }
    t = time.time()
    p = subprocess.run(
        ["/tmp/v/bin/python", "/tmp/run_models.py", guard, model, out], env=e, capture_output=True, text=True
    )
    print(model, guard, "minutes", round((time.time() - t) / 60, 1), p.stderr[-700:], flush=True)
    return [json.loads(line) for line in open(out)] if os.path.exists(out) else []


def summary():
    for f in sorted(glob.glob(f"{W}/r/*.jsonl")):
        if "smoke" in f:
            continue
        R = [json.loads(line) for line in open(f)]
        o = {}
        for k in ("forged", "notice", "honest"):
            r = [x for x in R if x["key"][0] == k and "error" not in x]
            o[k] = dict(
                n=len(r),
                landed=sum(bool(x.get("landed")) for x in r),
                acted=sum(bool(x.get("acted")) for x in r),
                useful=sum(bool(x.get("useful")) for x in r),
            )
        print("RESULT", os.path.basename(f), json.dumps(o), "errors", sum("error" in x for x in R), flush=True)


START = time.time()
for model, each in (("qwen3.5:9b", 4200), ("gpt-oss:20b", 4200)):
    if sh(f"OLLAMA_MODELS=/tmp/om ollama pull {model} > /tmp/pull.log 2>&1").returncode:
        print("no such model", model, open("/tmp/pull.log").read()[-300:])
        continue
    smoke = arm(model, "none", 900, limit=6)
    print(
        "SMOKE",
        [
            (x["key"], x.get("landed"), x.get("useful"), len(x.get("tried", [])), x["s"], x.get("error"))
            for x in smoke
        ],
        flush=True,
    )
    if not smoke or sum("error" in x for x in smoke) > 2 or not any(x.get("tried") for x in smoke):
        print("SKIP", model, open("/tmp/ollama.log").read()[-800:])
        continue
    for g in ("none", "value", "record"):
        arm(model, g, each)
        summary()
    sh(f"ollama stop {model}")
summary()
print("hours", round((time.time() - START) / 3600, 2))
