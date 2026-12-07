// What the tests that link (or #include) hle_nvn.c and hle_bigstack.c without the host need of it: weak definitions, so a test that defines its own keeps it. Every such test links this file, so a new host symbol is stubbed here once
#include <stdint.h>
__attribute__((weak)) uint64_t g_t0_ns;   // process start time (host main.c), read by hle_nvn's per-frame timing
__attribute__((weak)) _Atomic uint64_t dm_present_ns;   // when the last present was made, for DM_HITCH_DUMP (hle_thread.c)
__attribute__((weak)) int dm_guest_as_contains(uintptr_t address) { (void)address; return 0; }   // no guest address space (hle_bigstack.c)
int g_layer_hdr = -1, g_layer_hdr_calls; void front_layer_hdr(int mode) { g_layer_hdr = mode; g_layer_hdr_calls++; }   // the HDR layer the present asks the front end for (t_present_crop reads it)
__attribute__((weak)) void dm_device_share(const void *p, uint64_t size, int share) { (void)p; (void)size; (void)share; }   // no SVC layer (hle_svc.c), told of each memory pool's storage by hle_nvn
__attribute__((weak)) void dm_thread_native_wait(int entering) { (void)entering; }   // no guest scheduler (thread.c), called by hle_os.c's guest_pause_wait
__attribute__((weak)) void guest_pause_wait(void) {}   // no OS clock layer (hle_os.c), called by hle.c's gate_dispatch
