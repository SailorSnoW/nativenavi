// gpufreq: GPU performance-state residency from IOReport ("GPU Stats" / "GPU Performance States", channel GPUPH), sampled every <ms>, no root needed.
// usage: gpufreq <ms> <samples> : one line per sample: busy %, mean active MHz, residency % per active state
// build: clang -O2 -fobjc-arc -framework Foundation -framework IOKit -lIOReport gpufreq.m -o gpufreq
#import <Foundation/Foundation.h>
#import <IOKit/IOKitLib.h>
typedef struct IOReportSubscription *IOReportSubscriptionRef;
extern CFMutableDictionaryRef IOReportCopyChannelsInGroup(CFStringRef, CFStringRef, uint64_t, uint64_t, uint64_t);
extern IOReportSubscriptionRef IOReportCreateSubscription(void *, CFMutableDictionaryRef, CFMutableDictionaryRef *, uint64_t, CFTypeRef);
extern CFDictionaryRef IOReportCreateSamples(IOReportSubscriptionRef, CFMutableDictionaryRef, CFTypeRef);
extern CFDictionaryRef IOReportCreateSamplesDelta(CFDictionaryRef, CFDictionaryRef, CFTypeRef);
extern CFStringRef IOReportChannelGetChannelName(CFDictionaryRef);
extern int32_t IOReportStateGetCount(CFDictionaryRef);
extern CFStringRef IOReportStateGetNameForIndex(CFDictionaryRef, int32_t);
extern int64_t IOReportStateGetResidency(CFDictionaryRef, int32_t);

// GPU DVFS table: pmgr's voltage-states9 (pairs of 32-bit frequency in Hz and voltage), the GPU's on M1-M3
static int gpu_freqs(uint32_t *mhz, int max) {
    io_iterator_t it; int n = 0;
    if (IOServiceGetMatchingServices(kIOMainPortDefault, IOServiceMatching("AppleARMIODevice"), &it) != KERN_SUCCESS) return 0;
    io_object_t o;
    while ((o = IOIteratorNext(it))) {
        char name[128] = {0}; IORegistryEntryGetName(o, name);
        if (!strcmp(name, "pmgr")) {
            CFDataRef d = IORegistryEntryCreateCFProperty(o, CFSTR("voltage-states9"), kCFAllocatorDefault, 0);
            if (d) {
                const uint32_t *p = (const uint32_t *)CFDataGetBytePtr(d); long len = CFDataGetLength(d) / 8;
                for (long i = 0; i < len && n < max; i++) if (p[2 * i]) mhz[n++] = p[2 * i] / 1000000;
                CFRelease(d);
            }
        }
        IOObjectRelease(o);
    }
    IOObjectRelease(it);
    return n;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        int ms = argc > 1 ? atoi(argv[1]) : 1000, count = argc > 2 ? atoi(argv[2]) : 10;
        uint32_t mhz[32]; int nf = gpu_freqs(mhz, 32);
        printf("# GPU states:"); for (int i = 0; i < nf; i++) printf(" %u", mhz[i]); printf(" MHz\n");
        CFMutableDictionaryRef ch = IOReportCopyChannelsInGroup(CFSTR("GPU Stats"), CFSTR("GPU Performance States"), 0, 0, 0);
        if (!ch) { fprintf(stderr, "no GPU Stats channels\n"); return 1; }
        CFMutableDictionaryRef sub = NULL;
        IOReportSubscriptionRef s = IOReportCreateSubscription(NULL, ch, &sub, 0, NULL);
        if (!s) { fprintf(stderr, "no subscription\n"); return 1; }
        CFDictionaryRef prev = IOReportCreateSamples(s, sub, NULL);
        for (int k = 0; k < count; k++) {
            usleep(ms * 1000);
            CFDictionaryRef cur = IOReportCreateSamples(s, sub, NULL);
            NSDictionary *delta = (__bridge_transfer NSDictionary *)IOReportCreateSamplesDelta(prev, cur, NULL);
            CFRelease(prev); prev = cur;
            for (NSDictionary *c in delta[@"IOReportChannels"]) {
                CFDictionaryRef cd = (__bridge CFDictionaryRef)c;
                if (![(__bridge NSString *)IOReportChannelGetChannelName(cd) isEqualToString:@"GPUPH"]) continue;
                int n = IOReportStateGetCount(cd); int64_t tot = 0, act = 0; double fsum = 0; int64_t res[64] = {0}; int ai = 0;
                for (int i = 0; i < n && i < 64; i++) {
                    res[i] = IOReportStateGetResidency(cd, i); tot += res[i];
                    NSString *nm = (__bridge NSString *)IOReportStateGetNameForIndex(cd, i);
                    if ([nm isEqualToString:@"OFF"] || [nm isEqualToString:@"IDLE"] || [nm isEqualToString:@"DOWN"]) continue;
                    if (ai < nf) fsum += (double)res[i] * mhz[ai];
                    act += res[i]; ai++;
                }
                printf("%6.1f s busy %5.1f%% mean %4.0f MHz |", (k + 1) * ms / 1000.0, tot ? 100.0 * act / tot : 0, act ? fsum / act : 0);
                ai = 0;
                for (int i = 0; i < n && i < 64; i++) {
                    NSString *nm = (__bridge NSString *)IOReportStateGetNameForIndex(cd, i);
                    if ([nm isEqualToString:@"OFF"] || [nm isEqualToString:@"IDLE"] || [nm isEqualToString:@"DOWN"]) continue;
                    if (ai < nf) printf(" %u:%.0f", mhz[ai], act ? 100.0 * res[i] / act : 0);
                    ai++;
                }
                printf("\n"); fflush(stdout);
            }
        }
    }
    return 0;
}
