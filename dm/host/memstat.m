// DM_MEMSTAT=<tsv>: one line a second, footprint and VM regions by class; charged pages deduplicated by (VM object, offset), as Metal maps the
// guest pool no-copy in several places. "unattributed" = footprint - charged (IOKit's GPU memory is in no region).
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#include <mach/mach.h>
#include <mach/vm_statistics.h>
#include <stdatomic.h>
#include "dm.h"

void svc_guest_range(uint8_t **base, size_t *size);
int thr_name_of(pthread_t, char *, size_t);
enum { C_GUEST, C_CODE, C_MALLOC, C_GPU, C_STACK, C_FILE, C_OTHER, NC };
enum { C_SYS = NC, NCC };
static const char *k_cls[NCC] = {"guest", "code", "malloc", "gpu", "stack", "file", "other", "system"};

static int classify(vm_address_t a, const vm_region_submap_info_data_64_t *in) {
    uint8_t *gb;
    size_t gs;
    svc_guest_range(&gb, &gs);
    if (gb && a >= (vm_address_t)gb && a < (vm_address_t)gb + gs) return C_GUEST;
    for (int i = 0; i < g_nmod; i++)
        if (a >= (vm_address_t)g_mod[i].base && a < (vm_address_t)g_mod[i].base + g_mod[i].size) return C_CODE;
    switch (in->user_tag) {
        case VM_MEMORY_MALLOC: case VM_MEMORY_MALLOC_SMALL: case VM_MEMORY_MALLOC_LARGE: case VM_MEMORY_MALLOC_HUGE:
        case VM_MEMORY_MALLOC_TINY: case VM_MEMORY_MALLOC_LARGE_REUSABLE: case VM_MEMORY_MALLOC_LARGE_REUSED:
        case VM_MEMORY_MALLOC_NANO: case VM_MEMORY_MALLOC_MEDIUM: return C_MALLOC;
        case VM_MEMORY_IOACCELERATOR: case VM_MEMORY_IOSURFACE: case VM_MEMORY_IOKIT: return C_GPU;
        case VM_MEMORY_STACK: return C_STACK;
    }
    if (in->external_pager) return C_FILE;
    return C_OTHER;
}

// [first, last) of the dyld shared cache's top-level submaps. The walks stay at depth 0: a depth left above it went into the next submap without
// is_submap, which put ~55 GB of the shared cache under file and other (nxnative, on an iPhone). Only mach calls (signal handler)
static void shared_pmap_span(uint64_t *lo_out, uint64_t *hi_out) {
    uint64_t lo = UINT64_MAX, hi = 0;
    vm_address_t a = 0;
    vm_size_t sz;
    for (;;) {
        natural_t depth = 0;
        vm_region_submap_info_data_64_t in;
        mach_msg_type_number_t cnt = VM_REGION_SUBMAP_INFO_COUNT_64;
        if (vm_region_recurse_64(mach_task_self(), &a, &sz, &depth, (vm_region_recurse_info_t)&in, &cnt) != KERN_SUCCESS) break;
        if (in.is_submap && (in.user_tag == VM_MEMORY_SHARED_PMAP || in.user_tag == VM_MEMORY_UNSHARED_PMAP)) {
            uint64_t s = (uint64_t)a, e = s + (uint64_t)sz;
            if (s < lo) lo = s;
            if (e > hi) hi = e;
        }
        if (!sz || sz > UINT64_MAX - (uint64_t)a) break;
        a += sz;
    }
    *lo_out = lo < hi ? lo : 0;
    *hi_out = lo < hi ? hi : 0;
}
static int classify_top(vm_address_t a, vm_size_t sz, const vm_region_submap_info_data_64_t *in, uint64_t sh_lo, uint64_t sh_hi) {
    int c = classify(a, in);
    if (c == C_GUEST || c == C_CODE) return c;
    uint64_t s = (uint64_t)a, e = s + (uint64_t)sz;
    if (in->is_submap || (sh_hi > sh_lo && s >= sh_lo && e <= sh_hi)) return C_SYS;
    return c;
}

// DM_MEMSTAT_DUMP=seconds: every top-level region of 1 MiB or more, virtual or resident, at that second, to <tsv>.regions
static int dump_regions(const char *path) {
    FILE *f = fopen(path, "w");
    if (!f) return 0;
    fprintf(f, "start	size MiB	class	user_tag	share_mode	obj_id	ref_count	resident MiB	dirty MiB	swapped MiB	file\n");
    uint64_t sh_lo = 0, sh_hi = 0;
    shared_pmap_span(&sh_lo, &sh_hi);
    vm_address_t a = 0;
    vm_size_t sz;
    vm_size_t pg = vm_page_size;
    for (;;) {
        natural_t depth = 0;
        vm_region_submap_info_data_64_t in;
        mach_msg_type_number_t cnt = VM_REGION_SUBMAP_INFO_COUNT_64;
        if (vm_region_recurse_64(mach_task_self(), &a, &sz, &depth, (vm_region_recurse_info_t)&in, &cnt) != KERN_SUCCESS) break;
        if (sz >= (1ull << 20) || ((uint64_t)in.pages_resident * pg >> 20) >= 1)
            fprintf(f, "%#lx\t%lu\t%s\t%u\t%u\t%#x\t%u\t%llu\t%llu\t%llu\t%d\n", a, sz >> 20, k_cls[classify_top(a, sz, &in, sh_lo, sh_hi)], in.user_tag, in.share_mode,
                    in.object_id, in.ref_count, (uint64_t)in.pages_resident * pg >> 20, (uint64_t)in.pages_dirtied * pg >> 20, (uint64_t)in.pages_swapped_out * pg >> 20, in.external_pager);
        if (!sz || sz > UINT64_MAX - (uint64_t)a) break;
        a += sz;
    }
    fclose(f);
    return 1;
}

static void gap_keep(uint64_t gap[3], uint64_t *gap_at, uint64_t g, uint64_t at) {
    if (g > gap[0]) {
        gap[2] = gap[1];
        gap[1] = gap[0];
        gap[0] = g;
        *gap_at = at;
    } else if (g > gap[1]) {
        gap[2] = gap[1];
        gap[1] = g;
    } else if (g > gap[2]) {
        gap[2] = g;
    }
}

// Address-space census after every crash: an allocation that finds no room aborts far below the memory limit. Only mach calls and fprintf (signal handler).
void dm_vm_census(FILE *f) {
    uint64_t virt[NCC] = {0}, gap[3] = {0}, gap_at = 0, prev = 0, lo = 0, hi = 0, nreg = 0;
    uint64_t tag[256] = {0};
    task_vm_info_data_t vi;
    mach_msg_type_number_t n = TASK_VM_INFO_COUNT;
    if (task_info(mach_task_self(), TASK_VM_INFO, (task_info_t)&vi, &n) == KERN_SUCCESS && n >= TASK_VM_INFO_REV2_COUNT) {
        lo = vi.min_address;
        hi = vi.max_address;
    }
    prev = lo;
    uint64_t sh_lo = 0, sh_hi = 0;
    shared_pmap_span(&sh_lo, &sh_hi);
    vm_address_t a = 0;
    vm_size_t sz;
    for (;;) {
        natural_t depth = 0;
        vm_region_submap_info_data_64_t in;
        mach_msg_type_number_t cnt = VM_REGION_SUBMAP_INFO_COUNT_64;
        if (vm_region_recurse_64(mach_task_self(), &a, &sz, &depth, (vm_region_recurse_info_t)&in, &cnt) != KERN_SUCCESS) break;
        uint64_t s = a, e = (uint64_t)a + sz;
        if (s > prev) gap_keep(gap, &gap_at, s - prev, prev);
        if (e > prev) prev = e;
        int c = classify_top(a, sz, &in, sh_lo, sh_hi);
        virt[c] += sz;
        nreg++;
        if (c == C_OTHER) tag[in.user_tag & 255] += sz;
        if (!sz || sz > UINT64_MAX - (uint64_t)a) break;
        a += sz;
    }
    if (hi > prev) gap_keep(gap, &gap_at, hi - prev, prev);
    uint64_t used = 0;
    for (int c = 0; c < NCC; c++) used += virt[c];
    thread_act_array_t th;
    mach_msg_type_number_t nt = 0;
    int threads = -1;
    if (task_threads(mach_task_self(), &th, &nt) == KERN_SUCCESS) {
        threads = (int)nt;
        for (mach_msg_type_number_t i = 0; i < nt; i++) mach_port_deallocate(mach_task_self(), th[i]);
        vm_deallocate(mach_task_self(), (vm_address_t)th, nt * sizeof *th);
    }
    const double G = 1073741824.0;
    fprintf(f, "[dm] address space: %.2f GB in %llu regions between %#llx and %#llx (%.2f GB); largest free %.2f GB at %#llx, then %.2f and %.2f GB; threads %d\n",
            used / G, (unsigned long long)nreg, (unsigned long long)lo, (unsigned long long)hi, (hi - lo) / G, gap[0] / G, (unsigned long long)gap_at, gap[1] / G, gap[2] / G, threads);
    fprintf(f, "[dm] address space by class (GB):");
    for (int c = 0; c < NCC; c++) fprintf(f, " %s %.2f", k_cls[c], virt[c] / G);
    fprintf(f, "; footprint %.2f GB; other by VM tag:", vi.phys_footprint / G);
    for (int k = 0; k < 3; k++) {   // VM_MEMORY_* tags; 0 = untagged (plain mmap reservations)
        int best = -1;
        for (int t = 0; t < 256; t++) if (tag[t] && (best < 0 || tag[t] > tag[best])) best = t;
        if (best < 0) break;
        fprintf(f, " %d %.2f", best, tag[best] / G);
        tag[best] = 0;
    }
    fputc('\n', f);
}

static void sample(FILE *f, double t, id<MTLDevice> dev) {
    task_vm_info_data_t vi;
    mach_msg_type_number_t n = TASK_VM_INFO_COUNT;
    uint64_t fp = task_info(mach_task_self(), TASK_VM_INFO, (task_info_t)&vi, &n) == KERN_SUCCESS ? vi.phys_footprint : 0;
    uint64_t avail = 0;
    uint64_t virt[NC] = {0}, res[NC] = {0}, bill[NC] = {0};
    static uint32_t seen[1 << 16];   // open addressing
    static uint32_t gen;
    gen++;
    if (!gen) {
        memset(seen, 0, sizeof seen);
        gen = 1;
    }
    vm_address_t a = 0;
    vm_size_t sz;
    natural_t depth = 0;
    vm_size_t pg = vm_page_size;
    for (;;) {
        vm_region_submap_info_data_64_t in;
        mach_msg_type_number_t cnt = VM_REGION_SUBMAP_INFO_COUNT_64;
        if (vm_region_recurse_64(mach_task_self(), &a, &sz, &depth, (vm_region_recurse_info_t)&in, &cnt) != KERN_SUCCESS) break;
        if (in.is_submap) {
            depth++;
            continue;
        }
        int c = classify(a, &in);
        virt[c] += sz;
        res[c] += (uint64_t)in.pages_resident * pg;
        if (!in.external_pager) {                             // file pages are reclaimable, not footprint
            static uint64_t key[1 << 16];                     // pieces of one object split by mprotect cover different pages: not merged
            uint64_t k = (uint64_t)in.object_id << 32 ^ (in.offset >> 14);
            uint32_t h = (uint32_t)((k * 0x9E3779B97F4A7C15ull) >> 48), dup = 0;
            while (seen[h] == gen) {
                if (key[h] == k) {
                    dup = 1;
                    break;
                }
                h = (h + 1) & 0xFFFF;
            }
            if (!dup) {
                seen[h] = gen;
                key[h] = k;
                bill[c] += ((uint64_t)in.pages_dirtied + in.pages_swapped_out) * pg;
            }
        }
        a += sz;
    }
    uint64_t sum = 0;
    for (int c = 0; c < NC; c++) sum += bill[c];
    fprintf(f, "%.0f\t%llu\t%llu\t%llu\t%llu\t%llu\t%lld\t%lld", t, fp >> 20, avail >> 20, (unsigned long long)(dev.currentAllocatedSize >> 20),
            vi.internal >> 20, vi.compressed >> 20, (vi.ledger_tag_graphics_footprint + vi.ledger_tag_graphics_footprint_compressed) >> 20,
            (long long)(vi.limit_bytes_remaining >> 20));
    for (int c = 0; c < NC; c++) fprintf(f, "\t%llu/%llu/%llu", virt[c] >> 20, res[c] >> 20, bill[c] >> 20);
    fprintf(f, "\t%llu\t%lld\n", sum >> 20, ((int64_t)fp - (int64_t)sum) >> 20);
    fflush(f);
}

static void *memstat_thread(void *p) {
    FILE *f = fopen((const char *)p, "w");
    if (!f) {
        LOG("memstat: cannot open %s", (const char *)p);
        return NULL;
    }
    fprintf(f, "# unit MiB; kernel accounting internal / compressed / graphics ledger / headroom to the limit; class columns = virtual/resident/charged (deduplicated per object); charged total = Σ private charged; unattributed = phys_footprint − charged total\nseconds\tphys_footprint\tavailable\tmetal_alloc\tinternal\tcompressed\tgraphics\theadroom");
    for (int c = 0; c < NC; c++) fprintf(f, "\t%s", k_cls[c]);
    fprintf(f, "\tcharged total\tunattributed\n");
    id<MTLDevice> dev = MTLCreateSystemDefaultDevice();   // a system singleton
    uint64_t t0 = now_ns();
    const char *ds = getenv("DM_MEMSTAT_DUMP");
    char *end = NULL;
    long dump_at = ds && *ds >= '0' && *ds <= '9' ? strtol(ds, &end, 10) : -1;
    if (end && *end) dump_at = -1;
    char dp[1100];
    snprintf(dp, sizeof dp, "%s.regions", (const char *)p);
    for (int dumped = 0;;) {
        double t = (now_ns() - t0) / 1e9;
        sample(f, t, dev);
        // by the second memstat.tsv prints (%.0f), not by loops: a walk and the sleep together take more than a second
        if (!dumped && dump_at >= 0 && t + 0.5 >= (double)dump_at) {
            dumped = 1;
            if (dump_regions(dp)) LOG("memstat: wrote regions to %s at %.1f s", dp, t);
            else LOG("memstat: cannot write regions to %s", dp);
        }
        sleep(1);
    }
    return NULL;
}

static void memstat_start(void) {
    const char *p = getenv("DM_MEMSTAT");
    if (!p || !*p) return;
    char *path = strdup(p);
    pthread_t th;
    pthread_create(&th, NULL, memstat_thread, path);
    pthread_detach(th);
}

// DM_THRCPU=<tsv>[,seconds (default 10)]: each thread's CPU% (100 = one core) per interval, then the total
#include <mach/thread_info.h>
#define THR_MAX 512
static void *thrcpu_thread(void *p) {
    const char *spec = p;
    char path[1024];
    int iv = 10;
    const char *comma = strchr(spec, ',');
    snprintf(path, sizeof path, "%.*s", comma ? (int)(comma - spec) : (int)strlen(spec), spec);
    if (comma) iv = atoi(comma + 1);
    FILE *f = fopen(path, "w");
    if (!f) return NULL;
    fprintf(f, "seconds\tthread ID\tthread name\tCPU%%\n");
    fflush(f);
    static uint64_t ids[THR_MAX], last[THR_MAX];
    int n = 0;
    uint64_t t0 = now_ns(), tl = t0;
    for (;;) {
        sleep(iv);
        uint64_t t = now_ns();
        double dt = (t - tl) / 1e9, tot = 0;
        tl = t;
        thread_act_array_t th;
        mach_msg_type_number_t nt = 0;
        if (task_threads(mach_task_self(), &th, &nt) != KERN_SUCCESS) continue;
        for (mach_msg_type_number_t i = 0; i < nt; i++) {
            thread_extended_info_data_t ei;
            mach_msg_type_number_t c1 = THREAD_EXTENDED_INFO_COUNT;
            thread_identifier_info_data_t ii;
            mach_msg_type_number_t c2 = THREAD_IDENTIFIER_INFO_COUNT;
            if (thread_info(th[i], THREAD_EXTENDED_INFO, (thread_info_t)&ei, &c1) == KERN_SUCCESS && thread_info(th[i], THREAD_IDENTIFIER_INFO, (thread_info_t)&ii, &c2) == KERN_SUCCESS) {
                uint64_t cpu = ei.pth_user_time + ei.pth_system_time;
                int k = 0;
                while (k < n && ids[k] != ii.thread_id) k++;
                if (k == n && n < THR_MAX) {
                    ids[n] = ii.thread_id;
                    last[n] = cpu;
                    n++;
                } else if (k < n) {
                    double pct = (cpu - last[k]) / 1e9 / dt * 100;
                    last[k] = cpu;
                    tot += pct;
                    if (pct >= 0.5) {
                        char gn[96];
                        pthread_t pt = pthread_from_mach_thread_np(th[i]);
                        const char *nm = pt && thr_name_of(pt, gn, sizeof gn) ? gn : ei.pth_name[0] ? ei.pth_name : "-";
                        fprintf(f, "%.0f\t%llu\t%s\t%.1f\n", (t - t0) / 1e9, ii.thread_id, nm, pct);
                    }
                }
            }
            mach_port_deallocate(mach_task_self(), th[i]);
        }
        vm_deallocate(mach_task_self(), (vm_address_t)th, nt * sizeof *th);
        fprintf(f, "%.0f\t-\ttotal\t%.1f\n", (t - t0) / 1e9, tot);
        fflush(f);
    }
    return NULL;
}
static void thrcpu_start(void) {
    const char *p = getenv("DM_THRCPU");
    if (!p || !*p) return;
    char *spec = strdup(p);
    pthread_t th;
    pthread_create(&th, NULL, thrcpu_thread, spec);
    pthread_detach(th);
}
// not a constructor: the front end sets the launcher's environment first
void dm_diag_samplers_start(void) {
    static atomic_int once;
    if (atomic_exchange(&once, 1)) return;
    memstat_start();
    thrcpu_start();
}

#include <IOKit/IOKitLib.h>
// GPU time by process (AppUsage accumulatedGPUTime, ns): the game's GPU spans include others' work (docs/reference/frame-rate.md#other-apps-gpu-work-inside-the-games-frame)
enum { GU_N = 96 };
typedef struct { int pid; char name[24]; uint64_t ns; } gpu_user;
static int gpu_users(gpu_user *u) {
    io_iterator_t accs = 0;
    int n = 0;
    if (IOServiceGetMatchingServices(kIOMainPortDefault, IOServiceMatching("IOAccelerator"), &accs) != KERN_SUCCESS) return 0;
    for (io_service_t acc; (acc = IOIteratorNext(accs)); IOObjectRelease(acc)) {
        io_iterator_t kids = 0;
        if (IORegistryEntryGetChildIterator(acc, kIOServicePlane, &kids) != KERN_SUCCESS) continue;
        for (io_registry_entry_t c; (c = IOIteratorNext(kids)); IOObjectRelease(c)) {
            NSString *who = CFBridgingRelease(IORegistryEntryCreateCFProperty(c, CFSTR("IOUserClientCreator"), NULL, 0));
            NSArray *use = CFBridgingRelease(IORegistryEntryCreateCFProperty(c, CFSTR("AppUsage"), NULL, 0));
            int pid = 0;
            char name[24] = "";
            const char *w = [who isKindOfClass:NSString.class] ? who.UTF8String : NULL;
            if (!w || ![use isKindOfClass:NSArray.class] || sscanf(w, "pid %d, %23[^\n]", &pid, name) < 1) continue;
            uint64_t ns = 0;
            for (NSDictionary *q in use) if ([q isKindOfClass:NSDictionary.class]) ns += [q[@"accumulatedGPUTime"] unsignedLongLongValue];
            int k = 0;
            while (k < n && u[k].pid != pid) k++;
            if (k < n) {
                u[k].ns += ns;
            } else if (n < GU_N && ns) {
                u[n].pid = pid;
                snprintf(u[n].name, sizeof u[n].name, "%s", name);
                u[n].ns = ns;
                n++;
            }
        }
        IOObjectRelease(kids);
    }
    IOObjectRelease(accs);
    return n;
}
void dm_gpu_share_line(uint64_t frame, double frames) {
    static dispatch_queue_t q;
    if (!q) q = dispatch_queue_create("dm.gpu-share", dispatch_queue_attr_make_with_qos_class(DISPATCH_QUEUE_SERIAL, QOS_CLASS_UTILITY, 0));
    dispatch_async(q, ^{ @autoreleasepool {   // off the frame's thread: the registry walk takes milliseconds
        static gpu_user prev[GU_N];
        static int pn;
        static uint64_t pt;
        gpu_user u[GU_N];
        int n = gpu_users(u), me = getpid();
        uint64_t t = now_ns();
        if (pt && t > pt && n) {
            double s = (t - pt) / 1e9, own = 0, others = 0;
            struct { double ms; const char *name; } top[4] = {{0}};
            for (int i = 0; i < n; i++) {
                int k = 0;
                while (k < pn && prev[k].pid != u[i].pid) k++;
                uint64_t was = k < pn ? prev[k].ns : 0;
                double ms = u[i].ns > was ? (u[i].ns - was) / 1e6 / s : 0;   // a closed command queue takes its time out of the sum
                if (u[i].pid == me) {
                    own = ms;
                    continue;
                }
                others += ms;
                for (int j = 0; j < 4; j++) {
                    if (ms > top[j].ms) {
                        memmove(&top[j + 1], &top[j], sizeof top[0] * (size_t)(3 - j));
                        top[j].ms = ms;
                        top[j].name = u[i].name;
                        break;
                    }
                }
            }
            char list[160] = "";
            size_t o = 0;
            for (int j = 0; j < 4 && top[j].ms >= 1 && o < sizeof list; j++) o += (size_t)snprintf(list + o, sizeof list - o, "%s%s %.0f", j ? ", " : ": ", top[j].name, top[j].ms);
            LOG("[nvn] GPU by process up to frame %llu: the game %.0f ms/s (%.2f ms per frame), other processes %.0f ms/s%s", (unsigned long long)frame, own, frames > 0 ? own * s / frames : 0, others, list);
        }
        memcpy(prev, u, sizeof u);
        pn = n;
        pt = t;
    } });
}
