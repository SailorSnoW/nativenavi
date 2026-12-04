// The serial-queue haptics adapter with fake engines and HID devices.
#import <Foundation/Foundation.h>
#import <IOKit/IOKitLib.h>
#import <IOKit/hid/IOHIDDevice.h>
#include <assert.h>
#include <stdatomic.h>
#include <time.h>

static int test_clock_gettime(clockid_t clock, struct timespec *t);
static dispatch_time_t test_dispatch_time(dispatch_time_t when, int64_t delta);
static void test_dispatch_after(dispatch_time_t when, dispatch_queue_t target, dispatch_block_t block);
static kern_return_t test_matching_services(mach_port_t port, CFDictionaryRef match CF_RELEASES_ARGUMENT, io_iterator_t *it);
static io_object_t test_iterator_next(io_iterator_t it);
static kern_return_t test_object_release(io_object_t o);
static kern_return_t test_entry_id(io_registry_entry_t s, uint64_t *id);
static IOHIDDeviceRef test_device_create(CFAllocatorRef a, io_service_t s);
static CFTypeRef test_device_property(IOHIDDeviceRef d, CFStringRef key);
static IOReturn test_device_open(IOHIDDeviceRef d, IOOptionBits o);
static IOReturn test_device_close(IOHIDDeviceRef d, IOOptionBits o);
static IOReturn test_device_report(IOHIDDeviceRef d, IOHIDReportType t, CFIndex id, const uint8_t *r, CFIndex n);
// dispatch_after need not submit its block before a sleep plus dispatch_sync ends: timers are delivered explicitly.
#define clock_gettime test_clock_gettime
#define dispatch_time test_dispatch_time
#define dispatch_after test_dispatch_after
#define IOServiceGetMatchingServices test_matching_services
#define IOIteratorNext test_iterator_next
#define IOObjectRelease test_object_release
#define IORegistryEntryGetRegistryEntryID test_entry_id
#define IOHIDDeviceCreate test_device_create
#define IOHIDDeviceGetProperty test_device_property
#define IOHIDDeviceOpen test_device_open
#define IOHIDDeviceClose test_device_close
#define IOHIDDeviceSetReport test_device_report
#import "../haptics_apple.m"
#undef IOServiceGetMatchingServices
#undef IOIteratorNext
#undef IOObjectRelease
#undef IORegistryEntryGetRegistryEntryID
#undef IOHIDDeviceCreate
#undef IOHIDDeviceGetProperty
#undef IOHIDDeviceOpen
#undef IOHIDDeviceClose
#undef IOHIDDeviceSetReport
#undef clock_gettime
#undef dispatch_time
#undef dispatch_after

@interface TestTimer : NSObject
@property dispatch_time_t deadline;
@property(copy) dispatch_block_t block;
@end
@implementation TestTimer
@end
static _Atomic uint64_t testTime = 100 * NSEC_PER_SEC;
static NSMutableArray<TestTimer *> *timers;   // the adapter's serial queue's, like its engines
static int test_clock_gettime(clockid_t clock, struct timespec *t) {
    assert(clock == CLOCK_MONOTONIC);
    uint64_t ns = atomic_load(&testTime);
    t->tv_sec = ns / NSEC_PER_SEC; t->tv_nsec = ns % NSEC_PER_SEC;
    return 0;
}
static dispatch_time_t test_dispatch_time(dispatch_time_t when, int64_t delta) {
    assert(when == DISPATCH_TIME_NOW && delta >= 0);
    return atomic_load(&testTime) + delta;
}
static void test_dispatch_after(dispatch_time_t when, dispatch_queue_t target, dispatch_block_t block) {
    assert(target == queue && dispatch_get_specific(&queue));
    TestTimer *timer = [TestTimer new]; timer.deadline = when; timer.block = block;
    [timers addObject:timer];
}

@interface TestPlayer : NSObject
@property BOOL loopEnabled, isMuted;
@property int starts, stops;
@property NSMutableArray<NSNumber *> *levels;
@property BOOL failStart, failSend, raiseSend;
@end
@implementation TestPlayer
- (instancetype)init { if ((self = [super init])) _levels = [NSMutableArray new]; return self; }
- (BOOL)startAtTime:(NSTimeInterval)t error:(NSError **)e { (void)t; (void)e; self.starts++; return !self.failStart; }
- (BOOL)stopAtTime:(NSTimeInterval)t error:(NSError **)e { (void)t; (void)e; self.stops++; return YES; }
- (BOOL)sendParameters:(NSArray<CHHapticDynamicParameter *> *)p atTime:(NSTimeInterval)t error:(NSError **)e {
    (void)t; (void)e;
    if (self.raiseSend) [NSException raise:@"com.apple.CoreHaptics" format:@"-[CHHapticEngine checkEngineRunning:]: self.running"];
    if (self.failSend) return NO;
    for (CHHapticDynamicParameter *v in p) if ([v.parameterID isEqual:CHHapticDynamicParameterIDHapticIntensityControl]) [self.levels addObject:@(v.value)];
    return YES;
}
@end
@interface TestEngine : NSObject
@property BOOL playsHapticsOnly, autoShutdownEnabled;
@property(copy) void (^resetHandler)(void);
@property(copy) void (^stoppedHandler)(CHHapticEngineStoppedReason);
@property TestPlayer *testPlayer;
@property int starts, stops;
@property BOOL fail;
@property BOOL failPattern, failPlayer, failSend, handlersAtStart, resetDuringStart, noAdvanced, broken;
@property int plainPlayers;
@property(readonly) NSTimeInterval currentTime;
@property(copy) void (^startingReset)(void);
@end
@implementation TestEngine
- (NSTimeInterval)currentTime { return now(); }
- (BOOL)startAndReturnError:(NSError **)e {
    self.starts++; self.handlersAtStart = self.resetHandler && self.stoppedHandler;
    self.startingReset = self.resetHandler;
    if (self.resetDuringStart && self.resetHandler) self.resetHandler();
    if ((self.fail || self.broken) && e) *e = [NSError errorWithDomain:CoreHapticsErrorDomain code:CHHapticErrorCodeServerInitFailed userInfo:nil];
    return !self.fail && !self.broken;
}
- (void)stopWithCompletionHandler:(CHHapticCompletionHandler)handler { self.stops++; if (handler) handler(nil); }
- (id<CHHapticAdvancedPatternPlayer>)createAdvancedPlayerWithPattern:(CHHapticPattern *)p error:(NSError **)e {
    (void)p;
    if (self.failPattern || self.noAdvanced) {   // gamecontrollerd's answer when it offers no advanced players; the engine is unusable after it
        if (e) *e = [NSError errorWithDomain:NSCocoaErrorDomain code:NSXPCConnectionInterrupted userInfo:nil];
        self.broken = YES; return nil;
    }
    self.testPlayer = [TestPlayer new]; self.testPlayer.failStart = self.failPlayer; self.testPlayer.failSend = self.failSend;
    return (id)self.testPlayer;
}
- (id<CHHapticPatternPlayer>)createPlayerWithPattern:(CHHapticPattern *)p error:(NSError **)e {
    assert(p);
    if (self.failPattern || self.broken) {
        if (e) *e = [NSError errorWithDomain:CoreHapticsErrorDomain code:CHHapticErrorCodeServerInitFailed userInfo:nil];
        return nil;
    }
    self.plainPlayers++;
    self.testPlayer = [TestPlayer new]; self.testPlayer.failStart = self.failPlayer; self.testPlayer.failSend = self.failSend;
    return (id)self.testPlayer;
}
@end
@interface TestHaptics : NSObject
@property NSSet *supportedLocalities;
@property NSMutableArray<TestEngine *> *engines;
@property NSMutableArray<GCHapticsLocality> *requestedLocalities;
@property int attempts, failureStage, failureAttempt;
@property BOOL noAdvanced;
@end
@implementation TestHaptics
- (instancetype)init {
    if ((self = [super init])) {
        _supportedLocalities = [NSSet setWithObject:GCHapticsLocalityDefault];
        _engines = [NSMutableArray new]; _requestedLocalities = [NSMutableArray new];
    }
    return self;
}
- (CHHapticEngine *)createEngineWithLocality:(GCHapticsLocality)locality {
    assert([self.supportedLocalities containsObject:locality]);
    self.attempts++;
    [self.requestedLocalities addObject:locality];
    BOOL failing = self.attempts == (self.failureAttempt ?: 1);
    if (failing && self.failureStage == 1) return nil;
    TestEngine *e = [TestEngine new]; [self.engines addObject:e]; e.noAdvanced = self.noAdvanced;
    if (failing) {
        e.fail = self.failureStage == 2; e.failPattern = self.failureStage == 3;
        e.failPlayer = self.failureStage == 4; e.failSend = self.failureStage == 5;
        e.resetDuringStart = self.failureStage == 2;
    }
    return (id)e;
}
@end
@interface TestController : NSObject
@property TestHaptics *haptics;
@property NSString *vendorName, *productCategory;
@end
@implementation TestController
@end
@interface TestHid : NSObject
@property io_service_t service;
@property int vendor, product, page, usage, opens, closes, reportAttempts;
@property BOOL bluetooth, synthetic, failOpen, failReport;
@property IOReturn reportError;
@property dispatch_semaphore_t writeStarted, writeGate;
@property NSString *transport;
@property NSData *report;
@property NSMutableArray<NSData *> *reports;
@end
@implementation TestHid
- (instancetype)init { if ((self = [super init])) _reports = [NSMutableArray new]; return self; }
@end
@interface TestHandle : NSObject
@property TestHid *hid;
@end
@implementation TestHandle
@end
#define HID_ITERATOR 77
static NSMutableArray<TestHid *> *registry;
static NSArray<TestHid *> *listed;
static NSUInteger listedNext;
static int objects;
static TestHid *hid_add_vp(int vendor, int product) {
    static io_service_t next = 1000;
    TestHid *h = [TestHid new]; h.service = next++; h.vendor = vendor; h.product = product; h.page = 1; h.usage = 5; h.bluetooth = YES;
    [registry addObject:h]; return h;
}
static TestHid *hid_add(int product) { return hid_add_vp(0x054C, product); }
static TestHid *hid_of(int player) {
    __block IOHIDDeviceRef d; dispatch_sync(queue, ^{ d = ds4[player].dev; });
    return d ? ((__bridge TestHandle *)d).hid : nil;
}
static TestHid *pro_of(int player) {
    __block IOHIDDeviceRef d; dispatch_sync(queue, ^{ d = pro[player].dev; });
    return d ? ((__bridge TestHandle *)d).hid : nil;
}
static TestHid *erm_hid_of(int player) {
    __block IOHIDDeviceRef d; dispatch_sync(queue, ^{ d = erm_hid[player].io ? erm_hid[player].io->dev : NULL; });
    return d ? ((__bridge TestHandle *)d).hid : nil;
}
static kern_return_t test_matching_services(mach_port_t port, CFDictionaryRef match, io_iterator_t *it) {
    (void)port;
    int vendor = [(__bridge NSNumber *)CFDictionaryGetValue(match, CFSTR(kIOHIDVendorIDKey)) intValue];
    assert(!listed && (vendor == 0x054C || vendor == 0x057E || vendor == 0x2DC8 || vendor == 0x18D1 || vendor == 0x0171));
    CFRelease(match);
    NSMutableArray<TestHid *> *want = [NSMutableArray new];
    for (TestHid *h in registry) if (h.vendor == vendor) [want addObject:h];
    listed = want; listedNext = 0; objects++; *it = HID_ITERATOR;
    return KERN_SUCCESS;
}
static io_object_t test_iterator_next(io_iterator_t it) {
    assert(it == HID_ITERATOR);
    if (listedNext == listed.count) return 0;
    objects++; return listed[listedNext++].service;
}
static kern_return_t test_object_release(io_object_t o) {
    objects--; if (o == HID_ITERATOR) listed = nil;
    return KERN_SUCCESS;
}
static TestHid *hid_listed(io_service_t s) {
    for (TestHid *h in listed) if (h.service == s) return h;
    abort();
}
static kern_return_t test_entry_id(io_registry_entry_t s, uint64_t *id) { *id = hid_listed(s).service; return KERN_SUCCESS; }
static IOHIDDeviceRef test_device_create(CFAllocatorRef a, io_service_t s) {
    (void)a;
    TestHandle *handle = [TestHandle new]; handle.hid = hid_listed(s);
    return (__bridge_retained IOHIDDeviceRef)handle;
}
static CFTypeRef test_device_property(IOHIDDeviceRef d, CFStringRef key) {
    TestHid *h = ((__bridge TestHandle *)d).hid;
    if (CFEqual(key, CFSTR(kIOHIDGCSyntheticDeviceKey))) return h.synthetic ? kCFBooleanTrue : NULL;
    if (CFEqual(key, CFSTR(kIOHIDProductIDKey))) return (__bridge CFTypeRef)@(h.product);
    if (CFEqual(key, CFSTR(kIOHIDPrimaryUsagePageKey))) return (__bridge CFTypeRef)@(h.page);
    if (CFEqual(key, CFSTR(kIOHIDPrimaryUsageKey))) return (__bridge CFTypeRef)@(h.usage);
    assert(CFEqual(key, CFSTR(kIOHIDTransportKey)));
    return (__bridge CFTypeRef)(h.transport ?: (h.bluetooth ? @"Bluetooth" : @"USB"));
}
static IOReturn test_device_open(IOHIDDeviceRef d, IOOptionBits o) {
    TestHid *h = ((__bridge TestHandle *)d).hid; assert(o == kIOHIDOptionsTypeNone);
    if (h.failOpen) return kIOReturnNotPermitted;
    h.opens++; return kIOReturnSuccess;
}
static IOReturn test_device_close(IOHIDDeviceRef d, IOOptionBits o) { (void)o; ((__bridge TestHandle *)d).hid.closes++; return kIOReturnSuccess; }
static IOReturn test_device_report(IOHIDDeviceRef d, IOHIDReportType t, CFIndex id, const uint8_t *r, CFIndex n) {
    TestHid *h = ((__bridge TestHandle *)d).hid;
    assert(t == kIOHIDReportTypeOutput && id == r[0] && h.opens > h.closes);
    if (h.writeStarted) dispatch_semaphore_signal(h.writeStarted);
    if (h.writeGate) dispatch_semaphore_wait(h.writeGate, DISPATCH_TIME_FOREVER);
    h.reportAttempts++;
    if (![registry containsObject:h]) return kIOReturnNoDevice;
    if (h.reportError != kIOReturnSuccess) return h.reportError;
    if (h.failReport) return kIOReturnError;
    h.report = [NSData dataWithBytes:r length:n];
    [h.reports addObject:h.report];
    return kIOReturnSuccess;
}
static dm_haptic_state recordedSink;
static void test_sink(const dm_haptic_state *s) { recordedSink = *s; }
static float rumble_gain(const char *e, float current) {   // DM_RUMBLE_GAIN as dm_haptics_apple_init reads it
    if (e) setenv("DM_RUMBLE_GAIN", e, 1); else unsetenv("DM_RUMBLE_GAIN");
    env_clamped("DM_RUMBLE_GAIN", RUMBLE_GAIN_MAX, &current);
    unsetenv("DM_RUMBLE_GAIN");
    return current;
}
static void drain(void) {
    for (;;) {
        dispatch_sync(queue, ^{});
        dispatch_sync(queue, ^{});
        if (!dispatch_group_wait(erm_hid_grp(), DISPATCH_TIME_NOW)) break;
        dispatch_group_wait(erm_hid_grp(), DISPATCH_TIME_FOREVER);
    }
}
static void advance(NSTimeInterval seconds) {
    uint64_t end = atomic_load(&testTime) + (uint64_t)llround(seconds * NSEC_PER_SEC);
    for (;;) {
        __block BOOL fired = NO;
        dispatch_sync(queue, ^{
            TestTimer *next = nil;
            for (TestTimer *timer in timers)
                if (timer.deadline <= end && (!next || timer.deadline < next.deadline)) next = timer;
            if (!next) { atomic_store(&testTime, end); return; }
            atomic_store(&testTime, next.deadline); [timers removeObject:next];
            next.block(); fired = YES;
        });
        drain();
        if (!fired) return;
    }
}
static void expire_retries(void) {
    dispatch_sync(queue, ^{ for (DmRumbleChannel *c in channels[0]) c.retryAfter = 0; });
}
static void send_pair(float left, float right) {
    dm_vibration_update u[] = {{0, 0, {left, 160, 0, 320}}, {0, 1, {right, 160, 0, 320}}};
    dm_haptics_send(u, 2); drain();
}
static void t_joycon_recovery(NSSet *localities, GCHapticsLocality left, GCHapticsLocality right) {
    // a refused factory or engine start retries that same actuator, never Default
    for (int side = 0; side < 2; side++) for (int stage = 1; stage <= 2; stage++) for (int plain = 0; plain < 2; plain++) {
        TestController *controller = [TestController new]; TestHaptics *h = [TestHaptics new]; controller.haptics = h;
        h.supportedLocalities = localities; h.failureStage = stage; h.noAdvanced = plain;
        h.failureAttempt = plain ? 2 : 1;
        dm_haptics_apple_controller(0, (id)controller); drain();
        NSArray<DmRumbleChannel *> *route = channels[0];
        send_pair(side ? 0 : 0.6, side ? 0.6 : 0);
        assert(h.attempts == h.failureAttempt && channels[0] == route && route.count == 2);
        assert(!route[0].fallback && !route[1].fallback && route[0].motor == 0 && route[1].motor == 1);
        assert(dm_haptics_actual(0, side).amplitude_low == 0);
        void (^lateReset)(void) = h.engines.lastObject.startingReset;
        for (int i = 0; i < 3; i++) send_pair(side ? 0 : 0.6, side ? 0.6 : 0);
        assert(h.attempts == h.failureAttempt);
        send_pair(side ? 0.4 : 0, side ? 0 : 0.4);
        TestEngine *other = h.engines.lastObject;
        assert(h.attempts == h.failureAttempt + (plain ? 2 : 1) && other.testPlayer.levels.lastObject.floatValue == 0.4f);
        expire_retries(); send_pair(side ? 0.4 : 0.6, side ? 0.6 : 0.4);
        TestEngine *recovered = h.engines.lastObject;
        GCHapticsLocality failedLocality = side ? right : left, otherLocality = side ? left : right;
        NSArray *want = plain ? @[failedLocality, failedLocality, otherLocality, otherLocality, failedLocality] : @[failedLocality, otherLocality, failedLocality];
        assert([h.requestedLocalities isEqual:want] && channels[0] == route);
        assert((id)route[1 - side].engine == other && recovered != other);
        if (lateReset) { lateReset(); drain(); }
        assert(recovered.testPlayer.levels.lastObject.floatValue == 0.6f && other.testPlayer.levels.lastObject.floatValue == 0.4f);
        assert(dm_haptics_actual(0, side).amplitude_low == 0.6f && dm_haptics_actual(0, 1 - side).amplitude_low == 0.4f);
        send_pair(0, 0);
    }
}
static void t_joycon_lifetime(NSSet *localities, GCHapticsLocality left, GCHapticsLocality right) {
    // controller objects replaced on a physical split/join: old callbacks must be stale
    TestController *pair = [TestController new]; pair.haptics = [TestHaptics new];
    pair.haptics.supportedLocalities = localities; pair.haptics.noAdvanced = YES;
    dm_haptics_apple_controller(0, (id)pair); send_pair(0.2, 0.7);
    NSArray<DmRumbleChannel *> *oldRoute = channels[0];
    TestEngine *oldLeft = pair.haptics.engines[1], *oldRight = pair.haptics.engines[3];
    void (^oldReset)(void) = oldLeft.resetHandler;
    void (^oldStopped)(CHHapticEngineStoppedReason) = oldRight.stoppedHandler;
    dm_haptic_state oldPair = {0, dm_haptics_epoch(0), {{1, 160, 0, 320}, {1, 160, 0, 320}}};
    TestController *singleLeft = [TestController new], *singleRight = [TestController new];
    singleLeft.haptics = [TestHaptics new]; singleRight.haptics = [TestHaptics new];
    singleLeft.haptics.supportedLocalities = [NSSet setWithObjects:GCHapticsLocalityDefault, left, nil];
    singleRight.haptics.supportedLocalities = [NSSet setWithObjects:GCHapticsLocalityDefault, right, nil];
    singleLeft.haptics.noAdvanced = singleRight.haptics.noAdvanced = YES;
    dm_haptics_apple_controller(0, (id)singleLeft); dm_haptics_apple_controller(1, (id)singleRight); drain();
    assert(oldLeft.testPlayer.levels.lastObject.floatValue == 0 && oldRight.testPlayer.levels.lastObject.floatValue == 0);
    dm_vibration_update u[] = {{0, 0, {0.4, 160, 0, 320}}, {1, 1, {0.6, 160, 0, 320}}};
    dm_haptics_send(u, 2); drain();
    TestEngine *splitLeft = singleLeft.haptics.engines.lastObject, *splitRight = singleRight.haptics.engines.lastObject;
    assert(splitLeft.testPlayer.levels.lastObject.floatValue == 0.4f && splitRight.testPlayer.levels.lastObject.floatValue == 0.6f);
    NSArray<DmRumbleChannel *> *leftRoute = channels[0], *rightRoute = channels[1];
    dm_haptic_state oldSingle = {1, dm_haptics_epoch(1), {{1, 160, 0, 320}, {1, 160, 0, 320}}};
    dm_haptics_apple_controller(0, nil); dm_haptics_apple_controller(1, nil);
    dm_haptics_apple_controller(0, (id)pair); drain();
    assert(pair.haptics.attempts == 4 && !(dm_haptics_available() & 2));
    assert(splitLeft.testPlayer.levels.lastObject.floatValue == 0 && splitRight.testPlayer.levels.lastObject.floatValue == 0);
    send_pair(0.5, 0.8);
    TestEngine *joinedLeft = pair.haptics.engines[5], *joinedRight = pair.haptics.engines[7];
    oldReset(); oldStopped(CHHapticEngineStoppedReasonSystemError);
    splitLeft.startingReset(); splitRight.startingReset();
    apply(oldPair); apply(oldSingle); drain();
    advance(1.1);
    assert(oldRoute[0].pattern == nil && oldRoute[1].pattern == nil && leftRoute[0].pattern == nil && rightRoute[0].pattern == nil);
    assert(oldLeft.plainPlayers == 1 && oldRight.plainPlayers == 1 && splitLeft.plainPlayers == 1 && splitRight.plainPlayers == 1);
    assert(oldLeft.stops == 1 && oldRight.stops == 1 && splitLeft.stops == 1 && splitRight.stops == 1);
    assert(joinedLeft.stops == 0 && joinedRight.stops == 0 && joinedLeft.plainPlayers > 1 && joinedRight.plainPlayers > 1);
    assert(dm_haptics_actual(0, 0).amplitude_low == 0.5f && dm_haptics_actual(0, 1).amplitude_low == 0.8f);
    NSArray *joinedRoute = channels[0];
    dm_haptics_apple_controller(0, (id)pair); drain();
    assert(channels[0] == joinedRoute && pair.haptics.attempts == 8 && dm_haptics_actual(0, 1).amplitude_low == 0.8f);
    dm_haptics_apple_controller(0, nil); drain();
    assert(joinedLeft.testPlayer.levels.lastObject.floatValue == 0 && joinedRight.testPlayer.levels.lastObject.floatValue == 0);
    dm_haptics_apple_controller(0, (id)pair); drain();
    assert(pair.haptics.attempts == 8 && dm_haptics_actual(0, 0).amplitude_low == 0 && dm_haptics_actual(0, 1).amplitude_low == 0);
    send_pair(0, 0.3);
    assert(pair.haptics.attempts == 10 && [pair.haptics.requestedLocalities.lastObject isEqual:right]);
    assert(pair.haptics.engines.lastObject.testPlayer.levels.lastObject.floatValue == 0.3f);
    send_pair(0, 0);
}
static int made;
int main(void) { @autoreleasepool {
    queue = dispatch_queue_create("test.rumble", DISPATCH_QUEUE_SERIAL);
    dispatch_queue_set_specific(queue, &queue, &queue, NULL);
    timers = [NSMutableArray new];
    dm_haptics_init(apply, 1); drain();
    // up to RUMBLE_GAIN_MAX; nan and inf keep the gain, leading digits are read and empty is 0
    assert(rumble_gain("12", 1) == 12 && rumble_gain("16", 1) == RUMBLE_GAIN_MAX && rumble_gain("40", 1) == RUMBLE_GAIN_MAX && rumble_gain("-1", 1) == 0);
    assert(rumble_gain("nan", 2) == 2 && rumble_gain("inf", 2) == 2 && rumble_gain("-inf", 2) == 2 && rumble_gain(NULL, 2) == 2);
    assert(rumble_gain("0.5", 1) == 0.5f && rumble_gain("12abc", 1) == 12 && rumble_gain("", 1) == 0);
    TestEngine *left = [TestEngine new], *right = [TestEngine new];
    dispatch_sync(queue, ^{
        channels[0] = [NSMutableArray new];
        add_engine(0, 0, @"test left", ^CHHapticEngine *(NSError **e) { (void)e; made++; return (id)left; });
        add_engine(0, 1, @"test right", ^CHHapticEngine *(NSError **e) { (void)e; made++; return (id)right; });
        dm_haptics_route(0, 1);
    }); drain();
    send_pair(0.2, 0.7);
    assert(left.testPlayer.levels.lastObject.floatValue == 0.2f && right.testPlayer.levels.lastObject.floatValue == 0.7f);
    send_pair(0, 0);
    assert(left.testPlayer.levels.lastObject.floatValue == 0 && right.testPlayer.levels.lastObject.floatValue == 0);
    assert(left.testPlayer.levels.count == 2);
    send_pair(0.4, 0.5);
    advance(1.1);
    assert(left.testPlayer.levels.lastObject.floatValue == 0.4f && left.testPlayer.stops == 0);
    assert(left.starts == 1);
    dm_haptic_state stale = {0, dm_haptics_epoch(0), {{1, 160, 0, 320}, {1, 160, 0, 320}}};
    suspend(DM_HAPTICS_INACTIVE, YES); suspend(DM_HAPTICS_INACTIVE, NO); drain();
    int starts = left.starts; apply(stale); drain(); assert(left.starts == starts);
    send_pair(0.3, 0.6); assert(left.starts == starts + 1);
    void (^oldReset)(void) = left.resetHandler;
    suspend(DM_HAPTICS_INACTIVE, YES); suspend(DM_HAPTICS_INACTIVE, NO); drain();
    send_pair(0.5, 0.5); oldReset(); drain();
    assert(dm_haptics_actual(0, 0).amplitude_low == 0.5f);
    left.resetHandler(); drain(); drain();
    assert(dm_haptics_actual(0, 0).amplitude_low == 0 && right.testPlayer.levels.lastObject.floatValue == 0);
    left.fail = YES; send_pair(0.8, 0.8); drain();
    assert(dm_haptics_actual(0, 0).amplitude_low == 0);
    left.fail = NO; expire_retries(); send_pair(0.8, 0.8);
    assert(left.testPlayer.levels.lastObject.floatValue == 0.8f);
    send_pair(0, 0); advance(0.99);
    assert(left.testPlayer.stops == 0);
    advance(0.01);
    assert(left.testPlayer.stops == 1);
    int engines = made; starts = left.starts; send_pair(0.7, 0.7);
    assert(made == engines && left.starts == starts + 1 && left.testPlayer.levels.lastObject.floatValue == 0.7f);
    // an engine stopped on its own raises instead of returning an error
    left.testPlayer.raiseSend = YES; send_pair(0.9, 0.9); drain();
    assert(dm_haptics_actual(0, 0).amplitude_low == 0);
    left.testPlayer.raiseSend = NO; expire_retries(); send_pair(0.9, 0.9);
    assert(dm_haptics_actual(0, 0).amplitude_low == 0.9f);
    send_pair(0, 0);
    // a permanently broken helper/engine is replaced, not retried for the rest of the session
    for (int stage = 1; stage <= 5; stage++) {
        TestController *controller = [TestController new]; controller.vendorName = @"test controller";
        TestHaptics *h = [TestHaptics new]; h.failureStage = stage; controller.haptics = h;
        dm_haptics_apple_controller(0, (id)controller); drain();
        assert(dm_haptics_available() & 1);
        send_pair(0.6, 0); drain();
        if (stage == 3) {
            assert(h.attempts == 2 && h.engines[1].plainPlayers == 1 && dm_haptics_actual(0, 0).amplitude_low == 0.6f);
            send_pair(0, 0); drain(); continue;
        }
        assert(h.attempts == 1 && dm_haptics_actual(0, 0).amplitude_low == 0);
        assert(stage == 1 || h.engines[0].handlersAtStart);
        void (^lateReset)(void) = h.engines.firstObject.startingReset;
        for (int i = 0; i < 20; i++) send_pair(0.6, 0);
        assert(h.attempts == 1);
        expire_retries(); send_pair(0.6, 0); drain();
        assert(h.attempts == 2);
        TestEngine *recovered = h.engines.lastObject;
        assert(recovered.testPlayer.levels.lastObject.floatValue == 0.6f);
        assert(dm_haptics_actual(0, 0).amplitude_low == 0.6f);
        if (lateReset) { lateReset(); drain(); }
        assert(recovered.testPlayer.levels.lastObject.floatValue == 0.6f);
        send_pair(0, 0); drain();
        assert(recovered.testPlayer.levels.lastObject.floatValue == 0);
    }
    // no advanced players (game controllers on macOS 27): plain pulses from a new engine; a stop never cuts one (stopAtTime)
    TestController *plainc = [TestController new]; plainc.haptics = [TestHaptics new]; plainc.haptics.noAdvanced = YES;
    dm_haptics_apple_controller(0, (id)plainc); drain();
    send_pair(0.6, 0); drain();
    TestEngine *pe = plainc.haptics.engines.lastObject;
    assert(plainc.haptics.attempts == 2 && pe.plainPlayers == 1 && pe.testPlayer.levels.lastObject.floatValue == 0.6f);
    assert(dm_haptics_actual(0, 0).amplitude_low == 0.6f);
    send_pair(0.2, 0); drain();
    assert(pe.plainPlayers == 1 && pe.testPlayer.levels.lastObject.floatValue == 0.2f);
    advance(1.1);
    int pulses = pe.plainPlayers; assert(pulses >= 3);
    send_pair(0, 0); advance(1.7);
    assert(pe.plainPlayers == pulses && pe.testPlayer.levels.lastObject.floatValue == 0);
    assert(pe.stops == 1 && pe.testPlayer.stops == 0);
    send_pair(0.5, 0); drain();
    assert(plainc.haptics.attempts == 2 && pe.plainPlayers == pulses + 1 && pe.testPlayer.levels.lastObject.floatValue == 0.5f);
    // a plain player whose engine stopped raises: dropped without calling its players again (a stop would raise once more)
    pe.testPlayer.raiseSend = YES; send_pair(0.7, 0); drain();
    assert(channels[0].firstObject.engine == nil && dm_haptics_actual(0, 0).amplitude_low == 0);
    expire_retries(); send_pair(0.7, 0); drain();
    TestEngine *pe2 = plainc.haptics.engines.lastObject;
    assert(plainc.haptics.attempts == 3 && pe2 != pe && pe2.testPlayer.levels.lastObject.floatValue == 0.7f);
    send_pair(0, 0); drain(); pe2.testPlayer.raiseSend = YES; advance(1.1);
    assert(channels[0].firstObject.engine == nil);
    expire_retries(); send_pair(0.4, 0); drain();
    assert(plainc.haptics.attempts == 4 && plainc.haptics.engines.lastObject.testPlayer.levels.lastObject.floatValue == 0.4f);
    send_pair(0, 0); drain();
    TestController *split = [TestController new]; split.haptics = [TestHaptics new];
    split.haptics.supportedLocalities = [NSSet setWithObjects:GCHapticsLocalityDefault, GCHapticsLocalityLeftHandle, GCHapticsLocalityRightHandle, nil];
    split.haptics.failureStage = 2;
    dm_haptics_apple_controller(0, (id)split); drain();
    send_pair(0.3, 0.4); drain();
    assert(split.haptics.attempts == 1);
    assert(channels[0].count == 1);
    expire_retries(); send_pair(0.3, 0.4); drain();
    assert(split.haptics.attempts == 2 && [split.haptics.requestedLocalities.lastObject isEqual:GCHapticsLocalityDefault]);
    assert(fabsf(split.haptics.engines.lastObject.testPlayer.levels.lastObject.floatValue - 0.5f) < 1e-6f);
    TestController *split2 = [TestController new]; split2.haptics = [TestHaptics new];
    split2.haptics.supportedLocalities = split.haptics.supportedLocalities;
    split2.haptics.failureStage = 3;
    dm_haptics_apple_controller(0, (id)split2); drain();
    send_pair(0.3, 0.4); drain();
    // a refused advanced player turns the handle route into one engine for both motors
    assert(split2.haptics.attempts == 1 && channels[0].count == 1 && channels[0].firstObject.simple);
    send_pair(0.3, 0.4); drain();
    NSArray *asked = split2.haptics.requestedLocalities;
    assert(split2.haptics.attempts == 2 && [asked[1] isEqual:GCHapticsLocalityDefault] && split2.haptics.engines[1].plainPlayers == 1);
    assert(fabsf(split2.haptics.engines[1].testPlayer.levels.lastObject.floatValue - 0.5f) < 1e-6f);
    send_pair(0, 0); drain();
    TestController *split3 = [TestController new]; split3.haptics = [TestHaptics new]; split3.haptics.noAdvanced = YES;
    split3.haptics.supportedLocalities = [NSSet setWithObjects:GCHapticsLocalityDefault, GCHapticsLocalityHandles, GCHapticsLocalityLeftHandle, GCHapticsLocalityRightHandle, nil];
    dm_haptics_apple_controller(0, (id)split3); drain();
    send_pair(0.3, 0.4); send_pair(0.3, 0.4); drain();
    assert([split3.haptics.requestedLocalities.lastObject isEqual:GCHapticsLocalityHandles]);
    send_pair(0, 0); drain();
    // a DualSense keeps its handle route on refusal: plain players per handle locality
    TestController *sense = [TestController new]; sense.haptics = [TestHaptics new]; sense.haptics.noAdvanced = YES;
    sense.productCategory = GCProductCategoryDualSense; sense.haptics.supportedLocalities = split3.haptics.supportedLocalities;
    dm_haptics_apple_controller(0, (id)sense); drain();
    assert(channels[0].count == 2 && !channels[0][0].simple && !channels[0][0].merge && !channels[0][1].merge);
    send_pair(0.3, 0.4); drain();
    NSArray *want = @[GCHapticsLocalityLeftHandle, GCHapticsLocalityLeftHandle, GCHapticsLocalityRightHandle, GCHapticsLocalityRightHandle];
    assert(channels[0].count == 2 && channels[0][0].simple && channels[0][1].simple && [sense.haptics.requestedLocalities isEqual:want]);
    assert(sense.haptics.engines[1].plainPlayers == 1 && sense.haptics.engines[3].plainPlayers == 1);
    assert(fabsf(sense.haptics.engines[1].testPlayer.levels.lastObject.floatValue - 0.3f) < 1e-6f);
    assert(fabsf(sense.haptics.engines[3].testPlayer.levels.lastObject.floatValue - 0.4f) < 1e-6f);
    send_pair(0, 0.4); drain();
    assert(sense.haptics.engines[1].testPlayer.levels.lastObject.floatValue == 0 && fabsf(sense.haptics.engines[3].testPlayer.levels.lastObject.floatValue - 0.4f) < 1e-6f);
    send_pair(0, 0); drain();
    TestController *sense2 = [TestController new]; sense2.haptics = [TestHaptics new];
    sense2.productCategory = GCProductCategoryDualSense; sense2.haptics.supportedLocalities = split3.haptics.supportedLocalities;
    dm_haptics_apple_controller(0, (id)sense2); drain();
    send_pair(0.3, 0.4); drain();
    assert(sense2.haptics.attempts == 2 && !channels[0][0].simple && !channels[0][1].simple);
    assert(sense2.haptics.engines[0].plainPlayers == 0 && sense2.haptics.engines[1].plainPlayers == 0);
    assert(fabsf(sense2.haptics.engines[1].testPlayer.levels.lastObject.floatValue - 0.4f) < 1e-6f);
    send_pair(0, 0); drain();
    // paired Joy-Cons report "JoyCon (L)" / "JoyCon (R)" instead of handle localities
    GCHapticsLocality joyL = (GCHapticsLocality)@"JoyCon (L)", joyR = (GCHapticsLocality)@"JoyCon (R)";
    NSSet *joyLocalities = [NSSet setWithObjects:GCHapticsLocalityAll, GCHapticsLocalityDefault, joyL, joyR, nil];
    TestController *joy = [TestController new]; joy.haptics = [TestHaptics new]; joy.haptics.noAdvanced = YES;
    joy.vendorName = @"Joy-Con (L/R)"; joy.productCategory = @"Nintendo Switch Joy-Con (L/R)";
    joy.haptics.supportedLocalities = joyLocalities;
    dm_haptics_apple_controller(0, (id)joy); drain();
    assert(channels[0].count == 2 && !channels[0][0].simple && !channels[0][0].merge && !channels[0][1].merge);
    send_pair(0.6, 0); drain();
    NSArray *joyLeftOnly = @[joyL, joyL];
    assert(channels[0].count == 2 && channels[0][0].simple && !channels[0][1].simple && [joy.haptics.requestedLocalities isEqual:joyLeftOnly]);
    assert(fabsf(joy.haptics.engines[1].testPlayer.levels.lastObject.floatValue - 0.6f) < 1e-6f);
    send_pair(0, 0.4); drain();
    NSArray *joyBoth = @[joyL, joyL, joyR, joyR];
    assert(channels[0][1].simple && [joy.haptics.requestedLocalities isEqual:joyBoth]);
    assert(joy.haptics.engines[1].testPlayer.levels.lastObject.floatValue == 0);
    assert(fabsf(joy.haptics.engines[3].testPlayer.levels.lastObject.floatValue - 0.4f) < 1e-6f);
    send_pair(0.3, 0.7); drain();
    assert(fabsf(joy.haptics.engines[1].testPlayer.levels.lastObject.floatValue - 0.3f) < 1e-6f);
    assert(fabsf(joy.haptics.engines[3].testPlayer.levels.lastObject.floatValue - 0.7f) < 1e-6f);
    send_pair(0, 0); drain();
    t_joycon_recovery(joyLocalities, joyL, joyR);
    t_joycon_lifetime(joyLocalities, joyL, joyR);
    dm_haptics_apple_controller(0, nil); drain();
    assert(!(dm_haptics_available() & 1));
    TestController *unsupported = [TestController new]; unsupported.haptics = [TestHaptics new];
    unsupported.haptics.supportedLocalities = [NSSet set];
    dm_haptics_apple_controller(0, (id)unsupported); drain();
    assert(!(dm_haptics_available() & 1) && unsupported.haptics.attempts == 0);
    assert(controller_level(0) == 0 && controller_level(0.3f) == 0.3f && controller_level(1) == 1 && controller_level(NAN) == 0);
    rumble_min = 0.45f;
    assert(controller_level(0.4f) == 0 && controller_level(0.45f) == 0 && fabsf(controller_level(0.725f) - 0.5f) < 1e-6f && controller_level(1) == 1);
    TestController *cut = [TestController new]; cut.haptics = [TestHaptics new];
    dm_haptics_apple_controller(0, (id)cut); drain();
    send_pair(0.3, 0); drain();
    assert(cut.haptics.attempts == 0);
    send_pair(0.725, 0); drain();
    assert(fabsf(cut.haptics.engines.lastObject.testPlayer.levels.lastObject.floatValue - 0.5f) < 1e-6f);
    send_pair(0, 0); drain();
    rumble_min = 0;
    // a DualShock 4 uses its effects report only while a HID device is free
    registry = [NSMutableArray new];
    TestController *ds = [TestController new]; ds.haptics = [TestHaptics new]; ds.productCategory = GCProductCategoryDualShock4;
    dm_haptics_apple_controller(0, (id)ds); drain();
    assert(!hid_of(0));
    send_pair(0.6, 0); drain();
    assert(ds.haptics.attempts == 1 && ds.haptics.engines[0].testPlayer.levels.lastObject.floatValue == 0.6f);
    send_pair(0, 0); drain();
    dm_haptics_apple_controller(0, nil); drain();
    hid_add(0x0CE6); TestHid *synth = hid_add(0x05C4); synth.synthetic = YES;
    TestHid *refused = hid_add(0x05C4); refused.failOpen = YES;
    TestHid *first = hid_add(0x05C4);
    TestController *ds1 = [TestController new]; ds1.haptics = [TestHaptics new]; ds1.productCategory = GCProductCategoryDualShock4;
    dm_haptics_apple_controller(0, (id)ds1); drain();
    assert(hid_of(0) == first && first.opens == 1 && synth.opens == 0 && channels[0].count == 2 && [channels[0][0] isKindOfClass:DmDs4Channel.class]);
    TestController *ds2 = [TestController new]; ds2.haptics = [TestHaptics new]; ds2.productCategory = GCProductCategoryDualShock4;
    dm_haptics_apple_controller(1, (id)ds2); drain();
    assert(!hid_of(1) && channels[1].count == 1);
    dm_haptics_apple_controller(1, nil); drain();
    TestHid *second = hid_add(0x05C4); second.bluetooth = NO;
    dm_haptics_apple_controller(1, (id)ds2); drain();
    assert(hid_of(1) == second && hid_of(0) == first && ds2.haptics.attempts == 0);
    // effects report: strong motor from the low band, weak from the high one
    dm_vibration_update u1[] = {{0, 0, {1, 160, 0, 320}}, {0, 1, {0, 160, 0, 320}}, {1, 0, {0, 160, 0, 320}}, {1, 1, {0, 160, 1, 320}}};
    dm_haptics_send(u1, 4); drain();
    const uint8_t *b = first.report.bytes;
    assert(first.report.length == 78 && b[0] == 0x11 && b[1] == 0xC4 && b[3] == 0x01 && b[7] == 217 && b[6] == 0);
    uint8_t crc[75] = {0xA2}; memcpy(crc + 1, b, 74); uint32_t sum = ds4_crc(crc, sizeof crc);
    assert(!memcmp(b + 74, &sum, 4));
    b = second.report.bytes;
    assert(second.report.length == 32 && b[0] == 0x05 && b[1] == 0x01 && b[5] == 0 && b[4] == 217);
    dm_haptics_apple_controller(0, nil); drain();
    assert(first.closes == 1 && !hid_of(0) && first.report.length == 78 && ((const uint8_t *)first.report.bytes)[7] == 0);
    [registry removeObject:first];
    TestHid *back = hid_add(0x09CC);
    dm_haptics_apple_controller(0, (id)[TestController new]); drain();
    assert(!hid_of(0) && back.opens == 0);
    dm_haptics_apple_controller(0, (id)ds1); drain();
    assert(hid_of(0) == back && back.opens == 1 && hid_of(1) == second);
    send_pair(0.5, 0); drain();
    assert(back.report.length == 78 && first.closes == 1);
    send_pair(0, 0); drain();
    dm_haptics_apple_controller(0, nil); dm_haptics_apple_controller(1, nil); drain();
    assert(back.closes == 1 && second.closes == 1 && objects == 0);
    assert(ds4_crc((const uint8_t *)"123456789", 9) == 0xCBF43926u);   // CRC32 (IEEE, reflected)

    // Pro Controller route: Core Haptics unless a free live 057E:2009 HID device
    [registry removeAllObjects];
    TestController *pc = [TestController new]; pc.haptics = [TestHaptics new]; pc.productCategory = @"Switch Pro Controller"; pc.vendorName = @"Pro Controller";
    dm_haptics_apple_controller(0, (id)pc); drain();
    assert(!pro_of(0));
    send_pair(0.6, 0); drain();
    assert(pc.haptics.attempts == 1 && pc.haptics.engines[0].testPlayer.levels.lastObject.floatValue == 0.6f);
    send_pair(0, 0); drain();
    dm_haptics_apple_controller(0, nil); drain();
    hid_add_vp(0x057E, 0x2006);
    TestHid *proSynth = hid_add_vp(0x057E, 0x2009); proSynth.synthetic = YES;
    TestHid *proRefused = hid_add_vp(0x057E, 0x2009); proRefused.failOpen = YES;
    TestHid *proDead = hid_add_vp(0x057E, 0x2009); proDead.failReport = YES;
    TestHid *proBt = hid_add_vp(0x057E, 0x2009);
    TestController *pc1 = [TestController new]; pc1.haptics = [TestHaptics new]; pc1.productCategory = @"Switch Pro Controller"; pc1.vendorName = @"Pro Controller";
    dm_haptics_apple_controller(0, (id)pc1); drain();
    assert(pro_of(0) == proBt && proBt.opens == 1 && proSynth.opens == 0 && proDead.opens == 1 && proDead.closes == 1);
    assert(channels[0].count == 2 && [channels[0][0] isKindOfClass:DmProChannel.class] && pc1.haptics.attempts == 0);
    // enable: 49-byte subcommand 0x48 01 over Bluetooth
    assert(proBt.reports.count == 1 && proBt.report.length == JC1_REPORT_LEN);
    b = proBt.report.bytes;
    assert(b[0] == 0x01 && b[1] == 0x00 && !memcmp(b + 2, jc1_neutral_rumble, 8) && b[10] == JC1_SUB_VIBRATION && b[11] == 0x01);
    TestHid *proUsb = hid_add_vp(0x057E, 0x2009); proUsb.bluetooth = NO;
    TestController *pc2 = [TestController new]; pc2.haptics = [TestHaptics new]; pc2.productCategory = @"Switch Pro Controller"; pc2.vendorName = @"Pro Controller";
    dm_haptics_apple_controller(1, (id)pc2); drain();
    assert(pro_of(1) == proUsb && pro_of(0) == proBt && proUsb.reports.count == 1 && proUsb.report.length == 64);
    b = proUsb.report.bytes;
    assert(b[0] == 0x01 && b[10] == JC1_SUB_VIBRATION && b[11] == 0x01);
    // stereo L/R and both bands via pad_jc1.h's table: 0.04 -> code 9; silent at a non-default frequency -> neutral
    dm_vibration_update pu[] = {
        {0, 0, {0.04f, 160, 0.5f, 1000}},
        {0, 1, {0, 80, 0, 600}},
        {1, 0, {0, 160, 0, 320}},
        {1, 1, {1, 160, 1, 320}},
    };
    dm_haptics_send(pu, 4); drain();
    uint8_t wantL[4], wantR[4];
    dm_vibration vL = {0.04f, 160, 0.5f, 1000}, vFull = {1, 160, 1, 320};
    jc1_rumble_encode(&vL, wantL); jc1_rumble_encode(&vFull, wantR);
    assert(proBt.reports.count == 2 && proBt.report.length == JC1_REPORT_LEN);
    b = proBt.report.bytes;
    assert(b[0] == 0x10 && b[1] == 1 && !memcmp(b + 2, wantL, 4) && !memcmp(b + 6, jc1_neutral_rumble, 4));
    assert((b[4] >> 7) == (9 & 1) && b[5] == 0x40 + 9 / 2);
    assert(proUsb.reports.count == 2 && proUsb.report.length == 64);
    b = proUsb.report.bytes;
    assert(b[0] == 0x10 && b[1] == 1 && !memcmp(b + 2, jc1_neutral_rumble, 4) && !memcmp(b + 6, wantR, 4));
    advance(0.029);
    assert(proBt.reports.count == 2 && proUsb.reports.count == 2);
    advance(0.001);
    assert(proBt.reports.count == 3 && proUsb.reports.count == 3);
    assert(((const uint8_t *)proBt.report.bytes)[1] == 2);
    advance(0.030);
    assert(proBt.reports.count == 4 && ((const uint8_t *)proBt.report.bytes)[1] == 3);
    // 15 ms pacing with peak hold: a 5 ms spike cleared at 10 ms still plays, without flooding Bluetooth
    NSUInteger before = proBt.reports.count;
    advance(0.005); send_pair(0.8f, 0);
    assert(proBt.reports.count == before);
    advance(0.005); send_pair(0, 0);
    assert(proBt.reports.count == before);
    advance(0.005);
    assert(proBt.reports.count == before + 1);
    uint8_t wantPeak[4]; dm_vibration vPeak = {0.8f, 160, 0, 320}; jc1_rumble_encode(&vPeak, wantPeak);
    b = proBt.report.bytes;
    assert(b[0] == 0x10 && !memcmp(b + 2, wantPeak, 4) && !memcmp(b + 6, jc1_neutral_rumble, 4));
    advance(0.015);
    assert(proBt.reports.count == before + 2);
    b = proBt.report.bytes;
    assert(b[0] == 0x10 && !memcmp(b + 2, jc1_neutral_rumble, 8));
    advance(0.2);
    assert(proBt.reports.count == before + 2);
    rumble_min = 0.5f; gain = 2.0f;
    before = proBt.reports.count;
    send_pair(0.2f, 0);   // 0.2 * 2 = 0.4 <= 0.5: silenced by cutoff
    assert(proBt.reports.count == before);
    send_pair(0.375f, 0);   // 0.375 * 2 = 0.75 -> stretched to 0.5
    assert(proBt.reports.count == before + 1);
    uint8_t wantCut[4]; dm_vibration vCut = {0.5f, 160, 0, 320}; jc1_rumble_encode(&vCut, wantCut);
    assert(!memcmp((const uint8_t *)proBt.report.bytes + 2, wantCut, 4));
    rumble_min = 0; gain = 1;
    before = proBt.reports.count;
    NSUInteger usbBefore = proUsb.reports.count;
    suspend(DM_HAPTICS_INACTIVE, YES); drain();
    assert(proBt.reports.count == before + 1 && !memcmp((const uint8_t *)proBt.report.bytes + 2, jc1_neutral_rumble, 8));
    assert(proUsb.reports.count == usbBefore + 1 && !memcmp((const uint8_t *)proUsb.report.bytes + 2, jc1_neutral_rumble, 8));
    suspend(DM_HAPTICS_INACTIVE, NO); advance(0.1);
    assert(proBt.reports.count == before + 1 && proUsb.reports.count == usbBefore + 1);
    dm_haptics_apple_set_sink(0, test_sink); drain();
    assert(!pro_of(0) && proBt.closes == 1);
    dm_haptics_apple_set_sink(0, NULL); drain();
    assert(pro_of(0) == proBt && proBt.opens == 2);
    // a failed silence write on a gone device is tried once at the pacing boundary, no spin
    send_pair(0.6f, 0);
    advance(0.005); proBt.failReport = YES; send_pair(0, 0);
    before = proBt.reports.count;
    int attemptsBefore = proBt.reportAttempts;
    advance(0.2);
    assert(proBt.reports.count == before && proBt.reportAttempts == attemptsBefore + 1);
    proBt.failReport = NO;
    dm_vibration_update pu2[] = {{1, 0, {0.7f, 160, 0, 320}}};
    dm_haptics_send(pu2, 1); drain();
    usbBefore = proUsb.reports.count;
    dm_haptics_apple_controller(0, nil); dm_haptics_apple_controller(1, nil); drain();
    assert(!pro_of(0) && !pro_of(1) && proBt.closes == 2 && proUsb.closes == 1 && objects == 0);
    assert(proUsb.reports.count == usbBefore + 1 && !memcmp((const uint8_t *)proUsb.report.bytes + 2, jc1_neutral_rumble, 8));

    // 8BitDo Ultimate 2 Wireless (2DC8:6012) route: taken only when GameController gives no haptics and a live gamepad interface accepts report 0x05
    [registry removeAllObjects];
    TestController *eb = [TestController new]; eb.haptics = [TestHaptics new]; eb.haptics.supportedLocalities = [NSSet set]; eb.vendorName = @"8BitDo Ultimate 2 Wireless";
    dm_haptics_apple_controller(0, (id)eb); drain();
    assert(!erm_hid_of(0) && channels[0].count == 0);   // no HID device: stays without rumble
    dm_haptics_apple_controller(0, nil); drain();
    // Skips another 8BitDo PID, non-gamepad interface (keyboard), synthetic device, refused open, and dead/unsupported entry whose 0x05 probe fails
    hid_add_vp(0x2DC8, 0x301B);
    TestHid *ebKeys = hid_add_vp(0x2DC8, 0x6012); ebKeys.usage = 6;
    TestHid *ebSynth = hid_add_vp(0x2DC8, 0x6012); ebSynth.synthetic = YES;
    TestHid *ebRefused = hid_add_vp(0x2DC8, 0x6012); ebRefused.failOpen = YES;
    TestHid *ebDead = hid_add_vp(0x2DC8, 0x6012); ebDead.failReport = YES;
    TestHid *ebPad = hid_add_vp(0x2DC8, 0x6012);
    // A controller with haptics of its own or another name does not take the 8BitDo HID device
    TestController *ebHaptic = [TestController new]; ebHaptic.haptics = [TestHaptics new]; ebHaptic.vendorName = @"8BitDo Pro 2";
    dm_haptics_apple_controller(0, (id)ebHaptic); drain();
    assert(!erm_hid_of(0) && channels[0].count == 1 && ebPad.opens == 0);
    TestController *generic = [TestController new]; generic.haptics = [TestHaptics new]; generic.haptics.supportedLocalities = [NSSet set]; generic.vendorName = @"Generic Gamepad";
    dm_haptics_apple_controller(0, (id)generic); drain();
    assert(!erm_hid_of(0) && channels[0].count == 0 && ebPad.opens == 0);
    // Live gamepad connects after probing {0x05, 0, 0, 0, 0}
    dm_haptics_apple_controller(0, (id)eb); drain();
    assert(erm_hid_of(0) == ebPad && ebPad.opens == 1 && ebSynth.opens == 0 && ebKeys.opens == 1 && ebKeys.closes == 1 && ebDead.opens == 1 && ebDead.closes == 1);
    assert(channels[0].count == 2 && [channels[0][0] isKindOfClass:DmErmHidChannel.class]);
    assert(ebPad.reports.count == 1 && ebPad.report.length == 5);
    b = ebPad.report.bytes;
    assert(b[0] == 0x05 && b[1] == 0 && b[2] == 0 && b[3] == 0 && b[4] == 0);
    // Second 8BitDo gets its own HID device
    TestHid *ebPad2 = hid_add_vp(0x2DC8, 0x6012);
    TestController *eb2 = [TestController new]; eb2.haptics = [TestHaptics new]; eb2.haptics.supportedLocalities = [NSSet set]; eb2.vendorName = @"8BitDo Ultimate 2 Wireless";
    dm_haptics_apple_controller(1, (id)eb2); drain();
    assert(erm_hid_of(1) == ebPad2 && erm_hid_of(0) == ebPad && ebPad2.reports.count == 1);
    // Linear 0.85/0.15 low/high band mix: strong motor follows low band, weak motor follows high band independently
    dm_vibration_update ebu[] = {{0, 0, {1, 160, 0, 320}}, {0, 1, {0, 160, 0, 320}}, {1, 0, {0, 160, 0, 320}}, {1, 1, {0, 160, 1, 320}}};
    dm_haptics_send(ebu, 4); drain();
    b = ebPad.report.bytes;
    assert(ebPad.reports.count == 2 && ebPad.report.length == 5 && b[0] == 0x05 && b[1] == 217 && b[2] == 0 && b[3] == 0 && b[4] == 0);
    b = ebPad2.report.bytes;
    assert(ebPad2.reports.count == 2 && ebPad2.report.length == 5 && b[0] == 0x05 && b[1] == 0 && b[2] == 217 && b[3] == 0 && b[4] == 0);
    // Steady active level refreshes every 50 ms without extra writes in between
    advance(0.049);
    assert(ebPad.reports.count == 2 && ebPad2.reports.count == 2);
    advance(0.001);
    assert(ebPad.reports.count == 3 && ebPad2.reports.count == 3);
    advance(0.050);
    assert(ebPad.reports.count == 4 && ebPad2.reports.count == 4);
    // 20 ms pacing with peak-hold: a 5 ms spike cleared at 10 ms is not dropped, then silence goes out three times 20 ms apart and ticks stop
    before = ebPad.reports.count;
    advance(0.005); send_pair(0.8f, 0.8f);   // low band 0.8 -> 204
    assert(ebPad.reports.count == before);   // throttled inside 20 ms
    advance(0.005); send_pair(0, 0);
    assert(ebPad.reports.count == before);
    advance(0.010);   // 20 ms after last send: plays held peak (204)
    b = ebPad.report.bytes;
    assert(ebPad.reports.count == before + 1 && b[1] == 204 && b[2] == 0);
    advance(0.020);   // 1st zero report
    b = ebPad.report.bytes;
    assert(ebPad.reports.count == before + 2 && b[1] == 0 && b[2] == 0);
    advance(0.020);   // 2nd zero report
    assert(ebPad.reports.count == before + 3);
    advance(0.020);   // 3rd zero report -> idle
    assert(ebPad.reports.count == before + 4);
    advance(0.2);
    assert(ebPad.reports.count == before + 4);   // idle: no timers while silent
    // Rumble cutoff (DM_RUMBLE_MIN) and gain apply linearly
    rumble_min = 0.5f; gain = 2.0f;
    before = ebPad.reports.count;
    send_pair(0.2f, 0.2f);   // 0.2 * 2 = 0.4 <= 0.5: silenced
    assert(ebPad.reports.count == before);
    send_pair(0.375f, 0.375f);   // 0.375 * 2 = 0.75 -> stretched to 0.5 -> 128
    b = ebPad.report.bytes;
    assert(ebPad.reports.count == before + 1 && b[1] == 128 && b[2] == 0);
    rumble_min = 0; gain = 1;
    // Focus suspend immediately silences once and cancels pending refreshes; returning focus replays nothing
    before = ebPad.reports.count;
    NSUInteger eb2Before = ebPad2.reports.count;
    suspend(DM_HAPTICS_INACTIVE, YES); drain();
    b = ebPad.report.bytes;
    assert(ebPad.reports.count == before + 1 && b[1] == 0 && b[2] == 0);
    b = ebPad2.report.bytes;
    assert(ebPad2.reports.count == eb2Before + 1 && b[1] == 0 && b[2] == 0);
    suspend(DM_HAPTICS_INACTIVE, NO); advance(0.2);
    assert(ebPad.reports.count == before + 1 && ebPad2.reports.count == eb2Before + 1);
    // Switching a player to a sink closes its HID handle; clearing the sink re-acquires it
    dm_haptics_apple_set_sink(0, test_sink); drain();
    assert(!erm_hid_of(0) && ebPad.closes == 1);
    dm_haptics_apple_set_sink(0, NULL); drain();
    assert(erm_hid_of(0) == ebPad && ebPad.opens == 2);
    // Failed silence write on a gone device tries once at the pacing boundary and does not spin retrying silence
    send_pair(0.6f, 0.6f);
    advance(0.005); ebPad.failReport = YES; send_pair(0, 0);
    before = ebPad.reports.count;
    attemptsBefore = ebPad.reportAttempts;
    advance(0.2);
    assert(ebPad.reports.count == before && ebPad.reportAttempts == attemptsBefore + 1);
    ebPad.failReport = NO;
    // Disconnect stops an active controller once and releases every IOKit object
    dm_vibration_update ebu2[] = {{1, 0, {0.7f, 160, 0, 320}}, {1, 1, {0.7f, 160, 0, 320}}};
    dm_haptics_send(ebu2, 2); drain();
    eb2Before = ebPad2.reports.count;
    dm_haptics_apple_controller(0, nil); dm_haptics_apple_controller(1, nil); drain();
    assert(!erm_hid_of(0) && !erm_hid_of(1) && ebPad.closes == 2 && ebPad2.closes == 1 && objects == 0);
    b = ebPad2.report.bytes;
    assert(ebPad2.reports.count == eb2Before + 1 && b[1] == 0 && b[2] == 0);
    advance(0.2);
    assert(ebPad2.reports.count == eb2Before + 1);

    // Stadia Controller (18D1:9400) route: shares the zero-locality dual-ERM HID driver with 16-bit LE report 0x05, 20 ms peak-hold pacing,
    // no active refresh, 3 zero stops over Bluetooth Low Energy (1 over USB), failed-write uncertainty, and DM_RUMBLE_LOG tracing
    [registry removeAllObjects];
    const uint8_t stadiaZero[5] = {5, 0, 0, 0, 0};
    // Skips another Google PID, non-gamepad interface, synthetic device, refused open, and dead/unsupported entry whose zero probe fails
    hid_add_vp(0x18D1, 0x9401);
    TestHid *stKeys = hid_add_vp(0x18D1, 0x9400); stKeys.usage = 6;
    TestHid *stSynth = hid_add_vp(0x18D1, 0x9400); stSynth.synthetic = YES;
    TestHid *stRefused = hid_add_vp(0x18D1, 0x9400); stRefused.failOpen = YES;
    TestHid *stDead = hid_add_vp(0x18D1, 0x9400); stDead.failReport = YES;
    TestController *st = [TestController new]; st.haptics = [TestHaptics new]; st.haptics.supportedLocalities = [NSSet set]; st.vendorName = @"Stadia Controller rev. A";
    dm_haptics_apple_controller(0, (id)st); drain();
    assert(!erm_hid_of(0) && !(dm_haptics_available() & 1) && stSynth.opens == 0 && stKeys.opens == 1 && stKeys.closes == 1 && stDead.opens == 1 && stDead.closes == 1);
    dm_haptics_apple_controller(0, nil); drain();
    // A Stadia controller that exposes Core Haptics localities keeps Core Haptics and does not open HID
    TestHid *stAvail = hid_add_vp(0x18D1, 0x9400);
    TestController *stHaptic = [TestController new]; stHaptic.haptics = [TestHaptics new]; stHaptic.vendorName = @"Stadia Controller rev. A";
    dm_haptics_apple_controller(0, (id)stHaptic); drain();
    assert(!erm_hid_of(0) && channels[0].count == 1 && stAvail.opens == 0);
    dm_haptics_apple_controller(0, nil); drain();
    [registry removeAllObjects];
    // Exercise both USB and macOS's "Bluetooth Low Energy" transport string, including DM_RUMBLE_LOG tracing
    for (int bt = 0; bt < 2; bt++) {
        rumble_log = bt == 1;
        TestHid *pad = hid_add_vp(0x18D1, 0x9400); pad.bluetooth = bt; pad.transport = bt ? @"Bluetooth Low Energy" : @"USB";
        TestController *sc = [TestController new]; sc.haptics = [TestHaptics new]; sc.haptics.supportedLocalities = [NSSet set]; sc.vendorName = @"Stadia Controller rev. A";
        dm_haptics_apple_controller(0, (id)sc); drain();
        assert(erm_hid_of(0) == pad && pad.opens == 1 && pad.reports.count == 1 && !memcmp(pad.report.bytes, stadiaZero, 5) && (dm_haptics_available() & 1));
        assert(channels[0].count == 2 && [channels[0][0] isKindOfClass:DmErmHidChannel.class] && erm_hid[0].bluetooth == (BOOL)bt);
        // Failed nonzero write sets uncertain=YES, clears guest state, and sends an explicit zero report once the transport recovers
        pad.failReport = YES; send_pair(0.2f, 0);
        assert(erm_hid[0].uncertain && dm_haptics_actual(0, 0).amplitude_low == 0);
        attemptsBefore = pad.reportAttempts; pad.failReport = NO;
        advance(0.020);
        assert(pad.reportAttempts == attemptsBefore + 1 && !erm_hid[0].uncertain && !memcmp(pad.report.bytes, stadiaZero, 5));
        // Exact 5-byte 16-bit LE encoding with linear 0.85/0.15 mix; steady active state does not resend or run refresh timers
        advance(0.020);
        dm_vibration_update su[] = {{0, 0, {1, 160, 0, 320}}, {0, 1, {0, 160, 1, 320}}};
        dm_haptics_send(su, 2); drain();
        const uint8_t mixed[5] = {5, 0x99, 0xD9, 0x99, 0xD9};
        assert(pad.report.length == 5 && !memcmp(pad.report.bytes, mixed, 5));
        before = pad.reports.count;
        dm_haptics_send(su, 2); drain(); advance(0.2);
        assert(pad.reports.count == before);   // unchanged output is not resent and no active refresh fires
        // 20 ms peak-hold pacing: 5 ms spike cleared at 10 ms plays peak at 20 ms, then 3 zero stops over BLE or 1 over USB
        before = pad.reports.count;
        send_pair(0.5f, 0.5f);   // immediate (>= 20 ms since last report)
        assert(pad.reports.count == before + 1);
        advance(0.005); send_pair(0.8f, 0.8f);   // throttled inside 20 ms
        assert(pad.reports.count == before + 1);
        advance(0.005); send_pair(0, 0);
        assert(pad.reports.count == before + 1);
        advance(0.010);   // 20 ms boundary: plays held 0.8 peak (52428 = 0xCCCC)
        b = pad.report.bytes;
        assert(pad.reports.count == before + 2 && b[0] == 5 && b[1] == 0xCC && b[2] == 0xCC && b[3] == 0 && b[4] == 0);
        int wantStops = bt ? 3 : 1;
        for (int k = 1; k <= wantStops; k++) {
            advance(0.020);
            assert(pad.reports.count == before + 2 + (NSUInteger)k && !memcmp(pad.report.bytes, stadiaZero, 5));
        }
        advance(0.2);
        assert(pad.reports.count == before + 2 + (NSUInteger)wantStops);   // idle after stops
        // On an idle BLE link, focus suspend still sends a safety zero report in case an earlier BLE stop was dropped
        before = pad.reports.count;
        suspend(DM_HAPTICS_INACTIVE, YES); drain();
        assert(pad.reports.count == before + (bt ? 1u : 0u) && !memcmp(pad.report.bytes, stadiaZero, 5));
        suspend(DM_HAPTICS_INACTIVE, NO); drain();
        // Gain saturation and DM_RUMBLE_MIN cutoff
        advance(0.020);
        gain = 3; send_pair(1, 1); gain = 1;
        b = pad.report.bytes;
        assert(b[1] == 255 && b[2] == 255 && b[3] == 0 && b[4] == 0);
        // Stale epoch after focus suspend is dropped
        dm_haptic_state old = {0, dm_haptics_epoch(0), {{1, 160, 0, 320}, {0, 160, 1, 320}}};
        suspend(DM_HAPTICS_INACTIVE, YES); drain(); assert(!memcmp(pad.report.bytes, stadiaZero, 5));
        suspend(DM_HAPTICS_INACTIVE, NO); apply(old); drain(); assert(!memcmp(pad.report.bytes, stadiaZero, 5));
        advance(0.020); dm_haptics_send(su, 2); drain(); assert(!memcmp(pad.report.bytes, mixed, 5));
        // Failed nonzero write followed immediately by suspend still sends zero once transport recovers
        advance(0.020); pad.failReport = YES; send_pair(0.1f, 0); pad.failReport = NO;
        suspend(DM_HAPTICS_INACTIVE, YES); drain(); assert(!erm_hid[0].uncertain && !memcmp(pad.report.bytes, stadiaZero, 5));
        suspend(DM_HAPTICS_INACTIVE, NO);
        advance(0.020); dm_haptics_send(su, 2); drain(); dm_haptics_apple_shutdown(); drain(); assert(!memcmp(pad.report.bytes, stadiaZero, 5));
        suspend(DM_HAPTICS_INACTIVE, NO);
        // Sink handover closes and re-acquires the Stadia HID device
        dm_haptics_apple_set_sink(0, test_sink); drain();
        assert(!erm_hid_of(0) && pad.closes == 1);
        dm_haptics_apple_set_sink(0, NULL); drain();
        assert(erm_hid_of(0) == pad && pad.opens == 2);
        dm_haptics_apple_controller(0, nil); drain();
        assert(pad.closes == 2 && !erm_hid_of(0) && !memcmp(pad.report.bytes, stadiaZero, 5));
        [registry removeObject:pad];
    }
    rumble_log = NO;
    // Two Stadia controllers (USB + BLE) get distinct HID devices and disconnect independently
    TestHid *stUsb = hid_add_vp(0x18D1, 0x9400); stUsb.bluetooth = NO; stUsb.transport = @"USB";
    TestHid *stBle = hid_add_vp(0x18D1, 0x9400); stBle.bluetooth = YES; stBle.transport = @"Bluetooth Low Energy";
    TestController *sc1 = [TestController new]; sc1.haptics = [TestHaptics new]; sc1.haptics.supportedLocalities = [NSSet set]; sc1.vendorName = @"Stadia Controller rev. A";
    TestController *sc2 = [TestController new]; sc2.haptics = [TestHaptics new]; sc2.haptics.supportedLocalities = [NSSet set]; sc2.vendorName = @"Stadia Controller rev. A";
    dm_haptics_apple_controller(0, (id)sc1); dm_haptics_apple_controller(1, (id)sc2); drain();
    assert(erm_hid_of(0) == stUsb && erm_hid_of(1) == stBle && erm_hid[0].id != erm_hid[1].id && stUsb.opens == 1 && stBle.opens == 1);
    send_pair(1, 0); NSUInteger otherReports = stBle.reports.count;
    dm_haptics_apple_controller(0, nil); drain(); assert(stBle.reports.count == otherReports && stUsb.closes == 1);
    dm_haptics_apple_controller(1, nil); drain(); assert(stBle.closes == 1 && objects == 0);
    [registry removeAllObjects];

    // Amazon Luna Controller (0171:0419) route: shares erm_hid_route (zero localities, 9-byte PID Set Effect report 0x03, scale 0-100),
    // skips the connect probe so old firmware cannot block connect for 30 s, runs writes on a per-output queue with peak-hold coalescing,
    // and disables the spec for the session on kIOReturnTimeout so bluetoothd's forced disconnect/reconnect does not loop 30 s timeouts.
    const uint8_t lunaZero[9] = {0x03, 0x0F, 0, 0, 0, 0, 0xFF, 0x00, 0xEB};
    hid_add_vp(0x0171, 0x0418);
    TestHid *lnKeys = hid_add_vp(0x0171, 0x0419); lnKeys.usage = 6; lnKeys.transport = @"Bluetooth Low Energy";
    TestHid *lnSynth = hid_add_vp(0x0171, 0x0419); lnSynth.synthetic = YES; lnSynth.transport = @"Bluetooth Low Energy";
    TestHid *lnRefused = hid_add_vp(0x0171, 0x0419); lnRefused.failOpen = YES; lnRefused.transport = @"Bluetooth Low Energy";
    TestController *lc = [TestController new]; lc.haptics = [TestHaptics new]; lc.haptics.supportedLocalities = [NSSet set]; lc.vendorName = @"Luna Gamepad";
    dm_haptics_apple_controller(0, (id)lc); drain();
    assert(!erm_hid_of(0) && !(dm_haptics_available() & 1) && lnSynth.opens == 0 && lnKeys.opens == 1 && lnKeys.closes == 1);
    dm_haptics_apple_controller(0, nil); drain();
    // A Luna exposing Core Haptics localities keeps Core Haptics and does not open HID
    TestHid *lnPad = hid_add_vp(0x0171, 0x0419); lnPad.transport = @"Bluetooth Low Energy";
    TestController *lcHaptic = [TestController new]; lcHaptic.haptics = [TestHaptics new]; lcHaptic.vendorName = @"Luna Gamepad";
    dm_haptics_apple_controller(0, (id)lcHaptic); drain();
    assert(!erm_hid_of(0) && channels[0].count == 1 && lnPad.opens == 0);
    dm_haptics_apple_controller(0, nil); drain();
    // Connects beside a DualShock 4: each takes its own vendor's device, and Luna sends no connect probe
    TestHid *dsAlongside = hid_add(0x05C4);
    TestController *dsAlongsideCtrl = [TestController new]; dsAlongsideCtrl.haptics = [TestHaptics new]; dsAlongsideCtrl.productCategory = GCProductCategoryDualShock4;
    dm_haptics_apple_controller(0, (id)lc); dm_haptics_apple_controller(1, (id)dsAlongsideCtrl); drain();
    assert(erm_hid_of(0) == lnPad && hid_of(1) == dsAlongside && lnPad.opens == 1 && lnPad.reports.count == 0);
    assert(channels[0].count == 2 && [channels[0][0] isKindOfClass:DmErmHidChannel.class] && (dm_haptics_available() & 1));
    // Exact 9-byte PID Set Effect report (0.85 * 100 = 85), unchanged levels not resent, single BLE stop, no idle BLE safety zero
    dm_vibration_update lu[] = {{0, 0, {1, 160, 0, 320}}, {0, 1, {0, 160, 1, 320}}};
    dm_haptics_send(lu, 2); drain();
    assert(lnPad.reports.count == 1 && lnPad.report.length == 9 && !memcmp(lnPad.report.bytes, (const uint8_t[9]){0x03, 0x0F, 0, 0, 85, 85, 0xFF, 0x00, 0xEB}, 9));
    dm_haptics_send(lu, 2); drain();
    assert(lnPad.reports.count == 1);   // unchanged levels are not resent
    send_pair(0, 0);
    assert(lnPad.reports.count == 2 && !memcmp(lnPad.report.bytes, lunaZero, 9));
    advance(0.1);
    assert(lnPad.reports.count == 2);   // single stop on acknowledged BLE; no extra stops or refreshes
    suspend(DM_HAPTICS_INACTIVE, YES); drain();
    assert(lnPad.reports.count == 2);   // idle acknowledged BLE link does not send a redundant safety zero
    suspend(DM_HAPTICS_INACTIVE, NO); drain();
    // DM_RUMBLE_MIN and gain apply to Luna's 0-100 scale
    rumble_min = 0.5f; gain = 2.0f;
    before = lnPad.reports.count;
    send_pair(0.2f, 0.2f);   // 0.2 * 2 = 0.4 <= 0.5: silent
    assert(lnPad.reports.count == before);
    send_pair(0.375f, 0.375f);   // 0.375 * 2 = 0.75 -> stretched to 0.5 -> 50
    assert(lnPad.reports.count == before + 1 && !memcmp(lnPad.report.bytes, (const uint8_t[9]){0x03, 0x0F, 0, 0, 50, 0, 0xFF, 0x00, 0xEB}, 9));
    rumble_min = 0; gain = 1;
    send_pair(0, 0);
    // Sink handover closes and re-acquires the Luna HID device
    dm_haptics_apple_set_sink(0, test_sink); drain();
    assert(!erm_hid_of(0) && lnPad.closes == 1);
    dm_haptics_apple_set_sink(0, NULL); drain();
    assert(erm_hid_of(0) == lnPad && lnPad.opens == 2);
    // Per-output off-queue writer: while player 0's Luna write blocks, updates merge with peak-hold, player 1 is NOT head-of-line blocked,
    // and short pulses ending mid-write are preserved instead of dropped
    dm_haptics_apple_controller(1, nil); drain();
    TestHid *lnPad2 = hid_add_vp(0x0171, 0x0419); lnPad2.transport = @"Bluetooth Low Energy";
    TestController *lc2 = [TestController new]; lc2.haptics = [TestHaptics new]; lc2.haptics.supportedLocalities = [NSSet set]; lc2.vendorName = @"Luna Gamepad";
    dm_haptics_apple_controller(1, (id)lc2); drain();
    assert(erm_hid_of(1) == lnPad2);
    lnPad.writeStarted = dispatch_semaphore_create(0);
    lnPad.writeGate = dispatch_semaphore_create(0);
    before = lnPad.reports.count;
    dm_vibration_update l0a[] = {{0, 0, {0.1f, 160, 0, 320}}, {0, 1, {0.1f, 160, 0, 320}}};
    dm_haptics_send(l0a, 2);   // [10, 0] enters blocked write
    dispatch_semaphore_wait(lnPad.writeStarted, DISPATCH_TIME_FOREVER);
    // Player 1's Luna writes immediately without waiting on player 0's blocked BLE write
    dm_vibration_update l1a[] = {{1, 0, {0.6f, 160, 0, 320}}, {1, 1, {0.6f, 160, 0, 320}}};
    dm_haptics_send(l1a, 2);
    dispatch_sync(queue, ^{}); dispatch_sync(erm_hid[1].io->q, ^{}); dispatch_sync(queue, ^{});
    assert(lnPad2.reports.count == 1 && !memcmp(lnPad2.report.bytes, (const uint8_t[9]){0x03, 0x0F, 0, 0, 60, 0, 0xFF, 0x00, 0xEB}, 9));
    // While player 0 is blocked, send 0.2 then 0.3 + high 0.05 -> merges into one follow-up report [30, 5]
    dm_vibration_update l0b[] = {{0, 0, {0.2f, 160, 0, 320}}, {0, 1, {0.2f, 160, 0, 320}}};
    dm_vibration_update l0c[] = {{0, 0, {0.3f, 160, 0.05f, 320}}, {0, 1, {0.3f, 160, 0.05f, 320}}};
    dm_haptics_send(l0b, 2); dm_haptics_send(l0c, 2);
    dispatch_sync(queue, ^{});   // both updates processed on queue while write 1 is still blocked
    dispatch_semaphore_signal(lnPad.writeGate);   // release [10, 0]
    dispatch_semaphore_wait(lnPad.writeStarted, DISPATCH_TIME_FOREVER);   // merged [30, 5] starts
    // While [30, 5] is blocked, send a short pulse 0.8 -> 0: peak [80, 0] must play, then zero stop
    dm_vibration_update l0p[] = {{0, 0, {0.8f, 160, 0, 320}}, {0, 1, {0.8f, 160, 0, 320}}};
    dm_vibration_update l0z[] = {{0, 0, {0, 160, 0, 320}}, {0, 1, {0, 160, 0, 320}}};
    dm_haptics_send(l0p, 2); dm_haptics_send(l0z, 2);
    dispatch_sync(queue, ^{});
    lnPad.writeStarted = nil;
    dispatch_semaphore_signal(lnPad.writeGate);   // release [30, 5]
    dispatch_semaphore_signal(lnPad.writeGate);   // release peak [80, 0]
    dispatch_semaphore_signal(lnPad.writeGate);   // release stop [0, 0]
    drain();
    lnPad.writeGate = nil;
    assert(lnPad.reports.count == before + 4);
    assert(!memcmp(lnPad.reports[before + 0].bytes, (const uint8_t[9]){0x03, 0x0F, 0, 0, 10, 0, 0xFF, 0x00, 0xEB}, 9));
    assert(!memcmp(lnPad.reports[before + 1].bytes, (const uint8_t[9]){0x03, 0x0F, 0, 0, 30, 5, 0xFF, 0x00, 0xEB}, 9));
    assert(!memcmp(lnPad.reports[before + 2].bytes, (const uint8_t[9]){0x03, 0x0F, 0, 0, 80, 0, 0xFF, 0x00, 0xEB}, 9));
    assert(!memcmp(lnPad.reports[before + 3].bytes, lunaZero, 9));
    // Focus suspend while a nonzero write is in flight queues an immediate zero stop as soon as the write finishes
    lnPad.writeStarted = dispatch_semaphore_create(0);
    lnPad.writeGate = dispatch_semaphore_create(0);
    before = lnPad.reports.count;
    dm_vibration_update l0s[] = {{0, 0, {0.5f, 160, 0, 320}}, {0, 1, {0.5f, 160, 0, 320}}};
    dm_haptics_send(l0s, 2);
    dispatch_semaphore_wait(lnPad.writeStarted, DISPATCH_TIME_FOREVER);
    suspend(DM_HAPTICS_INACTIVE, YES);   // must not deadlock waiting on the blocked BLE write
    lnPad.writeStarted = nil;
    dispatch_semaphore_signal(lnPad.writeGate);   // release [50, 0]
    dispatch_semaphore_signal(lnPad.writeGate);   // release deferred suspend stop [0, 0]
    drain();
    lnPad.writeGate = nil;
    assert(lnPad.reports.count == before + 2 && !memcmp(lnPad.report.bytes, lunaZero, 9));
    suspend(DM_HAPTICS_INACTIVE, NO); drain();
    // Disconnect while a nonzero write is in flight sends one release stop and closes the handle once done
    lnPad.writeStarted = dispatch_semaphore_create(0);
    lnPad.writeGate = dispatch_semaphore_create(0);
    before = lnPad.reports.count;
    int closesBefore = lnPad.closes;
    dm_haptics_send(l0s, 2);
    dispatch_semaphore_wait(lnPad.writeStarted, DISPATCH_TIME_FOREVER);
    dm_haptics_apple_controller(0, nil);   // returns without waiting for the blocked write; keeps dev open until done
    assert(!erm_hid_of(0) && lnPad.closes == closesBefore);
    lnPad.writeStarted = nil;
    dispatch_semaphore_signal(lnPad.writeGate);   // release [50, 0]
    dispatch_semaphore_signal(lnPad.writeGate);   // release disconnect stop [0, 0]
    drain();
    lnPad.writeGate = nil;
    assert(lnPad.reports.count == before + 2 && !memcmp(lnPad.report.bytes, lunaZero, 9) && lnPad.closes == closesBefore + 1);
    // Timeout (firmware 305164020): disables the route immediately, closes the handle, and latches the spec for the session
    // so bluetoothd's forced disconnect + reconnect does not loop 30 s timeouts
    dm_haptics_apple_controller(1, nil); drain();
    assert(lnPad2.closes == 1);
    rumble_log = YES;
    dm_haptics_apple_controller(0, (id)lc); drain();
    assert(erm_hid_of(0) == lnPad);
    lnPad.reportError = kIOReturnTimeout;
    attemptsBefore = lnPad.reportAttempts;
    closesBefore = lnPad.closes;
    int opensBefore = lnPad.opens;
    send_pair(0.4f, 0.4f);
    assert(lnPad.reportAttempts == attemptsBefore + 1 && !erm_hid_of(0) && !(dm_haptics_available() & 1) && lnPad.closes == closesBefore + 1);
    lnPad.reportError = kIOReturnSuccess;
    send_pair(0.6f, 0.6f);
    assert(lnPad.reportAttempts == attemptsBefore + 1);   // nothing sent after timeout
    // Reconnect after timeout stays disabled for the session
    dm_haptics_apple_controller(0, nil); drain();
    dm_haptics_apple_controller(0, (id)lc); drain();
    assert(!erm_hid_of(0) && !(dm_haptics_available() & 1) && lnPad.opens == opensBefore);
    dm_haptics_apple_controller(0, nil); drain();
    // Disconnect while a timing-out write is in flight: skips the release stop (no second 30 s hang), closes once done,
    // latches the timeout for the session, and does not disturb a replacement controller on the same player slot
    dispatch_sync(queue, ^{ erm_hid_timed_out = 0; });
    dm_haptics_apple_controller(0, (id)lc); drain();
    lnPad.writeStarted = dispatch_semaphore_create(0);
    lnPad.writeGate = dispatch_semaphore_create(0);
    lnPad.reportError = kIOReturnTimeout;
    attemptsBefore = lnPad.reportAttempts;
    closesBefore = lnPad.closes;
    dm_haptics_send(l0s, 2);
    dispatch_semaphore_wait(lnPad.writeStarted, DISPATCH_TIME_FOREVER);
    dm_haptics_apple_controller(0, (id)dsAlongsideCtrl);   // replace player 0 with DS4 while Luna write is stuck
    assert(hid_of(0) == dsAlongside && (dm_haptics_available() & 1));
    lnPad.writeStarted = nil;
    dispatch_semaphore_signal(lnPad.writeGate);   // stuck write returns kIOReturnTimeout
    drain();
    lnPad.writeGate = nil;
    lnPad.reportError = kIOReturnSuccess;
    assert(lnPad.reportAttempts == attemptsBefore + 1 && lnPad.closes == closesBefore + 1);   // no second stop attempt
    assert(hid_of(0) == dsAlongside && (dm_haptics_available() & 1));   // replacement controller unaffected
    dm_haptics_apple_controller(0, (id)lc); drain();
    assert(!erm_hid_of(0) && !(dm_haptics_available() & 1));   // timeout still latched for Luna
    dm_haptics_apple_controller(0, nil); drain();
    rumble_log = NO;
    dispatch_sync(queue, ^{ erm_hid_timed_out = 0; });
    assert(objects == 0);
    [registry removeAllObjects];

    // Default (1), high (12), and capped (16, from >RUMBLE_GAIN_MAX) gain output across Core Haptics and physical motor routes (issue #2148)
    {
        float gDef = rumble_gain(NULL, 1), g12 = rumble_gain("12", 1), gCap = rumble_gain("40", 1);
        assert(gDef == 1.0f && g12 == 12.0f && gCap == RUMBLE_GAIN_MAX);
        // Core Haptics, with and without DM_RUMBLE_MIN
        TestController *chCtrl = [TestController new]; chCtrl.haptics = [TestHaptics new];
        dm_haptics_apple_controller(0, (id)chCtrl); drain();
        dispatch_sync(queue, ^{ gain = gDef; rumble_min = 0; });
        send_pair(0.06f, 0);
        TestEngine *chEng = chCtrl.haptics.engines.lastObject;
        assert(fabsf(chEng.testPlayer.levels.lastObject.floatValue - 0.06f) < 1e-5f);
        dispatch_sync(queue, ^{ gain = g12; });
        send_pair(0.05f, 0);
        assert(fabsf(chEng.testPlayer.levels.lastObject.floatValue - 0.60f) < 1e-5f);
        dispatch_sync(queue, ^{ gain = gCap; });
        send_pair(0.06f, 0);
        assert(fabsf(chEng.testPlayer.levels.lastObject.floatValue - 0.96f) < 1e-5f);
        send_pair(0.23f, 0);   // 0.23 * 16 = 3.68 -> clamped to 1
        assert(chEng.testPlayer.levels.lastObject.floatValue == 1.0f);
        dispatch_sync(queue, ^{ rumble_min = 0.5f; });
        send_pair(0.03f, 0);   // 0.03 * 16 = 0.48 <= 0.5 -> silent
        assert(chEng.testPlayer.levels.lastObject.floatValue == 0.0f);
        send_pair(0.05f, 0);   // 0.05 * 16 = 0.80 -> (0.80 - 0.5) / 0.5 = 0.60
        assert(fabsf(chEng.testPlayer.levels.lastObject.floatValue - 0.60f) < 1e-5f);
        send_pair(0, 0);
        dm_haptics_apple_controller(0, nil); drain();
        dispatch_sync(queue, ^{ gain = 1; rumble_min = 0; });

        // Physical motors — Switch Pro Controller report 0x10 (default, 12x, and capped 16x saturation to max code 100)
        TestHid *gPro = hid_add_vp(0x057E, 0x2009);
        TestController *gProCtrl = [TestController new]; gProCtrl.haptics = [TestHaptics new]; gProCtrl.productCategory = @"Switch Pro Controller"; gProCtrl.vendorName = @"Pro Controller";
        dm_haptics_apple_controller(0, (id)gProCtrl); drain();
        assert(pro_of(0) == gPro);
        uint8_t wantPro[4];
        dm_vibration vProDef = {0.06f, 160, 0, 320}, vPro12 = {0.60f, 160, 0, 320}, vProSat = {1.0f, 160, 1.0f, 320};
        dispatch_sync(queue, ^{ gain = gDef; });
        send_pair(0.06f, 0);
        jc1_rumble_encode(&vProDef, wantPro);
        assert(!memcmp((const uint8_t *)gPro.report.bytes + 2, wantPro, 4));
        advance(0.020);
        dispatch_sync(queue, ^{ gain = g12; });
        send_pair(0.05f, 0);   // 0.05 * 12 = 0.60
        jc1_rumble_encode(&vPro12, wantPro);
        assert(!memcmp((const uint8_t *)gPro.report.bytes + 2, wantPro, 4));
        advance(0.020);
        dispatch_sync(queue, ^{ gain = gCap; });
        dm_vibration_update proSat[] = {{0, 0, {0.23f, 160, 0.23f, 320}}, {0, 1, {0, 160, 0, 320}}};
        dm_haptics_send(proSat, 2); drain();
        jc1_rumble_encode(&vProSat, wantPro);
        assert(!memcmp((const uint8_t *)gPro.report.bytes + 2, wantPro, 4));
        dm_haptics_apple_controller(0, nil); drain();

        // Physical motors — DualShock 4 HID effects report (default, 12x, and capped 16x saturation to 255)
        TestHid *gDs4 = hid_add(0x05C4);
        TestController *gDs4Ctrl = [TestController new]; gDs4Ctrl.haptics = [TestHaptics new]; gDs4Ctrl.productCategory = GCProductCategoryDualShock4;
        dm_haptics_apple_controller(0, (id)gDs4Ctrl); drain();
        assert(hid_of(0) == gDs4);
        dispatch_sync(queue, ^{ gain = gDef; });
        send_pair(0.06f, 0.06f);
        assert(((const uint8_t *)gDs4.report.bytes)[7] == 15 && ((const uint8_t *)gDs4.report.bytes)[6] == 0);
        dispatch_sync(queue, ^{ gain = g12; });
        send_pair(0.05f, 0.05f);   // 0.05 * 12 = 0.60 -> 153
        assert(((const uint8_t *)gDs4.report.bytes)[7] == 153 && ((const uint8_t *)gDs4.report.bytes)[6] == 0);
        dispatch_sync(queue, ^{ gain = gCap; });
        dm_vibration_update dsSat[] = {{0, 0, {0.23f, 160, 0.23f, 320}}, {0, 1, {0.23f, 160, 0.23f, 320}}};
        dm_haptics_send(dsSat, 2); drain();
        assert(((const uint8_t *)gDs4.report.bytes)[7] == 255 && ((const uint8_t *)gDs4.report.bytes)[6] == 255);
        dm_haptics_apple_controller(0, nil); drain();

        // Physical motors — dual-ERM HID reports (8BitDo 0..255, Stadia 0..65535, Luna 0..100) at default, 12x, and capped 16x saturation
        TestHid *gEb = hid_add_vp(0x2DC8, 0x6012);
        TestController *gEbCtrl = [TestController new]; gEbCtrl.haptics = [TestHaptics new]; gEbCtrl.haptics.supportedLocalities = [NSSet set]; gEbCtrl.vendorName = @"8BitDo Ultimate 2 Wireless";
        dm_haptics_apple_controller(0, (id)gEbCtrl); drain();
        assert(erm_hid_of(0) == gEb);
        dispatch_sync(queue, ^{ gain = gDef; });
        send_pair(0.06f, 0.06f);   // 0.06 * 255 = 15
        assert(((const uint8_t *)gEb.report.bytes)[1] == 15 && ((const uint8_t *)gEb.report.bytes)[2] == 0);
        advance(0.025);
        dispatch_sync(queue, ^{ gain = g12; });
        send_pair(0.05f, 0.05f);   // 0.60 * 255 = 153
        assert(((const uint8_t *)gEb.report.bytes)[1] == 153 && ((const uint8_t *)gEb.report.bytes)[2] == 0);
        advance(0.025);
        dispatch_sync(queue, ^{ gain = gCap; });
        dm_vibration_update ebSat[] = {{0, 0, {0.23f, 160, 0.23f, 320}}, {0, 1, {0.23f, 160, 0.23f, 320}}};
        dm_haptics_send(ebSat, 2); drain();
        assert(((const uint8_t *)gEb.report.bytes)[1] == 255 && ((const uint8_t *)gEb.report.bytes)[2] == 255);
        dm_haptics_apple_controller(0, nil); drain();

        TestHid *gStadia = hid_add_vp(0x18D1, 0x9400); gStadia.bluetooth = NO; gStadia.transport = @"USB";
        TestController *gStadiaCtrl = [TestController new]; gStadiaCtrl.haptics = [TestHaptics new]; gStadiaCtrl.haptics.supportedLocalities = [NSSet set]; gStadiaCtrl.vendorName = @"Stadia Controller rev. A";
        dm_haptics_apple_controller(0, (id)gStadiaCtrl); drain();
        assert(erm_hid_of(0) == gStadia);
        dispatch_sync(queue, ^{ gain = gDef; });
        send_pair(0.05f, 0.05f);   // 0.05 * 65535 = 3277 = 0x0CCD
        b = gStadia.report.bytes;
        assert(b[1] == 0xCD && b[2] == 0x0C && b[3] == 0 && b[4] == 0);
        advance(0.025);
        dispatch_sync(queue, ^{ gain = g12; });
        send_pair(0.06f, 0.06f);   // 0.72 * 65535 = 47185 = 0xB851
        b = gStadia.report.bytes;
        assert(b[1] == 0x51 && b[2] == 0xB8 && b[3] == 0 && b[4] == 0);
        advance(0.025);
        dispatch_sync(queue, ^{ gain = gCap; });
        dm_vibration_update stSat[] = {{0, 0, {0.23f, 160, 0.23f, 320}}, {0, 1, {0.23f, 160, 0.23f, 320}}};
        dm_haptics_send(stSat, 2); drain();
        b = gStadia.report.bytes;
        assert(b[1] == 0xFF && b[2] == 0xFF && b[3] == 0xFF && b[4] == 0xFF);
        dm_haptics_apple_controller(0, nil); drain();

        TestHid *gLuna = hid_add_vp(0x0171, 0x0419); gLuna.transport = @"Bluetooth Low Energy";
        TestController *gLunaCtrl = [TestController new]; gLunaCtrl.haptics = [TestHaptics new]; gLunaCtrl.haptics.supportedLocalities = [NSSet set]; gLunaCtrl.vendorName = @"Luna Gamepad";
        dm_haptics_apple_controller(0, (id)gLunaCtrl); drain();
        assert(erm_hid_of(0) == gLuna);
        dispatch_sync(queue, ^{ gain = gDef; });
        send_pair(0.06f, 0.06f);   // 0.06 * 100 = 6
        assert(((const uint8_t *)gLuna.report.bytes)[4] == 6 && ((const uint8_t *)gLuna.report.bytes)[5] == 0);
        dispatch_sync(queue, ^{ gain = g12; });
        send_pair(0.05f, 0.05f);   // 0.60 * 100 = 60
        assert(((const uint8_t *)gLuna.report.bytes)[4] == 60 && ((const uint8_t *)gLuna.report.bytes)[5] == 0);
        dispatch_sync(queue, ^{ gain = gCap; });
        dm_vibration_update lnSat[] = {{0, 0, {0.23f, 160, 0.23f, 320}}, {0, 1, {0.23f, 160, 0.23f, 320}}};
        dm_haptics_send(lnSat, 2); drain();
        assert(((const uint8_t *)gLuna.report.bytes)[4] == 100 && ((const uint8_t *)gLuna.report.bytes)[5] == 100);
        dm_haptics_apple_controller(0, nil); drain();

        // Physical motors — custom sink (Joy-Con 1 / raw HID / Switch 2): default, 12x, and capped 16x saturation to 1.0
        dm_haptics_apple_set_sink(0, test_sink); drain();
        dispatch_sync(queue, ^{ gain = gDef; });
        send_pair(0.06f, 0);
        assert(fabsf(recordedSink.motor[0].amplitude_low - 0.06f) < 1e-5f && recordedSink.motor[0].amplitude_high == 0);
        dispatch_sync(queue, ^{ gain = g12; });
        send_pair(0.05f, 0);
        assert(fabsf(recordedSink.motor[0].amplitude_low - 0.60f) < 1e-5f);
        dispatch_sync(queue, ^{ gain = gCap; });
        dm_vibration_update skSat[] = {{0, 0, {0.23f, 160, 0.23f, 320}}, {0, 1, {0, 160, 0, 320}}};
        dm_haptics_send(skSat, 2); drain();
        assert(recordedSink.motor[0].amplitude_low == 1.0f && recordedSink.motor[0].amplitude_high == 1.0f);
        dm_haptics_apple_set_sink(0, NULL); drain();

        dispatch_sync(queue, ^{ gain = 1; rumble_min = 0; });
        assert(objects == 0);
        [registry removeAllObjects];
    }

    dm_haptics_apple_shutdown();
    puts("Apple haptics: channels, pulses, idle release, startup handlers, engine replacement, backoff, stale callbacks, plain players, Joy-Con recovery and lifetime, the DualSense's handles, level cutoff, DualShock 4, Pro Controller, 8BitDo, Stadia and Luna report routes passed");
} }
