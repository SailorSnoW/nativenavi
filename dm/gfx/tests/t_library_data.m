// Libraries read from a packed shader image (b-<chain>.img): the image is mapped whole once and each library handed to Metal is a slice of it, which keeps the mapping until
// Metal lets the last one go; when the image cannot be mapped whole, or a slice cannot be made, each library maps its own entry as before. A device that keeps every data
// object it is given stands in for Metal, and the mappings are counted; then Metal itself makes a library of a slice.
#import <Metal/Metal.h>
#include <sys/mman.h>
static void *library_map(void *, size_t, int, int, int, off_t);
static int library_unmap(void *, size_t);
static dispatch_data_t library_subrange(dispatch_data_t, size_t, size_t);
#define mmap library_map
#define munmap library_unmap
#define dispatch_data_create_subrange library_subrange
#include "../nvn/nvn_mtl.m"
#undef mmap
#undef munmap
#undef dispatch_data_create_subrange
void *front_metal_layer(void) { return NULL; }
module_t *module_of(const void *p) { (void)p; return NULL; }
module_t *g_mod; int g_nmod;
void svc_thread_dump(void) {}
uint64_t now_ns(void) { return bp_now(); }
static int checks, failed;
#define CHECK(c, label) do { checks++; if (!(c)) { failed++; fprintf(stderr, "FAIL: %s\n", label); } } while (0)

static _Atomic int live_maps;
static _Atomic size_t live_bytes;   // a mapping's destructor runs on a global queue
static size_t peak_bytes, map_budget = SIZE_MAX;
static int fail_subrange;
static size_t pages(size_t n) { size_t pg = (size_t)getpagesize(); return (n + pg - 1) / pg * pg; }
static void *library_map(void *p, size_t n, int prot, int flags, int fd, off_t off) {
    size_t need = pages(n);
    if (need > map_budget || live_bytes > map_budget - need) { errno = ENOMEM; return MAP_FAILED; }
    void *v = mmap(p, n, prot, flags, fd, off);
    if (v != MAP_FAILED) { live_maps++; live_bytes += need; peak_bytes = MAX(peak_bytes, (size_t)live_bytes); }
    return v;
}
static int library_unmap(void *p, size_t n) { int r = munmap(p, n); if (!r) { live_bytes -= pages(n); live_maps--; } return r; }
static dispatch_data_t library_subrange(dispatch_data_t d, size_t off, size_t sz) { return fail_subrange ? nil : dispatch_data_create_subrange(d, off, sz); }

@interface LibraryDevice : NSObject { @public NSMutableArray *data; }
@end
@implementation LibraryDevice
- (id)newLibraryWithData:(dispatch_data_t)d error:(NSError **)error { (void)error; if (!data) data = [NSMutableArray array]; [data addObject:d]; return [NSObject new]; }
@end

static int same_bytes(dispatch_data_t d, NSData *want) {
    const void *p = NULL; size_t n = 0; dispatch_data_t m = dispatch_data_create_map(d, &p, &n);
    return m && n == want.length && !memcmp(p, want.bytes, n);
}
static void settle(void) { for (int i = 0; i < 200 && live_maps; i++) usleep(10000); }
// The folder packed into folder.img by the build's own packer, which removes the folder: the libraries are then read from the image only
static int pack(NSString *folder, NSArray<NSData *> *bytes) {
    [NSFileManager.defaultManager createDirectoryAtPath:folder withIntermediateDirectories:YES attributes:nil error:nil];
    for (NSUInteger i = 0; i < bytes.count; i++) [bytes[i] writeToFile:[folder stringByAppendingFormat:@"/lib%lu.metallib", (unsigned long)i] atomically:YES];
    NSString *packer = [[@(__FILE__) stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"../../tools/shader_lib.py"];
    NSTask *t = [NSTask new]; t.executableURL = [NSURL fileURLWithPath:@"/usr/bin/env"]; t.arguments = @[@"python3", packer, @"pack", folder];
    if (![t launchAndReturnError:nil]) return 0;
    [t waitUntilExit];
    return t.terminationStatus == 0 && ![NSFileManager.defaultManager fileExistsAtPath:folder];
}
// A new image: the next library read opens it and tries the whole mapping again
static void image_forget(void) {
    romfs_image_close(atomic_exchange(&g_msl_img, NULL));
    atomic_store(&g_msl_img_whole, 0); g_msl_img_data = nil; g_msl_img_base = NULL; g_msl_img_len = 0;
}

int main(void) { @autoreleasepool {
    char tmp[] = "/tmp/t_library_data.XXXXXX"; if (!mkdtemp(tmp)) return 2;
    NSString *folder = [@(tmp) stringByAppendingPathComponent:@"b-test"];
    NSString *lib0 = [folder stringByAppendingPathComponent:@"lib0.metallib"], *lib1 = [folder stringByAppendingPathComponent:@"lib1.metallib"];
    NSString *image = [folder stringByAppendingString:@".img"];
    NSMutableData *b0 = [NSMutableData dataWithLength:65537], *b1 = [NSMutableData dataWithLength:65537];   // the second one at an offset no page starts at
    if (!b0 || !b1) return 2;
    for (NSUInteger i = 0; i < b0.length; i++) { ((uint8_t *)b0.mutableBytes)[i] = (uint8_t)(i * 17); ((uint8_t *)b1.mutableBytes)[i] = (uint8_t)(i * 31 + 7); }
    LibraryDevice *dev = [LibraryDevice new]; g_dev = (id)dev;
    g_msl_dir = folder;

    // Mapped whole once: 64 libraries, one mapping, each its own bytes and content digest
    CHECK(pack(folder, @[b0, b1]), "two libraries packed into an image");
    size_t img_size = (size_t)[[NSFileManager.defaultManager attributesOfItemAtPath:image error:nil] fileSize];
    @autoreleasepool { for (int i = 0; i < 32; i++) {
        id l0 = lib_from_file(lib0, NULL), l1 = lib_from_file(lib1, NULL);
        CHECK(l0 && l1, "a library of the image loads");
        if (!l0 || !l1) continue;
        CHECK([objc_getAssociatedObject(l0, &g_lib_tag) isEqual:lib_digest(b0.bytes, b0.length)] && [objc_getAssociatedObject(l1, &g_lib_tag) isEqual:lib_digest(b1.bytes, b1.length)],
              "a slice keeps its library's content digest");
    } }
    CHECK(atomic_load(&g_msl_img_whole) == 1, "the image is mapped whole");
    CHECK(live_maps == 1 && peak_bytes == pages(img_size), "one mapping of the whole image for all 64 libraries");
    int exact = dev->data.count == 64;
    for (NSUInteger i = 0; i < dev->data.count; i++) exact &= same_bytes(dev->data[i], i & 1 ? b1 : b0);
    CHECK(exact, "Metal is handed each library's own bytes");

    // A slice that cannot be made: the entry is mapped on its own, and the library still loads
    fail_subrange = 1;
    @autoreleasepool { CHECK(lib_from_file(lib1, NULL) != nil && live_maps == 2, "without a slice the entry is mapped on its own"); }
    fail_subrange = 0;

    // The mapping outlives the image's own data and the file: the slices Metal holds keep it, and it goes with the last of them
    [NSFileManager.defaultManager removeItemAtPath:image error:nil];
    image_forget();
    CHECK(live_maps == 2, "the whole mapping stays while Metal holds slices of it");
    exact = 1;
    for (NSUInteger i = 0; i < 64; i++) exact &= same_bytes(dev->data[i], i & 1 ? b1 : b0);
    CHECK(exact, "the slices read the library bytes after the image is removed");
    dev->data = nil; settle();
    CHECK(live_maps == 0 && live_bytes == 0, "every mapping goes with the last library");

    // An image that cannot be mapped whole (room for one entry, not the image): each library maps its own entry, and loads
    CHECK(pack(folder, @[b0, b1, b0]), "an image of three libraries packed");
    img_size = (size_t)[[NSFileManager.defaultManager attributesOfItemAtPath:image error:nil] fileSize];
    map_budget = 2 * pages(b1.length + (size_t)getpagesize());
    CHECK(pages(img_size) > map_budget, "the budget holds two entries but not the image");
    @autoreleasepool { for (int i = 0; i < 2; i++) {
        id l1 = lib_from_file(lib1, NULL);
        CHECK(l1 && [objc_getAssociatedObject(l1, &g_lib_tag) isEqual:lib_digest(b1.bytes, b1.length)], "an entry mapped on its own loads with its digest");
    } }
    CHECK(atomic_load(&g_msl_img_whole) == 2, "the whole mapping was refused");
    CHECK(live_maps == 2 && dev->data.count == 2 && same_bytes(dev->data[0], b1) && same_bytes(dev->data[1], b1), "one mapping per library Metal holds, with its bytes");
    dev->data = nil; settle();
    CHECK(live_maps == 0, "the entries' mappings go with their libraries");

    // Metal's own device takes a slice at an offset no page starts at: a library compiled here, packed after another file
    map_budget = SIZE_MAX; image_forget();
    NSString *src = [@(tmp) stringByAppendingPathComponent:@"k.metal"], *air = [@(tmp) stringByAppendingPathComponent:@"k.air"], *ml = [@(tmp) stringByAppendingPathComponent:@"k.metallib"];
    [@"kernel void k(device uint *p [[buffer(0)]]) { p[0] = 7; }\n" writeToFile:src atomically:NO encoding:NSUTF8StringEncoding error:nil];
    int built = 1;
    for (NSArray *args in @[@[@"-sdk", @"macosx", @"metal", @"-c", src, @"-o", air], @[@"-sdk", @"macosx", @"metallib", air, @"-o", ml]]) {   // the compiler with its arguments, no shell
        NSTask *t = [NSTask new]; t.executableURL = [NSURL fileURLWithPath:@"/usr/bin/xcrun"]; t.arguments = args;
        if (![t launchAndReturnError:nil]) { built = 0; break; }
        [t waitUntilExit]; built &= !t.terminationStatus;
    }
    NSData *kb = built ? [NSData dataWithContentsOfFile:ml] : nil;
    CHECK(kb != nil, "a metallib compiled");
    if (kb) {
        CHECK(pack(folder, @[b0, kb]), "the metallib packed after a library of 65,537 bytes");
        g_dev = MTLCreateSystemDefaultDevice();
        NSError *error = nil; id<MTLLibrary> lk = lib_from_file(lib1, &error);
        CHECK(atomic_load(&g_msl_img_whole) == 1 && lk && [lk newFunctionWithName:@"k"], "Metal makes the library from a slice of the whole image");
        if (!lk) fprintf(stderr, "%s\n", error.localizedDescription.UTF8String);
    }

    image_forget(); g_msl_dir = nil;
    [NSFileManager.defaultManager removeItemAtPath:@(tmp) error:nil];
    printf("t_library_data: %d checks, %d failed\n", checks, failed); return failed != 0;
} }
