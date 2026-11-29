// The game view's CAMetalLayer for SDR and HDR (front_mac.m; front.h front_layer_hdr): each labelled with the colours of the values the present writes into it, never left to
// Core Animation's default for the format or NULL (no colour matching at all, CAMetalLayer.h): docs/reference/rendering.md#hdr-colours-more-saturated-than-off-and-off-after-hdr
//   SDR (hdr == 0): BGRA8Unorm in kCGColorSpaceSRGB, wantsExtendedDynamicRangeContent off
//   HDR (hdr != 0): RGBA16Float in kCGColorSpaceExtendedLinearSRGB, wantsExtendedDynamicRangeContent on
// In one CATransaction with actions disabled; the colour space after the format, which Core Animation can give a default.
#pragma once
#import <QuartzCore/CAMetalLayer.h>
#import <QuartzCore/CATransaction.h>
#import <Metal/Metal.h>
#include <stdio.h>

static inline void front_hdr_layer_apply(CAMetalLayer *layer, int hdr) {
    if (!layer) return;
    [CATransaction begin];
    [CATransaction setDisableActions:YES];
    layer.wantsExtendedDynamicRangeContent = hdr != 0;
    layer.pixelFormat = hdr ? MTLPixelFormatRGBA16Float : MTLPixelFormatBGRA8Unorm;
    CGColorSpaceRef cs = CGColorSpaceCreateWithName(hdr ? kCGColorSpaceExtendedLinearSRGB : kCGColorSpaceSRGB);
    layer.colorspace = cs;
    CGColorSpaceRelease(cs);
    [CATransaction commit];
}

static inline const char *front_hdr_space_name(CGColorSpaceRef cs, char *buf, size_t n) {   // for the log
    CFStringRef s = cs ? CGColorSpaceCopyName(cs) : NULL;
    if (!cs) snprintf(buf, n, "none (not colour-matched)");
    else if (!s || !CFStringGetCString(s, buf, (CFIndex)n, kCFStringEncodingUTF8)) snprintf(buf, n, "an unnamed colour space");
    if (s) CFRelease(s);
    return buf;
}
