"""Enable the upstream language detector for implicit requests on the ko-only service."""
import sys
from pathlib import Path


def replace_once(source, before, after):
    if source.count(before) != 1:
        raise ValueError(f"Unexpected Q4LP request-policy source near {before!r}")
    return source.replace(before, after, 1)


path = Path(sys.argv[1])
source = path.read_text(encoding="utf-8")
source = replace_once(
    source,
    'if lp is None: mode, body_t, pres, allow_structured, tool_policy = "off",',
    'if lp is None: mode, body_t, pres, allow_structured, tool_policy = "auto",',
)
anchor = '    if target is None:\n        if mode in ("strict", "sealed") or require_protected:\n            raise ValueError("unable to determine target language on protected path")'
source = replace_once(
    source, anchor,
    '    if lp is None and (target != "ko" or (available_profiles is not None and target not in available_profiles)):\n'
    '        target = None\n\n' + anchor,
)
compile(source, str(path), "exec")
path.write_text(source, encoding="utf-8")
