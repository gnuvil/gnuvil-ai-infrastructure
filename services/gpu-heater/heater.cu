#include <chrono>
#include <csignal>
#include <cstdio>
#include <ctime>
#include <fstream>
#include <string>
#include <thread>
#include <cuda_runtime.h>
#include <cuda_fp16.h>
#include <cublas_v2.h>
#include <nvml.h>
#include "thermal.h"

using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;
static volatile std::sig_atomic_t stopping = 0;
static void stop(int) { stopping = 1; }

// Multiples of 16 with aligned FP16 inputs enable Volta Tensor Core GEMM.
// One multiply is the largest unit queued between permit checks.
constexpr int N = 4096;
constexpr int elements = N * N;

__global__ void initialize(__half *input) {
    unsigned i = blockIdx.x * blockDim.x + threadIdx.x;
    if (i >= 2 * elements) return;
    // Deterministic, non-uniform values in [-1, 1) for both input matrices.
    unsigned value = i * 2654435761u;
    value ^= value >> 16;
    value *= 2246822519u;
    input[i] = __float2half(float(value >> 8) * 0x1p-23f - 1.0f);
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
    cublasHandle_t handle{};
    __half *input = nullptr;
    float *output = nullptr;
    if (cublasCreate(&handle) != CUBLAS_STATUS_SUCCESS ||
        cudaMalloc(&input, 2 * elements * sizeof(__half)) != cudaSuccess ||
        cudaMalloc(&output, elements * sizeof(float)) != cudaSuccess) {
        std::fprintf(stderr, "Failed to prepare cuBLAS or matrix storage\n");
        return 1;
    }
    bool initialized = false;
    const float alpha = 1.0f, beta = 0.0f;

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
        if (!initialized) {
            initialize<<<2 * elements / 256, 256>>>(input);
            if (cudaGetLastError() != cudaSuccess || cudaDeviceSynchronize() != cudaSuccess)
                return 1;
            initialized = true;
            continue;
        }
        const auto end = Clock::now() + 100ms;
        do {
            const auto status = cublasGemmEx(handle, CUBLAS_OP_N, CUBLAS_OP_N, N, N, N,
                &alpha, input, CUDA_R_16F, N, input + elements, CUDA_R_16F, N,
                &beta, output, CUDA_R_32F, N, CUBLAS_COMPUTE_32F, CUBLAS_GEMM_DEFAULT);
            if (status != CUBLAS_STATUS_SUCCESS || cudaDeviceSynchronize() != cudaSuccess) {
                std::fprintf(stderr, "GEMM failed (cuBLAS %d)\n", int(status));
                return 1;
            }
        } while (!stopping && Clock::now() < end && Clock::now() < watchdog &&
                 std::time(nullptr) < permit);
    }
    cublasDestroy(handle);
    cudaFree(input);
    cudaFree(output);
    nvmlShutdown();
    if (!permit) std::fprintf(stderr, "No active lease permit received\n");
    return permit ? 0 : 1;
}
