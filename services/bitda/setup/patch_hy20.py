"""Hunyuan3D-2 paint UNet loader for the 15 GB VM: build on the GPU in the target dtype and read
safetensors straight to the GPU (upstream builds fp32 on CPU and torch.loads a .bin we did not download). Idempotent."""
import pathlib
PATHS = [pathlib.Path("/srv/ai-data/bitda/repos/Hunyuan3D-2/hy3dgen/texgen/hunyuanpaint/unet/modules.py"),
         # diffusers actually loads the copy shipped inside the HF model folder
         pathlib.Path("/srv/ai-data/bitda/models/hunyuan3d-2/hunyuan3d-paint-v2-0/unet/modules.py")]
old = """        unet = UNet2DConditionModel(**config)
        unet = UNet2p5DConditionModel(unet)
        unet_ckpt = torch.load(unet_ckpt_path, map_location='cpu', weights_only=True)
        unet.load_state_dict(unet_ckpt, strict=True)
        unet = unet.to(torch_dtype)
        return unet"""
new = """        # bitda: build on the GPU in the target dtype, read weights straight to the GPU (low CPU RAM)
        dev = 'cuda' if torch.cuda.is_available() else 'cpu'
        prev_dtype = torch.get_default_dtype()
        torch.set_default_dtype(torch_dtype)
        try:
            with torch.device(dev):
                unet = UNet2DConditionModel(**config)
                unet = UNet2p5DConditionModel(unet)
        finally:
            torch.set_default_dtype(prev_dtype)
        st_path = os.path.join(pretrained_model_name_or_path, 'diffusion_pytorch_model.safetensors')
        if os.path.exists(st_path):
            import safetensors.torch
            unet_ckpt = safetensors.torch.load_file(st_path, device=dev)
        else:
            unet_ckpt = torch.load(unet_ckpt_path, map_location=dev, weights_only=True, mmap=True)
        unet.load_state_dict(unet_ckpt, strict=True)
        del unet_ckpt
        unet = unet.to(torch_dtype)
        return unet"""
for p in PATHS:
    s = p.read_text()
    if "bitda: build on the GPU" in s:
        print("already patched", p)
    else:
        assert old in s, f"upstream code changed: {p}"
        p.write_text(s.replace(old, new)); print("patched", p)
