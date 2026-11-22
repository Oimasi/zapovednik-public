"""Optional step 4: fine-tune a backbone with ArcFace on OUR horses (needs a GPU, ~20-40 min).

Honest split: for each horse with >=2 sessions one whole session goes to validation; the model
never sees validation sessions. Reports val top-1/top-5 BEFORE (zero-shot) and AFTER training on the
same split — that delta is the number to put on the slide.

python scripts/04_finetune.py --work work --backbone miewid --epochs 15
then: python scripts/02_embed.py --work work --backbones miewid --ckpt work/model/miewid_ft.pt --suffix _ft
      (the app picks up 'miewid_ft_*' embeddings automatically via fusion.json after 03_evaluate)
NB: after fine-tuning, the leave-one-session-out numbers from 03_evaluate for *_ft embeddings are
optimistic (the model saw those sessions). Quote the val numbers printed here instead.
Use --full to train on everything for the final demo model after you have measured on the split.
"""
import argparse
import math
import random
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import torch
import torch.nn as nn
import torch.nn.functional as F
from PIL import Image
from torch.utils.data import DataLoader, Dataset
from torchvision import transforms as T

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reid.backbones import SPECS, Backbone  # noqa: E402
from reid.matching import identity_scores, topk_hits  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--work", default="work")
ap.add_argument("--backbone", default="miewid")
ap.add_argument("--variant", default="masked")
ap.add_argument("--epochs", type=int, default=15)
ap.add_argument("--bs", type=int, default=24)
ap.add_argument("--lr", type=float, default=2e-5)
ap.add_argument("--head-lr", type=float, default=1e-3)
ap.add_argument("--margin", type=float, default=0.3)
ap.add_argument("--scale", type=float, default=30.0)
ap.add_argument("--full", action="store_true", help="учить на всех данных (для финальной демо-модели)")
ap.add_argument("--seed", type=int, default=0)
ap.add_argument("--split-manifest", default=None,
                help="manifest.csv с колонками path/split/target_verified/label_suspect: train = split==train, "
                     "val = split==val и target_verified==1; эпоха не выбирается по val (сохраняется последняя)")
ap.add_argument("--train-last", type=int, default=0, help="учить только последние N блоков (0 = весь backbone)")
ap.add_argument("--bg-aug", type=float, default=0.0,
                help="вероятность заменить фон (серую заливку masked-кропа) на размытый чужой кроп: против сдвига фона/даты")
ap.add_argument("--train-splits", nargs="+", default=["train"],
                help="релиз: --train-splits train val (тогда val-оценки нет; честная цифра — один раз на test)")
ap.add_argument("--bg-mix", action="store_true",
                help="фон бывает: размытый чужой кроп / сплошной случайный цвет / шум (а не только чужой кроп)")
ap.add_argument("--strong-color", action="store_true", help="сильнее ColorJitter/Grayscale: имитация сезонов и света")
ap.add_argument("--eval-last", action="store_true", help="оценка val только после последней эпохи (быстрее)")
a = ap.parse_args()
random.seed(a.seed), np.random.seed(a.seed), torch.manual_seed(a.seed)

work = Path(a.work)
crops = pd.read_csv(work / "crops.csv", keep_default_na=False)
crops = crops[crops.identity != ""].reset_index(drop=True)
col = f"{a.variant}_path"

# ---- split by session
rng = np.random.default_rng(a.seed)
val_sess = set()
if not a.full:
    for ident, g in crops.groupby("identity"):
        ss = sorted(set(g.session))
        if len(ss) >= 2:
            val_sess.add(ss[rng.integers(len(ss))])
if a.split_manifest:
    import unicodedata
    nfc = lambda s: unicodedata.normalize("NFC", s)  # noqa: E731
    man = pd.read_csv(a.split_manifest, keep_default_na=False)
    man = man[man.label_suspect.astype(str) == "0"]
    # пути crops.csv относительны корню проекта (data/raw/...), а манифеста — корню архива
    key = crops.path.str.replace(r"^.*?data/raw/", "", regex=True).map(nfc)
    split = dict(zip(man.path.map(nfc), man.split))
    verified = dict(zip(man.path.map(nfc), man.target_verified.astype(str)))
    sp = key.map(split)
    tr = crops[sp.isin(a.train_splits)].reset_index(drop=True)
    va = crops[(sp == "val") & (key.map(verified) == "1")].reset_index(drop=True)
    if "val" in a.train_splits:
        va = va.iloc[:0]  # val в обучении -> оценивать на нём нельзя
else:
    is_val = crops.session.isin(val_sess).to_numpy()
    tr, va = crops[~is_val].reset_index(drop=True), crops[is_val].reset_index(drop=True)
classes = sorted(set(tr.identity))
cls2i = {c: i for i, c in enumerate(classes)}
print(f"train crops {len(tr)} ({len(classes)} особей), val crops {len(va)}")

bb = Backbone(a.backbone)
bb.model.float()
bb.half = False
dev = bb.device
s = SPECS[a.backbone]["size"]
norm = T.Normalize(SPECS[a.backbone]["mean"], SPECS[a.backbone]["std"])
train_tf = T.Compose([
    T.RandomResizedCrop(s, scale=(0.6, 1.0), ratio=(0.75, 1.33), interpolation=T.InterpolationMode.BICUBIC),
    T.RandomApply([T.ColorJitter(0.4, 0.4, 0.3, 0.05) if a.strong_color else T.ColorJitter(0.25, 0.25, 0.15, 0.03)],
                  p=0.8),  # season / light changes
    T.RandomGrayscale(0.15 if a.strong_color else 0.05),
    T.RandomApply([T.GaussianBlur(5, (0.1, 2.0))], p=0.2),  # distant / blurry shots
    T.RandomRotation(8),
    T.ToTensor(), norm, T.RandomErasing(p=0.25, scale=(0.02, 0.12)),  # occlusion by grass/other horses
])  # no horizontal flip: left and right flanks of a horse are different "faces"


BG = np.array((124, 116, 104), np.int16)  # заливка фона в make_crops


def _open(path, side=640):
    """JPEG сразу декодируется уменьшенным (draft): без этого 4090 простаивает, ожидая CPU."""
    im = Image.open(path)
    im.draft("RGB", (side, side))
    im = im.convert("RGB")
    im.thumbnail((side, side))
    return im


class DS(Dataset):
    def __init__(self, df):
        self.p, self.y = df[col].tolist(), [cls2i[i] for i in df.identity]
        self.mp, self.rp = df["masked_path"].tolist(), df["raw_path"].tolist()

    def __len__(self):
        return len(self.p)

    def _bg_swap(self, i):
        from PIL import ImageFilter
        m = np.asarray(_open(self.mp[i])).astype(np.int16)
        bg = np.abs(m - BG).sum(2) < 36
        if bg.mean() < 0.05:  # маски нет (кроп без детекции) — менять нечего
            return None
        kind = random.random() if a.bg_mix else 0.0
        if kind < 0.6:
            o = _open(self.rp[random.randrange(len(self.rp))], 320)
            if random.random() < 0.5:
                o = o.transpose(Image.FLIP_LEFT_RIGHT)  # фон можно отражать, лошадь — нет
            o = np.asarray(o.resize((m.shape[1], m.shape[0])).filter(ImageFilter.GaussianBlur(random.uniform(0, 4))),
                           np.int16)
        elif kind < 0.8:
            o = np.broadcast_to(np.random.randint(0, 256, 3), m.shape).astype(np.int16)  # однотонный
        else:
            o = np.random.randint(0, 256, m.shape).astype(np.int16)  # шум
        out = m.copy()
        out[bg] = o[bg]
        return Image.fromarray(out.astype(np.uint8))

    def __getitem__(self, i):
        im = self._bg_swap(i) if a.bg_aug and random.random() < a.bg_aug else None
        return train_tf(im if im is not None else _open(self.p[i])), self.y[i]


class ArcFace(nn.Module):
    def __init__(self, d, n, m, s):
        super().__init__()
        self.W = nn.Parameter(torch.randn(n, d) * 0.01)
        self.m, self.s = m, s

    def forward(self, f, y):
        cos = F.linear(F.normalize(f), F.normalize(self.W)).clamp(-1 + 1e-7, 1 - 1e-7)
        th = torch.acos(cos)
        target = torch.cos(th + self.m)
        onehot = F.one_hot(y, cos.shape[1]).bool()
        logits = torch.where(onehot, target, cos) * self.s
        return F.cross_entropy(logits, y)


@torch.no_grad()
def evaluate_split():
    if len(va) == 0:
        return {}
    bb.model.eval()
    Eg = bb.embed([_open(p) for p in tr[col]], 32)
    Eq = bb.embed([_open(p) for p in va[col]], 32)
    ids = np.array(sorted(set(tr.identity)))
    S = identity_scores(Eq @ Eg.T, tr.identity.to_numpy(), ids)
    t = np.array([np.where(ids == i)[0][0] if i in set(ids) else -1 for i in va.identity])
    return topk_hits(S, t)


with torch.no_grad():
    dim = bb.forward_tensor(torch.zeros(1, 3, s, s, device=dev)).shape[1]
head = ArcFace(dim, len(classes), a.margin, a.scale).to(dev)
if a.train_last:
    blocks = bb.model.encoder.layer if hasattr(bb.model, "encoder") else bb.model.layers
    for p in bb.model.parameters():
        p.requires_grad = False
    for blk in list(blocks)[-a.train_last:]:
        for p in blk.parameters():
            p.requires_grad = True
    for n, p in bb.model.named_parameters():
        if n.startswith("layernorm") or n.startswith("norm"):
            p.requires_grad = True
    print("обучаемых параметров:", sum(p.numel() for p in bb.model.parameters() if p.requires_grad))
opt = torch.optim.AdamW([{"params": [p for p in bb.model.parameters() if p.requires_grad], "lr": a.lr},
                         {"params": head.parameters(), "lr": a.head_lr}], weight_decay=1e-4)
# fork: в Python 3.14 по умолчанию forkserver, а скрипт без __main__-guard (воркеры перезапустили бы его)
torch.set_num_threads(2)  # иначе главный процесс съедает все ядра, и воркерам загрузки не хватает CPU
dl = DataLoader(DS(tr), batch_size=a.bs, shuffle=True, num_workers=6, drop_last=True,
                multiprocessing_context="fork", worker_init_fn=lambda _: torch.set_num_threads(1),
                persistent_workers=True)
total = a.epochs * len(dl)
sched = torch.optim.lr_scheduler.LambdaLR(opt, lambda st: min(1.0, st / max(1, len(dl))) * 0.5 *
                                          (1 + math.cos(math.pi * st / total)))
scaler = (torch.amp.GradScaler if hasattr(torch.amp, "GradScaler") else torch.cuda.amp.GradScaler)(enabled=dev == "cuda")

base = {} if a.eval_last else evaluate_split()
print("zero-shot (до дообучения):", base)
best, out = base.get("top1", -1), work / "model" / f"{a.backbone}_ft.pt"
out.parent.mkdir(exist_ok=True)
for ep in range(a.epochs):
    bb.model.train()
    tot = 0
    for x, y in dl:
        x, y = x.to(dev), y.to(dev)
        with torch.autocast(device_type="cuda", dtype=torch.float16, enabled=dev == "cuda"):
            loss = head(bb.forward_tensor(x).float(), y)
        opt.zero_grad()
        scaler.scale(loss).backward()
        scaler.step(opt)
        scaler.update()
        sched.step()
        tot += loss.item()
    m = evaluate_split() if (not a.eval_last or ep == a.epochs - 1) else {}
    print(f"epoch {ep + 1}: loss {tot / len(dl):.3f}  val {m}")
    if a.full or a.split_manifest or m.get("top1", 0) > best:
        best = m.get("top1", best)
        torch.save({"backbone": bb.model.state_dict()}, out)
        print("  saved", out)
print(f"итог: zero-shot top1={base.get('top1')}, лучший после дообучения top1={best}")
