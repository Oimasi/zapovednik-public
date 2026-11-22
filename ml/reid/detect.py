"""Horse detection + instance segmentation with Ultralytics YOLO (COCO-pretrained).

Each detected horse becomes a *crop* — the unit we identify. Two versions are saved:
  crops/raw/<crop_id>.jpg     - tight box + padding
  crops/masked/<crop_id>.jpg  - same box, background replaced with neutral grey
Masked crops stop the model from "recognising" the background (same pasture, same fence),
which otherwise inflates accuracy on burst photos and breaks on new locations.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

# COCO ids. Przewalski's horses are sometimes classified as cow/sheep/zebra (stocky body,
# dun coat, leg stripes) — we accept those classes too and treat everything as "horse".
COCO_ANIMAL_IDS = [17, 18, 19, 22]  # horse, sheep, cow, zebra


@dataclass
class Detection:
    box: tuple[int, int, int, int]  # x1, y1, x2, y2 in original image pixels
    conf: float
    cls: int
    mask: np.ndarray | None  # HxW bool in original image size


def load_rgb(path) -> Image.Image:
    im = Image.open(path)
    im = ImageOps.exif_transpose(im)
    return im.convert("RGB")


class HorseDetector:
    def __init__(self, weights: str = "yolo11x-seg.pt", conf: float = 0.25, device=None, imgsz: int = 1280):
        from ultralytics import YOLO
        self.model = YOLO(weights)
        self.conf = conf
        self.device = device
        self.imgsz = imgsz

    def __call__(self, img: Image.Image, min_rel_area: float = 0.002) -> list[Detection]:
        bgr = np.ascontiguousarray(np.asarray(img)[:, :, ::-1])
        res = self.model.predict(bgr, classes=COCO_ANIMAL_IDS, conf=self.conf,
                                 imgsz=self.imgsz, retina_masks=True, verbose=False, device=self.device)[0]
        W, H = img.size
        dets = []
        if res.boxes is None or len(res.boxes) == 0:
            return dets
        boxes = res.boxes.xyxy.cpu().numpy()
        confs = res.boxes.conf.cpu().numpy()
        clss = res.boxes.cls.cpu().numpy().astype(int)
        masks = res.masks.data.cpu().numpy() > 0.5 if res.masks is not None else [None] * len(boxes)
        for b, c, k, m in zip(boxes, confs, clss, masks):
            x1, y1, x2, y2 = [int(round(v)) for v in b]
            if (x2 - x1) * (y2 - y1) < min_rel_area * W * H:
                continue
            if m is not None and m.shape != (H, W):
                m = np.asarray(Image.fromarray(m.astype(np.uint8) * 255).resize((W, H))) > 127
            dets.append(Detection((x1, y1, x2, y2), float(c), int(k), m))
        dets.sort(key=lambda d: -(d.box[2] - d.box[0]) * (d.box[3] - d.box[1]))
        return _nms_merge(dets)

    def multiscale(self, img: Image.Image, sizes=(1280, 640)) -> list[Detection]:
        """Крупная лошадь во весь кадр на 1280 находится неуверенно и частично (рамка без крупа, маска обрезана
        по рамке), на 640 — целиком; мелкие лошади в группе — наоборот. Берём оба масштаба и сливаем."""
        old, out = self.imgsz, []
        try:
            for s in sizes:
                self.imgsz = s
                out += self(img)
        finally:
            self.imgsz = old
        return merge_scales(out)


def _contain(a, b):
    """Доля площади рамки a внутри рамки b."""
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    area = (a[2] - a[0]) * (a[3] - a[1])
    return ix * iy / area if area > 0 else 0.0


def merge_scales(dets, iou_thr=0.5, contain_thr=0.7):
    """Самая уверенная детекция побеждает; дубль (IoU) или часть той же лошади (рамка почти целиком внутри
    более уверенной) отбрасывается — так одна лошадь не становится «несколькими»."""
    keep = []
    for d in sorted(dets, key=lambda d: -d.conf):
        if all(_iou(d.box, k.box) < iou_thr and _contain(d.box, k.box) < contain_thr for k in keep):
            keep.append(d)
    keep.sort(key=lambda d: -(d.box[2] - d.box[0]) * (d.box[3] - d.box[1]))
    return keep


def _iou(a, b):
    ix1, iy1, ix2, iy2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / ua if ua > 0 else 0.0


def _nms_merge(dets, thr=0.7):
    """Cross-class NMS (the same horse may be detected as horse AND cow)."""
    keep = []
    for d in sorted(dets, key=lambda d: -d.conf):
        if all(_iou(d.box, k.box) < thr for k in keep):
            keep.append(d)
    keep.sort(key=lambda d: -(d.box[2] - d.box[0]) * (d.box[3] - d.box[1]))
    return keep


def make_crops(img: Image.Image, det: Detection | None, pad: float = 0.08, max_side: int = 1024,
               bg=(124, 116, 104)):
    """Return (raw_crop, masked_crop). det=None -> whole image."""
    W, H = img.size
    if det is None:
        raw = img.copy()
        raw.thumbnail((max_side, max_side))
        return raw, raw.copy()
    x1, y1, x2, y2 = det.box
    pw, ph = int((x2 - x1) * pad), int((y2 - y1) * pad)
    x1, y1, x2, y2 = max(0, x1 - pw), max(0, y1 - ph), min(W, x2 + pw), min(H, y2 + ph)
    raw = img.crop((x1, y1, x2, y2))
    if det.mask is not None:
        m = det.mask[y1:y2, x1:x2]
        # dilate the mask a bit so that mane/tail edges survive
        try:
            import cv2
            k = max(3, int(0.02 * max(m.shape)) | 1)
            m = cv2.dilate(m.astype(np.uint8), np.ones((k, k), np.uint8)) > 0
        except Exception:
            pass
        arr = np.asarray(raw).copy()
        arr[~m] = bg
        masked = Image.fromarray(arr)
    else:
        masked = raw.copy()
    for im in (raw, masked):
        im.thumbnail((max_side, max_side))
    return raw, masked


def draw_detections(img: Image.Image, dets: list[Detection], selected: int | None = None) -> Image.Image:
    """Numbered boxes for the UI (group photos: user picks which horse is meant)."""
    from PIL import ImageDraw, ImageFont
    out = img.copy()
    d = ImageDraw.Draw(out)
    lw = max(2, int(0.004 * max(img.size)))
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", max(16, int(0.03 * max(img.size))))
    except Exception:
        font = ImageFont.load_default()
    for i, det in enumerate(dets):
        col = (255, 60, 60) if i == selected else (255, 210, 0)
        d.rectangle(det.box, outline=col, width=lw * (2 if i == selected else 1))
        d.text((det.box[0] + lw * 2, det.box[1] + lw), str(i + 1), fill=col, font=font,
               stroke_width=2, stroke_fill=(0, 0, 0))
    return out


def save_jpg(im: Image.Image, path: Path, q: int = 92):
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, quality=q)
