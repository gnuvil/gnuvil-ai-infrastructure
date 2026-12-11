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


def dinov2_names(sd, expected):
    """Checkpoints saved with older transformers name DINOv2 weights attention.attention.query/key/value,
    attention.output.dense and a fused SwiGLU mlp.weights_in/weights_out; newer transformers expect
    q_proj/k_proj/v_proj/o_proj and gate_proj/up_proj/down_proj. Rename (and split the fused projection)
    only when the module really expects the new names."""
    expected = set(expected)
    if not any(".attention.attention.query." in k for k in sd) or not any(".attention.q_proj." in k for k in expected):
        return sd
    out = {}
    for key, value in sd.items():
        if ".mlp.weights_in." in key:
            gate, up = value.chunk(2, dim=0)          # old forward: silu(x1) * x2 with x1, x2 = chunk(2)
            out[key.replace(".mlp.weights_in.", ".mlp.gate_proj.")] = gate
            out[key.replace(".mlp.weights_in.", ".mlp.up_proj.")] = up
            continue
        for old, new in ((".attention.attention.query.", ".attention.q_proj."),
                         (".attention.attention.key.", ".attention.k_proj."),
                         (".attention.attention.value.", ".attention.v_proj."),
                         (".attention.output.dense.", ".attention.o_proj."),
                         (".mlp.weights_out.", ".mlp.down_proj.")):
            key = key.replace(old, new)
        out[key] = value
    return out


def patch_hunyuan20_shape():
    """Same idea for the Hunyuan3D 2.0 line (hy3dgen, used by Hunyuan3D-2mv): the upstream loader reads the
    4.9 GB safetensors into RAM and builds the 1.1B DiT + VAE + DINOv2 in fp32 on the CPU (~11 GB: OOM in an
    11 GB container). Here the weights go straight to the GPU and every module is built there in fp16."""
    from hy3dgen.shapegen.pipelines import Hunyuan3DDiTPipeline as P, instantiate_from_config, logger

    def from_single_file(cls, ckpt_path, config_path, device="cuda", dtype=torch.float16, use_safetensors=None, **kwargs):
        with open(config_path) as f:
            config = yaml.safe_load(f)
        if use_safetensors:
            ckpt_path = ckpt_path.replace(".ckpt", ".safetensors")
        logger.info(f"[bitda lowmem] {ckpt_path} -> {device}")
        if use_safetensors:
            import safetensors.torch
            flat = safetensors.torch.load_file(ckpt_path, device=device)
            ckpt = {}
            for key, value in flat.items():
                name = key.split(".")[0]
                ckpt.setdefault(name, {})[key[len(name) + 1:]] = value
            del flat
        else:
            ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=True, mmap=True)

        def build(cfg, sd, strict=True):
            with on_gpu(dtype, device):
                m = instantiate_from_config(cfg)
            if sd is not None:
                m.load_state_dict(dinov2_names(sd, m.state_dict().keys()), strict=strict)
            return m
        model = build(config["model"], ckpt.pop("model"))
        vae = build(config["vae"], ckpt.pop("vae"), strict=False)
        conditioner = build(config["conditioner"], ckpt.pop("conditioner", None))
        del ckpt
        torch.cuda.empty_cache()
        image_processor = instantiate_from_config(config["image_processor"])
        scheduler = instantiate_from_config(config["scheduler"])
        kw = dict(vae=vae, model=model, scheduler=scheduler, conditioner=conditioner,
                  image_processor=image_processor, device=device, dtype=dtype)
        kw.update(kwargs)
        return cls(**kw)
    P.from_single_file = classmethod(from_single_file)
