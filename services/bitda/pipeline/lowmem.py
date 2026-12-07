"""Low-RAM model loading for the 15 GB VM: mmap the checkpoint and build modules straight on the GPU in fp16,
so no full fp32 copy of a multi-billion-parameter model ever sits in CPU RAM."""
import contextlib, os, torch, yaml

@contextlib.contextmanager
def on_gpu(dtype=torch.float16, device="cuda"):
    prev = torch.get_default_dtype()
    torch.set_default_dtype(dtype)
    try:
        with torch.device(device):
            yield
    finally:
        torch.set_default_dtype(prev)

def patch_hunyuan21_shape():
    """Replace Hunyuan3DDiTFlowMatchingPipeline.from_single_file with an mmap + build-on-GPU version."""
    from hy3dshape.pipelines import Hunyuan3DDiTFlowMatchingPipeline as P
    from hy3dshape.utils import logger
    from hy3dshape.pipelines import instantiate_from_config

    def from_single_file(cls, ckpt_path, config_path, device="cuda", dtype=torch.float16, use_safetensors=None, **kwargs):
        with open(config_path) as f:
            config = yaml.safe_load(f)
        logger.info(f"[bitda lowmem] mmap {ckpt_path}")
        ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=True, mmap=True)
        def build(cfg, sd, strict=True):
            with on_gpu(dtype, device):
                m = instantiate_from_config(cfg)
            if sd is not None:
                m.load_state_dict(sd, strict=strict)
            return m
        model = build(config["model"], ckpt["model"])
        vae = build(config["vae"], ckpt["vae"], strict=False)
        conditioner = build(config["conditioner"], ckpt.get("conditioner"))
        del ckpt
        image_processor = instantiate_from_config(config["image_processor"])
        scheduler = instantiate_from_config(config["scheduler"])
        kw = dict(vae=vae, model=model, scheduler=scheduler, conditioner=conditioner,
                  image_processor=image_processor, device=device, dtype=dtype)
        kw.update(kwargs)
        return cls(**kw)
    P.from_single_file = classmethod(from_single_file)
