"""Make SkinTokens run on a V100 (sm_70): no flash-attn, no bf16. Idempotent."""
import pathlib, re, site, sys
repo = pathlib.Path("/bitda/repos/SkinTokens")
def sub(rel, pattern, repl, count=0):
    p = repo / rel
    s = p.read_text()
    n = re.sub(pattern, repl, s, count=count)
    if n != s:
        p.write_text(n); print("patched", rel, pattern)
# fp32 everywhere bf16 was hard-coded (V100 has no bf16 tensor cores; the LLM is only 0.6B)
for rel in ["src/model/tokenrig.py", "src/model/skin_vae_model.py", "src/server/spec.py"]:
    sub(rel, r"torch\.bfloat16", "torch.float32")
# SDPA instead of FlashAttention-2 for the Qwen3 decoder
for rel in ["src/model/tokenrig.py", "src/server/spec.py"]:
    sub(rel, r'"flash_attention_2"', '"sdpa"')
# allow the memory-efficient SDPA kernel (the only fast one on sm_70)
sub("src/model/michelangelo/models/modules/transformer_blocks.py", r"enable_mem_efficient=False", "enable_mem_efficient=True")
# generation length: winged/tailed characters need more skeleton tokens than the 2048 default
sub("demo.py", r"max_length=2048,", 'max_length=int(os.environ.get("BITDA_MAXLEN", "2048")),')
# flash_attn shim: the repo falls back to flash_attn.flash_attn_interface when FA3 is absent
sp = pathlib.Path(site.getsitepackages()[0]) / "flash_attn"
sp.mkdir(exist_ok=True)
(sp / "__init__.py").write_text('__version__ = "0.0.0-sdpa-shim"\n')
(sp / "flash_attn_interface.py").write_text('''"""SDPA stand-in for flash_attn_func on GPUs without FlashAttention (bitda, V100)."""
import torch.nn.functional as F
def flash_attn_func(q, k, v, dropout_p=0.0, softmax_scale=None, causal=False, **_):
    # flash-attn layout (B, L, H, D) -> SDPA layout (B, H, L, D)
    q, k, v = (t.transpose(1, 2) for t in (q, k, v))
    if k.shape[1] != q.shape[1]:
        r = q.shape[1] // k.shape[1]
        k, v = k.repeat_interleave(r, dim=1), v.repeat_interleave(r, dim=1)
    dt = q.dtype
    k, v = k.to(dt), v.to(dt)
    out = F.scaled_dot_product_attention(q, k, v, dropout_p=dropout_p, is_causal=causal, scale=softmax_scale)
    return out.transpose(1, 2)
''')
print("shim installed at", sp)
