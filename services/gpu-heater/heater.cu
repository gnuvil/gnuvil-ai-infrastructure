#include <chrono>
#include <csignal>
#include <cstdio>
#include <ctime>
#include <fstream>
#include <string>
#include <thread>
#include <cuda_runtime.h>
#include <nvml.h>
#include "thermal.h"

using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;
static volatile std::sig_atomic_t stopping = 0;
static void stop(int) { stopping = 1; }

// Keep each launch short so the host can check the permit and temperature.
__global__ void heat(float *output) {
    const int i = blockIdx.x * blockDim.x + threadIdx.x;
    float x = float(i), y = x + 1, z = x + 2, w = x + 3;
    for (int n = 0; n < 4096; ++n) {
        x = fmaf(x, 0.9999f, 0.01f);
        y = fmaf(y, 0.9998f, 0.02f);
        z = fmaf(z, 0.9997f, 0.03f);
        w = fmaf(w, 0.9996f, 0.04f);
    }
    output[i] = (x + y) + (z + w);
}

int main() {
    std::signal(SIGTERM, stop);
    std::signal(SIGINT, stop);
    int count = 0;
    cudaDeviceProp gpu{};
    nvmlDevice_t sensor;
    char pci[32]{};
    if (cudaGetDeviceCount(&count) != cudaSuccess || count != 1 ||
        cudaGetDeviceProperties(&gpu, 0) != cudaSuccess || gpu.major != 7 || gpu.minor != 0 ||
        cudaDeviceGetPCIBusId(pci, sizeof pci, 0) != cudaSuccess ||
        nvmlInit_v2() != NVML_SUCCESS ||
        nvmlDeviceGetHandleByPciBusId_v2(pci, &sensor) != NVML_SUCCESS) {
        std::fprintf(stderr, "Expected one sm_70 device with NVML telemetry\n");
        return 1;
    }
    constexpr int blocks = 1024, threads = 256;
    float *output = nullptr;
    if (cudaMalloc(&output, blocks * threads * sizeof(float)) != cudaSuccess) return 1;

    auto watchdog = Clock::now() + 60s;
    long long permit = 0;
    auto state = ThermalState::heat;
    while (!stopping && Clock::now() < watchdog) {
        std::ifstream file("/tmp/permit");
        long long next = 0;
        const auto now = std::time(nullptr);
        if (!file && !permit) {
            std::this_thread::sleep_for(100ms);
            continue;
        }
        if (file.peek() == 's') {
            std::string action;
            if ((file >> action) && action == "stop") return 0;
        }
        if (!(file >> next) || next < permit || next > now + 20) {
            std::fprintf(stderr, "Invalid heater permit\n");
            return 1;
        }
        if (next <= now) break;
        if (next != permit) {
            permit = next;
            watchdog = Clock::now() + 20s;
        }
        unsigned int temp = 0;
        if (nvmlDeviceGetTemperature(sensor, NVML_TEMPERATURE_GPU, &temp) != NVML_SUCCESS)
            temp = 0;
        state = thermal_state(temp, state);
        if (state == ThermalState::abort_job) {
            std::fprintf(stderr, "Temperature unavailable or cutoff reached (%u C)\n", temp);
            return 1;
        }
        if (state == ThermalState::cool) {
            std::this_thread::sleep_for(200ms);
            continue;
        }
        const auto end = Clock::now() + 100ms;
        do {
            heat<<<blocks, threads>>>(output);
            if (cudaDeviceSynchronize() != cudaSuccess) return 1;
        } while (!stopping && Clock::now() < end && Clock::now() < watchdog &&
                 std::time(nullptr) < permit);
    }
    cudaFree(output);
    nvmlShutdown();
    if (!permit) std::fprintf(stderr, "No active lease permit received\n");
    return permit ? 0 : 1;
}
