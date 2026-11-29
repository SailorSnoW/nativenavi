// The game view's layer between SDR and HDR (../front_hdr_apple.h) on a real CAMetalLayer: SDR is BGRA8Unorm in kCGColorSpaceSRGB with EDR off, HDR RGBA16Float in
// kCGColorSpaceExtendedLinearSRGB with EDR on, and back to SDR restores kCGColorSpaceSRGB (never NULL), also from a Display P3 or NULL colour space
#import "../front_hdr_apple.h"
#include <string.h>

static int checks, fails;
#define CHECK(c, msg) do { checks++; if (!(c)) { fails++; fprintf(stderr, "FAIL: %s (line %d)\n", msg, __LINE__); } } while (0)

static int cs_is(CGColorSpaceRef cs, CFStringRef name) {
    if (!cs) return 0;
    CGColorSpaceRef want = CGColorSpaceCreateWithName(name);
    int eq = want && CFEqual(cs, want);
    if (want) CGColorSpaceRelease(want);
    return eq;
}

int main(void) {
    @autoreleasepool {
        CAMetalLayer *layer = [CAMetalLayer layer];
        layer.device = MTLCreateSystemDefaultDevice();
        CHECK(layer != nil, "CAMetalLayer created");

        front_hdr_layer_apply(layer, 0);
        CHECK(layer.pixelFormat == MTLPixelFormatBGRA8Unorm, "SDR: BGRA8Unorm");
        CHECK(!layer.wantsExtendedDynamicRangeContent, "SDR: EDR off");
        CHECK(cs_is(layer.colorspace, kCGColorSpaceSRGB), "SDR: kCGColorSpaceSRGB");

        front_hdr_layer_apply(layer, 1);
        CHECK(layer.pixelFormat == MTLPixelFormatRGBA16Float, "HDR: RGBA16Float");
        CHECK(layer.wantsExtendedDynamicRangeContent, "HDR: EDR on");
        CHECK(cs_is(layer.colorspace, kCGColorSpaceExtendedLinearSRGB), "HDR: kCGColorSpaceExtendedLinearSRGB");

        front_hdr_layer_apply(layer, 0);
        CHECK(layer.pixelFormat == MTLPixelFormatBGRA8Unorm, "back to SDR: BGRA8Unorm");
        CHECK(!layer.wantsExtendedDynamicRangeContent, "back to SDR: EDR off");
        CHECK(cs_is(layer.colorspace, kCGColorSpaceSRGB), "back to SDR: kCGColorSpaceSRGB, not NULL");

        front_hdr_layer_apply(layer, 1);
        front_hdr_layer_apply(layer, 1);
        CHECK(layer.pixelFormat == MTLPixelFormatRGBA16Float && layer.wantsExtendedDynamicRangeContent && cs_is(layer.colorspace, kCGColorSpaceExtendedLinearSRGB), "HDR twice: unchanged");
        front_hdr_layer_apply(layer, 0);
        front_hdr_layer_apply(layer, 0);
        CHECK(layer.pixelFormat == MTLPixelFormatBGRA8Unorm && !layer.wantsExtendedDynamicRangeContent && cs_is(layer.colorspace, kCGColorSpaceSRGB), "SDR twice: unchanged");

        CGColorSpaceRef p3 = CGColorSpaceCreateWithName(kCGColorSpaceExtendedLinearDisplayP3);
        layer.pixelFormat = MTLPixelFormatRGBA16Float;
        layer.wantsExtendedDynamicRangeContent = YES;
        layer.colorspace = p3;
        CGColorSpaceRelease(p3);
        front_hdr_layer_apply(layer, 0);
        CHECK(layer.pixelFormat == MTLPixelFormatBGRA8Unorm && cs_is(layer.colorspace, kCGColorSpaceSRGB), "from extended linear Display P3 to SDR: kCGColorSpaceSRGB");
        layer.colorspace = NULL;
        front_hdr_layer_apply(layer, 0);
        CHECK(cs_is(layer.colorspace, kCGColorSpaceSRGB), "from NULL to SDR: kCGColorSpaceSRGB");
        layer.colorspace = NULL;
        front_hdr_layer_apply(layer, 1);
        CHECK(cs_is(layer.colorspace, kCGColorSpaceExtendedLinearSRGB), "from NULL to HDR: kCGColorSpaceExtendedLinearSRGB");

        front_hdr_layer_apply(nil, 0);
        front_hdr_layer_apply(nil, 1);
        char buf[96];
        CHECK(!strcmp(front_hdr_space_name(NULL, buf, sizeof buf), "none (not colour-matched)"), "the log's name of no colour space");
        CGColorSpaceRef srgb = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
        CHECK(!strcmp(front_hdr_space_name(srgb, buf, sizeof buf), "kCGColorSpaceSRGB"), "the log's name of sRGB");
        CGColorSpaceRelease(srgb);
        CGColorSpaceRef ext = CGColorSpaceCreateWithName(kCGColorSpaceExtendedLinearSRGB);
        CHECK(!strcmp(front_hdr_space_name(ext, buf, sizeof buf), "kCGColorSpaceExtendedLinearSRGB"), "the log's name of extended linear sRGB");
        CGColorSpaceRelease(ext);

        printf("front hdr layer: %d checks, %d failed\n", checks, fails);
        return fails != 0;
    }
}
