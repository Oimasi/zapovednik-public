"""Global descriptors (one L2-normalised vector per crop).

  miewid  - conservationxlabs/miewid-msv3: trained specifically for animal re-ID (64 species, Wildbook).
  mega    - BVRA/MegaDescriptor-L-384: WildlifeDatasets foundation model for animal re-ID.
  dinov2  - facebook/dinov2-large: generic self-supervised features, strong zero-shot.
  dinov3  - facebook/dinov3-vitl16-pretrain-lvd1689m: GATED on HF — request access in advance!

Nobody knows in advance which one wins on Przewalski's horses: compute all, let evaluate.py decide,
then fuse. Fusion of several descriptors is almost always better than the best single one.
"""
from __future__ import annotations

import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image
from torchvision import transforms as T

IMNET_MEAN, IMNET_STD = (0.485, 0.456, 0.406), (0.229, 0.224, 0.225)

SPECS = {
    "miewid": dict(hf="conservationxlabs/miewid-msv3", size=440, mean=IMNET_MEAN, std=IMNET_STD),
    "mega": dict(hf="hf-hub:BVRA/MegaDescriptor-L-384", size=384, mean=(0.5, 0.5, 0.5), std=(0.5, 0.5, 0.5)),
    "dinov2": dict(hf="facebook/dinov2-large", size=448, mean=IMNET_MEAN, std=IMNET_STD),
    "dinov3": dict(hf="facebook/dinov3-vitl16-pretrain-lvd1689m", size=448, mean=IMNET_MEAN, std=IMNET_STD),
}


def pick_device():
    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


class Backbone:
    def __init__(self, name: str, device=None, ckpt: str | None = None):
        if name not in SPECS:
            raise ValueError(f"unknown backbone {name}; choose from {list(SPECS)}")
        self.name, self.spec = name, SPECS[name]
        self.device = device or pick_device()
        s = self.spec["size"]
        self.tf = T.Compose([T.Resize((s, s), interpolation=T.InterpolationMode.BICUBIC), T.ToTensor(),
                             T.Normalize(self.spec["mean"], self.spec["std"])])
        if name == "mega":
            import timm
            self.model = timm.create_model(self.spec["hf"], num_classes=0, pretrained=True)
        else:
            from transformers import AutoModel
            kw = dict(trust_remote_code=True) if name == "miewid" else {}
            self.model = AutoModel.from_pretrained(self.spec["hf"], **kw)
        if ckpt:  # fine-tuned weights from finetune.py
            sd = torch.load(ckpt, map_location="cpu")
            sd = sd.get("backbone", sd)
            missing, unexpected = self.model.load_state_dict(sd, strict=False)
            print(f"[{name}] loaded {ckpt}: missing={len(missing)} unexpected={len(unexpected)}")
        self.model.eval().to(self.device)
        self.half = self.device == "cuda"
        if self.half:
            self.model.half()

    def forward_tensor(self, x: torch.Tensor) -> torch.Tensor:
        """x: normalised batch -> (B, D) un-normalised features. Used by finetune.py too."""
        if self.name == "mega":
            return self.model(x)
        if self.name == "miewid":
            out = self.model(x)
            if isinstance(out, (tuple, list)):
                out = out[0]
            if hasattr(out, "pooler_output") and out.pooler_output is not None:
                out = out.pooler_output
            elif hasattr(out, "last_hidden_state"):
                out = out.last_hidden_state
            if out.ndim > 2:
                out = out.flatten(1)
            return out
        # DINO v2/v3: concat CLS token and mean of patch tokens (patch mean helps fine-grained re-ID)
        out = self.model(pixel_values=x)
        h = out.last_hidden_state
        n_reg = int(getattr(self.model.config, "num_register_tokens", 0) or 0)
        cls = out.pooler_output if getattr(out, "pooler_output", None) is not None else h[:, 0]
        patches = h[:, 1 + n_reg:]
        return torch.cat([cls, patches.mean(1)], dim=1)

    @torch.inference_mode()
    def embed(self, images: list[Image.Image], batch_size: int = 16, flip_tta: bool = False) -> np.ndarray:
        feats = []
        for i in range(0, len(images), batch_size):
            x = torch.stack([self.tf(im.convert("RGB")) for im in images[i:i + batch_size]]).to(self.device)
            if self.half:
                x = x.half()
            f = F.normalize(self.forward_tensor(x).float(), dim=-1)
            if flip_tta:
                f = F.normalize(f + F.normalize(self.forward_tensor(torch.flip(x, dims=[3])).float(), dim=-1), dim=-1)
            feats.append(f.cpu().numpy())
        return np.concatenate(feats).astype(np.float32) if feats else np.zeros((0, 1), np.float32)
