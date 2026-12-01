#!/usr/bin/env python3
"""Keep the pinned llama.cpp router from evicting or killing model processes."""
from pathlib import Path

path = Path('/opt/llama.cpp/tools/server/server-models.cpp')
source = path.read_text()
changes = [
    ('    unload_lru();\n\n    std::unique_lock<std::mutex> lk(mutex);',
     '    // The capacity check below refuses a second model instead of evicting one.\n'
     '    std::unique_lock<std::mutex> lk(mutex);'),
    ('    // Re-check capacity under the lock to prevent concurrent loads from\n'
     '    // exceeding models_max. Without this, the window between unload_lru()\n'
     '    // releasing its lock and this lock_guard acquiring allows multiple\n'
     '    // threads to each observe capacity and all proceed to load.',
     '    // Check capacity under the lock to prevent concurrent loads from\n'
     '    // exceeding models_max.'),
    ('        if (it->second.meta.is_running()) {\n'
     '            SRV_INF("stopping model instance name=%s\\n", name.c_str());\n'
     '            stopping_models.insert(name);\n'
     '            if (it->second.meta.status == SERVER_MODEL_STATUS_LOADING) {\n'
     '                // special case: if model is in loading state, unloading means force-killing it\n'
     '                SRV_WRN("model name=%s is still loading, force-killing\\n", name.c_str());\n'
     '                subprocess_terminate(it->second.subproc.get());\n'
     '            }',
     '        if (it->second.meta.is_running()) {\n'
     '            if (it->second.meta.status == SERVER_MODEL_STATUS_LOADING) {\n'
     '                throw std::runtime_error("model is still loading");\n'
     '            }\n'
     '            SRV_INF("stopping model instance name=%s\\n", name.c_str());\n'
     '            stopping_models.insert(name);'),
    ('                    // timeout, force kill\n'
     '                    SRV_WRN("force-killing model instance name=%s after %d seconds timeout\\n", name.c_str(), stop_timeout);\n'
     '                    subprocess_terminate(child_proc.get());\n'
     '                    return;',
     '                    SRV_WRN("model instance name=%s did not stop within %d seconds; leaving it running\\n", name.c_str(), stop_timeout);\n'
     '                    return;'),
    ('            SRV_WRN("old process for model name=%s is still alive, this is unexpected\\n", name.c_str());\n'
     '            subprocess_terminate(old_instance.subproc.get()); // force kill',
     '            throw std::runtime_error("previous model process is still running");'),
]
for old, new in changes:
    if source.count(old) != 1:
        raise SystemExit('Pinned router source did not match expected safety patch')
    source = source.replace(old, new, 1)
path.write_text(source)
