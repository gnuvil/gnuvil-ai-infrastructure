#!/usr/bin/env python3
"""Fail closed when applying Gnuvil's safety policy to the pinned upstream."""
import argparse
from pathlib import Path

UPSTREAM = "0a069810e605f3d5486bfea489164dba46647614"
PATCHES = {
    "server-models.cpp": [
        [
            "        if (opts.role == SERVER_ROLE_INSTANCE) {\n            sched->make_room(name);\n        }\n",
            "        // Gnuvil: no automatic eviction.\n"
        ],
        [
            "    // the fake load time of a model; a download worker loads none\n",
            "    if (opts.role != SERVER_ROLE_INSTANCE) {\n        throw std::runtime_error(\"use the Gnuvil model manager for downloads\");\n    }\n    // the fake load time of a model; a download worker loads none\n"
        ],
        [
            "    auto meta = opts.custom_meta.has_value() ? *opts.custom_meta : mapping[name].meta;\n",
            "    auto existing = mapping.find(name);\n    if (existing == mapping.end()) {\n        throw std::runtime_error(\"model is no longer available\");\n    }\n    if (stopping_models.count(name)) {\n        throw std::runtime_error(\"model is still stopping\");\n    }\n    auto meta = opts.custom_meta.has_value() ? *opts.custom_meta : existing->second.meta;\n"
        ],
        [
            "    // Re-check capacity under the lock to prevent concurrent loads from\n    // exceeding models_max. Without this, the window between make_room()\n    // releasing its lock and this lock_guard acquiring allows multiple\n    // threads to each observe capacity and all proceed to load.\n    // Download workers do not use models_max slots.\n",
            "    // Check actual child liveness under the registry lock before spawning.\n    for (const auto & [other_name, other] : mapping) {\n        if (other.subproc && other.subproc->is_alive()) {\n            throw std::runtime_error(\"a model process is still running; unload it first\");\n        }\n    }\n"
        ],
        [
            "    // old process should have exited already, but just in case, we clean it up here\n    {\n        auto it = mapping.find(name);\n        if (it != mapping.end() && it->second.subproc && it->second.subproc->is_alive()) {\n            SRV_WRN(\"old process for model name=%s is still alive, this is unexpected\\n\", name.c_str());\n            it->second.subproc->terminate(); // force kill\n        }\n    }\n\n",
            "    // Liveness was checked before spawning under the same mutex.\n\n"
        ],
        [
            "                    SRV_WRN(\"force-killing child process for name=%s after timeout\\n\", it->name.c_str());\n                    it->proc->terminate();\n                    it->deadline = 0;",
            "                    if (it->role == SERVER_ROLE_INSTANCE) {\n                        SRV_WRN(\"model instance name=%s did not stop within timeout; leaving it running\\n\", it->name.c_str());\n                    } else {\n                        it->proc->terminate();\n                    }\n                    it->deadline = 0;"
        ],
        [
            "            SRV_INF(\"stopping model instance name=%s\\n\", name.c_str());\n            bool loading = it->second.meta.status == SERVER_MODEL_STATUS_LOADING;\n            if (loading) {\n                // special case: if model is in loading state, unloading means force-killing it\n                SRV_WRN(\"model name=%s is still loading, force-killing\\n\", name.c_str());\n                it->second.subproc->terminate();\n            }\n            request_stop(name, !loading);",
            "            if (it->second.meta.status == SERVER_MODEL_STATUS_LOADING) {\n                throw std::runtime_error(\"model is still loading\");\n            }\n            if (it->second.req_count != 0) {\n                throw std::runtime_error(\"model has active requests\");\n            }\n            SRV_INF(\"stopping model instance name=%s\\n\", name.c_str());\n            request_stop(name);"
        ],
        [
            "            bool loading = inst.meta.status == SERVER_MODEL_STATUS_LOADING;\n            if (loading) {\n                inst.subproc->terminate();\n            }\n            request_stop(name, !loading);",
            "            // Host lifecycle rejects shutdown while loading or busy.\n            request_stop(name);"
        ],
        [
            "    // wait for every child to exit, the monitor force-kills the ones that ignore the exit command",
            "    // Wait for every child; inference instances are not force-killed by the monitor."
        ],
        [
            "        // unload() acquires the lock internally, so release before each call\n        for (const auto & name : to_unload) {\n            SRV_INF(\"(reload) unloading model name=%s (source updated or removed)\\n\", name.c_str());\n            lk.unlock();\n            unload(name);\n            lk.lock();\n        }\n",
            "        if (!to_unload.empty()) {\n            is_reloading = false;\n            cv.notify_all();\n            throw std::runtime_error(\"unload changed or removed models before refreshing\");\n        }\n"
        ],
        [
            "bool server_models::ensure_model_ready(const std::string & name, const std::function<bool()> & should_stop) {\n    auto meta = get_meta(name);\n    if (!meta.has_value()) {\n        throw std::runtime_error(\"model name=\" + name + \" is not found\");\n    }\n    bool stopping;\n    {\n        std::lock_guard<std::mutex> lk(mutex);\n        stopping = stopping_models.count(name) > 0;\n    }\n    if (!stopping && meta->is_ready()) {\n        return false; // ready for taking requests\n    }\n    if (!stopping && meta->status == SERVER_MODEL_STATUS_SLEEPING) {\n        return false; // child is sleeping but still running; new request will wake it up\n    }\n\n    bool queued   = false;\n    bool did_load = false;\n    {\n        std::unique_lock<std::mutex> lk(mutex);\n        auto it = mapping.find(name);\n        if (it != mapping.end() && it->second.meta.status == SERVER_MODEL_STATUS_UNLOADED) {\n            // the queue entry protects the model from eviction until its waiters leave\n            sched->join(lk, name);\n            sched->tick(lk);\n            queued = true;\n        }\n    }\n\n    // while queued, this is also where the load happens: the head of the queue does it\n    SRV_INF(\"waiting until model name=%s is fully loaded...\\n\", name.c_str());\n    std::unique_lock<std::mutex> lk(mutex);\n    auto leave_queue = [this, &queued, &lk, &name]() {\n        if (queued) {\n            sched->leave(lk, name);\n            queued = false;\n        }\n    };\n\n    try {\n        bool saw_loading = false;\n        while (true) {\n            auto it = mapping.find(name);\n            if (it == mapping.end()) {\n                break; // removed by another code path, nothing to wait for\n            }\n            if (stopping_models.count(name)) {\n                // a stopping instance takes no new request, the next instance serves it\n                if (!queued) {\n                    sched->join(lk, name);\n                    sched->tick(lk);\n                    queued = true;\n                }\n                if (should_stop && should_stop()) {\n                    throw std::runtime_error(\"request cancelled while waiting for model name=\" + name);\n                }\n                cv.wait_for(lk, std::chrono::milliseconds(200));\n                continue;\n            }\n            const server_model_status status = it->second.meta.status;\n\n            if (status == SERVER_MODEL_STATUS_LOADED || status == SERVER_MODEL_STATUS_SLEEPING) {\n                break;\n            }\n            if (status == SERVER_MODEL_STATUS_DOWNLOADING || status == SERVER_MODEL_STATUS_DOWNLOADED) {\n                break; // do not wait on a download child\n            }\n            if (status == SERVER_MODEL_STATUS_LOADING) {\n                saw_loading = true;\n            } else if (status == SERVER_MODEL_STATUS_UNLOADED) {\n                if (did_load || saw_loading) {\n                    // a spawn happened and the instance came back down\n                    if (it->second.meta.is_failed()) {\n                        throw std::runtime_error(\"model name=\" + name + \" failed to load\");\n                    }\n                    break; // unloaded by another code path, caller reports \"not running\"\n                }\n                if (!queued) {\n                    break; // not queued, and the load someone else started fell over\n                }\n            }\n\n            if (should_stop && should_stop()) {\n                // if a model was evicted for us, the free slot goes to the next waiter\n                throw std::runtime_error(\"request cancelled while waiting for model name=\" + name);\n            }\n\n            // our turn: our model is at the head, and a slot really did free up\n            if (status == SERVER_MODEL_STATUS_UNLOADED && sched->try_claim(lk, name)) {\n                lk.unlock();\n                bool ok = true;\n                try {\n                    SRV_INF(\"slot available, loading queued model name=%s\\n\", name.c_str());\n                    load(name);\n                    did_load = true;\n                } catch (const std::exception & e) {\n                    // lost a race for the slot, stay in line and retry\n                    SRV_WRN(\"queued load of name=%s did not go through: %s\\n\", name.c_str(), e.what());\n                    ok = false;\n                }\n                lk.lock();\n                sched->claim_done(lk, name, ok);\n                sched->tick(lk);\n                continue;\n            }\n\n            cv.wait_for(lk, std::chrono::milliseconds(200));\n        }\n    } catch (...) {\n        leave_queue();\n        sched->tick(lk); // a slot freed for this waiter goes to the next one\n        throw;\n    }\n    leave_queue();\n\n    return true;\n}\n\n",
            "bool server_models::ensure_model_ready(const std::string & name, const std::function<bool()> & should_stop) {\n    auto meta = get_meta(name);\n    if (!meta.has_value()) {\n        throw std::runtime_error(\"model name=\" + name + \" is not found\");\n    }\n    const std::string canonical = meta->name;\n    bool waited = false;\n    std::unique_lock<std::mutex> lk(mutex);\n    while (true) {\n        auto it = mapping.find(canonical);\n        if (it == mapping.end()) {\n            throw std::runtime_error(\"model name=\" + canonical + \" is no longer available\");\n        }\n        if (stopping_models.count(canonical)) {\n            throw std::runtime_error(\"model is still stopping\");\n        }\n        if (it->second.meta.is_ready_or_sleep()) {\n            return waited;\n        }\n        if (should_stop && should_stop()) {\n            throw std::runtime_error(\"request cancelled while waiting for model name=\" + canonical);\n        }\n        if (it->second.meta.status == SERVER_MODEL_STATUS_LOADING) {\n            waited = true;\n            cv.wait_for(lk, std::chrono::milliseconds(200));\n            continue;\n        }\n        if (it->second.meta.status != SERVER_MODEL_STATUS_UNLOADED || waited) {\n            throw std::runtime_error(\"model name=\" + canonical + \" failed to load or is not available\");\n        }\n        // load() checks capacity and actual child liveness under the mutex.\n        // Requests for another model fail instead of queueing or evicting.\n        lk.unlock();\n        load(canonical);\n        lk.lock();\n        waited = true;\n    }\n}\n\n"
        ],
        [
            "    {\n        std::unique_lock<std::mutex> lk(mutex);\n        if (update_last_used) {\n            mapping[name].meta.last_used = ggml_time_ms();\n        }\n        mapping[name].req_count++;\n    }\n",
            "    std::shared_ptr<server_subproc> request_proc;\n    {\n        std::unique_lock<std::mutex> lk(mutex);\n        auto it = mapping.find(name);\n        if (it == mapping.end() || !it->second.meta.is_running() || stopping_models.count(name)) {\n            throw std::runtime_error(\"model is not accepting requests\");\n        }\n        meta = it->second.meta;\n        request_proc = it->second.subproc;\n        if (update_last_used) {\n            it->second.meta.last_used = ggml_time_ms();\n        }\n        it->second.req_count++;\n    }\n"
        ],
        [
            "    proxy->cleanup = [this, name]() {\n        std::unique_lock<std::mutex> lk(mutex);\n        auto it = mapping.find(name);\n        if (it != mapping.end() && it->second.req_count > 0) {",
            "    proxy->cleanup = [this, name, request_proc]() {\n        std::unique_lock<std::mutex> lk(mutex);\n        auto it = mapping.find(name);\n        if (it != mapping.end() && it->second.subproc == request_proc && it->second.req_count > 0) {"
        ],
        [
            "    {\n        std::unique_lock<std::mutex> lk(mutex);\n        mapping[name].meta.last_used = ggml_time_ms();\n        mapping[name].req_count++;\n    }\n",
            "    std::shared_ptr<server_subproc> request_proc;\n    {\n        std::unique_lock<std::mutex> lk(mutex);\n        auto it = mapping.find(name);\n        if (it == mapping.end() || !it->second.meta.is_running() || stopping_models.count(name)) {\n            lk.unlock();\n            send_error(\"model is not accepting requests\");\n            return;\n        }\n        meta = it->second.meta;\n        request_proc = it->second.subproc;\n        it->second.meta.last_used = ggml_time_ms();\n        it->second.req_count++;\n    }\n"
        ],
        [
            "    std::unique_lock<std::mutex> lk(mutex);\n    auto it = mapping.find(name);\n    if (it != mapping.end() && it->second.req_count > 0) {\n        it->second.req_count--;\n        if (it->second.req_count == 0) {",
            "    std::unique_lock<std::mutex> lk(mutex);\n    auto it = mapping.find(name);\n    if (it != mapping.end() && it->second.subproc == request_proc && it->second.req_count > 0) {\n        it->second.req_count--;\n        if (it->second.req_count == 0) {"
        ]
    ],
    "server-models-sched.cpp": [
        [
            "void server_models_sched::tick(std::unique_lock<std::mutex> & lk) {\n    check_lock(lk);\n    if (models.base_params.models_max <= 0 || queue.empty()) {\n        return;\n    }\n    int n_running  = 0;\n    int n_stopping = 0;\n    for (const auto & m : models.mapping) {\n        if (m.second.meta.is_running()) {\n            n_running++;\n            if (models.stopping_models.count(m.first)) {\n                n_stopping++;\n            }\n        }\n    }\n    int n_needed  = 0;\n    int n_claimed = 0; // claimed the slot, but load() has not spawned yet\n    for (const auto & e : queue) {\n        if (!e.loading) {\n            n_needed++;\n            continue;\n        }\n        auto it = models.mapping.find(e.model_id);\n        if (it != models.mapping.end() && !it->second.meta.is_running()) {\n            n_claimed++;\n        }\n    }\n    int n_free = models.base_params.models_max - n_running + n_stopping - n_claimed;\n    while (n_free < n_needed) {\n        std::string victim = pick_victim(lk);\n        if (victim.empty()) {\n            return; // all remaining models are busy, wait for a request to end\n        }\n        SRV_INF(\"evicting idle LRU name=%s for a queued request\\n\", victim.c_str());\n        models.request_stop(victim);\n        n_free++;\n    }\n}\n\n",
            "void server_models_sched::tick(std::unique_lock<std::mutex> & lk) {\n    check_lock(lk);\n    // No request may evict a loaded model.\n}\n\n"
        ],
        [
            "void server_models_sched::make_room(const std::string & name) {\n    if (memory_enabled()) {\n        // the measure result decides what to unload\n        std::unique_lock<std::mutex> lk(models.mutex);\n        enqueue_measure(name, /* front */ true);\n        auto measured = [this, &name]() {\n            auto it = models.mapping.find(name);\n            return it == models.mapping.end() || it->second.meta.memory.is_settled();\n        };\n        if (!measured()) {\n            SRV_INF(\"waiting for the memory measurement of model name=%s\\n\", name.c_str());\n            models.cv.wait(lk, measured);\n        }\n    }\n\n    while (true) {\n        std::string lru_model_name;\n        {\n            std::unique_lock<std::mutex> lk(models.mutex);\n            if (!limits_exceeded(lk, name)) {\n                return;\n            }\n            lru_model_name = pick_victim(lk);\n        }\n        if (lru_model_name.empty()) {\n            return; // every running model is busy, load() reports the limit\n        }\n        SRV_INF(\"limits reached, removing LRU name=%s\\n\", lru_model_name.c_str());\n        models.unload(lru_model_name);\n        // wait for unload to complete\n        {\n            std::unique_lock<std::mutex> lk(models.mutex);\n            models.cv.wait(lk, [this, &lru_model_name]() {\n                return models.mapping[lru_model_name].meta.status == SERVER_MODEL_STATUS_UNLOADED;\n            });\n        }\n    }\n}\n\n",
            "void server_models_sched::make_room(const std::string & name) {\n    (void) name;\n    // Admission rejects over-capacity loads instead of evicting.\n}\n\n"
        ]
    ]
}

def patch_source(source, replacements, filename):
    for index, (old, new) in enumerate(replacements, 1):
        if source.count(old) != 1:
            raise SystemExit(f"Pinned router source did not match expected safety patch: {filename} change {index}")
        source = source.replace(old, new, 1)
    return source


def patch_sources(root):
    directory = Path(root) / "tools" / "server"
    updated = {}
    for filename, replacements in PATCHES.items():
        path = directory / filename
        updated[path] = patch_source(path.read_text(), replacements, filename)
    for path, source in updated.items():
        path.write_text(source)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path("/opt/llama.cpp"))
    patch_sources(parser.parse_args().source_root)
