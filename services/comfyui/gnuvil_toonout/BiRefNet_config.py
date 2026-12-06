# Vendored from https://huggingface.co/ZhengPeng7/BiRefNet at commit e2bf8e4460fc8fa32bba5ea4d94b3233d367b0e4
# (MIT License, (c) 2024 ZhengPeng; see LICENSE-BiRefNet). Only the imports changed: transformers and
# timm are replaced by the small stand-ins in _compat.py, because ComfyUI ships transformers 5 and no timm.

from ._compat import PretrainedConfig

class BiRefNetConfig(PretrainedConfig):
    model_type = "SegformerForSemanticSegmentation"
    def __init__(
        self,
        bb_pretrained=False,
        **kwargs
    ):
        self.bb_pretrained = bb_pretrained
        super().__init__(**kwargs)
