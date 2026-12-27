"""Adapt the pinned Q4LP v0.4.1 patch to the pinned Strata 0.1.81 source."""
import shutil
import sys
from pathlib import Path


def replace(source, old, new, expected=1):
    if (count := source.count(old)) != expected:
        raise ValueError(f"Q4LP port expected {expected} matches, found {count}: {old!r}")
    return source.replace(old, new)


def main(strata, q4lp):
    package = q4lp / "qwen4_lang_policy"
    registry = package / "registry.py"
    patch = registry.read_text(encoding="utf-8")
    patch = replace(patch, "ensure_head_logits(T);", "ensure_head_logits(T, false);", 3)
    pipeline = '"        ensure_full_logits(T, false);   // run()\'s host-side sampling, Philox(seed, pos0 + t)\\n"'
    patch = replace(patch, pipeline, pipeline + '\n                "        ensure_head_logits(T, false);\\n"', 2)
    patch = replace(patch, "if (!ver.commit(a + 1, err)) {",
                    "if (!(srv_round_tree ? ver.commit_tree16(srv_tree_path, a + 1, err) : ver.commit(a + 1, err))) {", 2)

    # Let the existing patcher guard both linear ver.run calls, including the OOM retry.
    # Keep the tree call for requests that use the stock tree path.
    tree = "? ver.run_tree16(T, srv_tree16, p, decode_pool_fn, win_pool_user, outv.data(), err)"
    patch = replace(patch,
                    "bool run_ok = ver.run(T, window.data(), p, decode_pool_fn, win_pool_user, outv.data(), err);",
                    f"bool run_ok = srv_round_tree\\n                    {tree}\\n"
                    "                    : ver.run(T, window.data(), p, decode_pool_fn, win_pool_user, outv.data(), err);")
    patch = replace(patch, "bool run_ok = q4lp_run_ver();",
                    f"bool run_ok = srv_round_tree\\n                    {tree}\\n                    : q4lp_run_ver();")
    registry.write_text(patch, encoding="utf-8")

    # Requests without an explicit policy retain the stock path even when the operator enables Q4LP.
    serving = package / "serving.py"
    source = serving.read_text(encoding="utf-8")
    source = replace(source, 'if lp is None: mode, body_t, pres, allow_structured, tool_policy = "auto",',
                     'if lp is None: mode, body_t, pres, allow_structured, tool_policy = "off",')
    source = replace(source, '        mode, body_t, raw_p = lp.get("mode", "auto"), lp.get("target"), lp.get("preserve", [])',
                     '        mode, body_t, raw_p = lp.get("mode", "auto"), lp.get("target"), lp.get("preserve", [])\n'
                     '        if mode != "off" and body_t != "ko":\n'
                     '            raise ValueError("language_policy requires target=ko on this service")')
    serving.write_text(source, encoding="utf-8")

    sys.path.insert(0, str(q4lp))
    from qwen4_lang_policy import patch_strata_01751

    files = patch_strata_01751(strata)
    generate = "engine/src/program/generate.cpp"
    for flag in ("srv_mtp_tree", "srv_ubtree_req"):
        old = f"const bool {flag} = serve_ubtree_ready"
        files[generate] = replace(files[generate], old, f"const bool {flag} = !q4lp_active_policy && serve_ubtree_ready")
    server = "terminal/serve/server.py"
    files[server] = replace(files[server], '                if _qsha:\n                    req["_strata_lang_sha256"] = _qsha',
                            '                if not _qsha:\n                    raise ValueError("Missing Q4LP policy manifest")\n'
                            '                req["_strata_lang_sha256"] = _qsha')
    compile(files[server], server, "exec")
    for name, source in files.items():
        (strata / name).write_text(source, encoding="utf-8")

    native = q4lp / "native"
    for folder in ("core", "program"):
        for header in ("qwen4_policy.hpp", "qwen4_strata_bridge.hpp"):
            shutil.copyfile(native / header, strata / "engine/src" / folder / header)
    shutil.copyfile(native / "qwen4_gpu_mask.cuh", strata / "engine/src/kernels/cuda/qwen4_gpu_mask.cuh")


if __name__ == "__main__":
    main(*(Path(arg).resolve(strict=True) for arg in sys.argv[1:]))
