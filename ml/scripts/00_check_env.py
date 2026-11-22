"""Run TONIGHT on the machine you will use tomorrow: downloads all weights into the cache and checks
that each model runs. Hackathon Wi-Fi is slow — don't download 2 GB of weights at 9:05.

python scripts/00_check_env.py               # all
python scripts/00_check_env.py --skip dinov3 # if HF access to DINOv3 is not granted yet
"""
import argparse
import sys
import time
import traceback
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ap = argparse.ArgumentParser()
ap.add_argument("--skip", nargs="*", default=[])
a = ap.parse_args()

import torch  # noqa: E402

print("torch", torch.__version__, "cuda:", torch.cuda.is_available(),
      torch.cuda.get_device_name(0) if torch.cuda.is_available() else "")
img = Image.fromarray((np.random.rand(480, 640, 3) * 255).astype("uint8"))
ok = {}

if "yolo" not in a.skip:
    try:
        from reid.detect import HorseDetector
        t = time.time()
        HorseDetector()(img)
        ok["yolo11x-seg"] = f"ok {time.time() - t:.1f}s"
    except Exception as e:
        ok["yolo11x-seg"] = f"FAIL {e}"
        traceback.print_exc()

from reid.backbones import Backbone  # noqa: E402
for name in ["miewid", "mega", "dinov2", "dinov3"]:
    if name in a.skip:
        continue
    try:
        t = time.time()
        bb = Backbone(name)
        e = bb.embed([img, img.rotate(10)])
        ok[name] = f"ok dim={e.shape[1]} cos(img,rot)={float(e[0] @ e[1]):.3f} {time.time() - t:.1f}s"
        del bb
    except Exception as ex:
        ok[name] = f"FAIL {type(ex).__name__}: {str(ex)[:200]}"

if "local" not in a.skip:
    try:
        from reid.local import LocalMatcher
        lm = LocalMatcher()
        n = lm.score(img, img.rotate(5))
        ok["aliked+lightglue"] = f"ok matches={n:.0f}"
    except Exception as ex:
        ok["aliked+lightglue"] = f"FAIL {ex}"

print("\n=== ИТОГ ===")
for k, v in ok.items():
    print(f"{k:18s} {v}")
