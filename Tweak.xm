// 微信推送机器人（HBWxRobot）v0.5.10
// 0.5.10：新增云端配置拉取与日志静默上报（纯旁路，不改收发/游标）。
// 服务器 → 插件长轮询 → 指定微信群
// 仅用于本人小范围内部通知；不要用于群发、营销或骚扰。
//
// 服务器接口约定：
//   GET  {base}/api/robot/pull?since=<lastId>&limit=20
//        Header: Authorization: Bearer <token>
//        -> {"ok":true,"items":[{"id":12,"text":"标题\n正文"}]}
//   POST {base}/api/robot/ack
//        {"ids":[12,13]}
//
// 入口：聊天页右上角「机器人」按钮；也保留「收纳插件」插件箱入口
// 日志：微信 Documents/HBWxRobot.log

#import <Foundation/Foundation.h>
#import <UIKit/UIKit.h>
#import <AVFoundation/AVFoundation.h>
#import <objc/runtime.h>
#import <objc/message.h>
#include <sys/sysctl.h>
#include <ifaddrs.h>
#include <net/if.h>
#import <Network/Network.h>

#pragma clang diagnostic ignored "-Wdeprecated-declarations"

static NSString *const kSuite      = @"com.hb.wxrobot";
static NSString *const kBaseURL    = @"baseURL";
static NSString *const kCode       = @"accessCode";
static NSString *const kToken      = @"token";
static NSString *const kGroupID    = @"groupID";
static NSString *const kEnabled    = @"enabled";
static NSString *const kLastID     = @"lastID";
static NSString *const kSentIDs    = @"sentIDs";
static NSString *const kLastGroup  = @"lastGroup";
static NSString *const kLastChat   = @"lastChat";
static NSString *const kLastGh     = @"lastGh";
static NSString *const kLastPoll   = @"lastPoll";
static NSString *const kLastError  = @"lastError";
static NSString *const kKeepAlive  = @"keepAlive";
static NSString *const kWatchdog   = @"watchdog";
static NSString *const kServerInfo = @"serverInfo";
static NSString *const kRechargePending = @"rechargePending";
static NSString *const kLastRecharge = @"lastRecharge";
// 已发送成功但 ack 上报失败的消息 id，落盘后下次联网补报，避免服务端误判未送达。
static NSString *const kPendingAcks = @"pendingAcks";
static NSString *const kVersion    = @"0.5.20";
// 0.5.14：功能开关（云端 features.*）读取；未下发时一律按开启，保证旧后台行为不变。
static BOOL HBFeatureOn(NSString *name);
// 同一条消息连续发送失败多少次后，本地游标先跳过，避免永久堵住后面的消息；
// 不 ack，服务端超时后会转企微备选通道。
static const NSInteger kMaxSendFailsBeforeSkip = 20;
static NSString *const kDefaultBase = @"http://114.132.200.210:8082";

// 充值捕获函数定义在文件后部，核心类和钩子需要先看到声明。
static void HBRechargeFlush(void);
static void HBRechargeHeartbeat(void);
static BOOL HBRechargeHandle(NSString *from, NSString *content);
static void HBRechargeEnqueue(NSDictionary *item);
static BOOL HBRechargeStore(NSDictionary *item);
static void HBRechargeBackfill(NSString *from, void (^done)(NSUInteger found, NSUInteger scanned, NSString *error));

#pragma mark - 基础

static NSUserDefaults *HBDef(void) {
    static NSUserDefaults *d = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ d = [[NSUserDefaults alloc] initWithSuiteName:kSuite]; });
    return d;
}

static NSString *HBStr(NSString *key) {
    id v = [HBDef() objectForKey:key];
    return [v isKindOfClass:[NSString class]] ? v : nil;
}

static void HBSetStr(NSString *key, NSString *value) {
    if (value.length) [HBDef() setObject:value forKey:key];
    else [HBDef() removeObjectForKey:key];
    [HBDef() synchronize];
}

static NSString *HBLogPath(void) {
    static NSString *path = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        NSString *doc = NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES).firstObject;
        if (!doc) doc = NSTemporaryDirectory();
        path = [doc stringByAppendingPathComponent:@"HBWxRobot.log"];
    });
    return path;
}

// 云模块总开关：0=完全不启动（不建会话、不起定时器、不取配置），等价 0.5.9 行为。
// 闪退未拿到真机崩溃栈之前，先按 0 发包，保证收发不受影响。
#define HB_CLOUD_ON 1

// 只读已有的 base/token；配置拉取、日志批量上报全部异步且失败静默。
// 不改动 pull/ack/fail/游标，任何异常都不得影响消息收发；缓冲有上限，超限丢最旧。

#pragma mark - 云端配置 / 日志上报（0.5.11：主线程 NSTimer + sharedSession，不新建线程/会话）
// 0.5.10 用 dispatch_source + 自建 NSURLSession + 加载期启动，真机注入即闪退。
// 本版全部复用插件既有机制：主线程 NSTimer（与 pollTimer 同款）、[NSURLSession sharedSession]、
// 每次现建 NSDateFormatter（与 HBLog 同款），启动时机放在机器人核心 start，不在加载期跑。

static NSString *HBSelfNickCached(void);
static NSString *HBSelfUsrCached(void);

static NSString *const kHBDeviceID = @"deviceID";
static NSString *const kHBCloudCfg = @"cloudConfigV1";

static NSString *HBCloudStamp(void) {
    NSDateFormatter *f = [[NSDateFormatter alloc] init];
    f.dateFormat = @"yyyy-MM-dd HH:mm:ss";
    f.locale = [NSLocale localeWithLocaleIdentifier:@"en_US_POSIX"];
    NSString *s = [f stringFromDate:[NSDate date]];
    return s.length ? s : @"";
}

@interface HBCloud : NSObject
@property (nonatomic, strong) NSMutableArray<NSDictionary *> *events;
@property (nonatomic, strong) NSLock *lock;
@property (nonatomic, strong) NSDictionary *cfgCache;
@property (nonatomic, strong) NSTimer *timer;
@property (nonatomic, assign) BOOL started;
@property (nonatomic, assign) BOOL inFlight;
@property (nonatomic, assign) BOOL disabled;
@property (nonatomic, assign) NSInteger failures;
@property (nonatomic, assign) NSTimeInterval lastConfigAt;
+ (instancetype)shared;
- (void)start;
- (void)logLine:(NSString *)line;
- (void)logTelemetry:(NSString *)event ctx:(NSDictionary *)ctx level:(NSString *)level;
- (void)tick;
@end

@implementation HBCloud

+ (instancetype)shared {
    static HBCloud *obj = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ obj = [[HBCloud alloc] init]; });
    return obj;
}

- (instancetype)init {
    if ((self = [super init])) {
        _events = [NSMutableArray array];
        _lock = [[NSLock alloc] init];
        _cfgCache = @{};
    }
    return self;
}

// 只由机器人核心 start 在主线程调用（此时微信已完成启动），加载期一律不跑。
- (void)start {
    if (self.started || self.disabled) return;
    @try {
        self.started = YES;
        id c = [HBDef() dictionaryForKey:kHBCloudCfg];
        if ([c isKindOfClass:[NSDictionary class]]) self.cfgCache = c;
        __weak HBCloud *weak = self;
        self.timer = [NSTimer scheduledTimerWithTimeInterval:20.0 repeats:YES block:^(NSTimer *t) {
            [weak tick];
        }];
        [self tick];
    } @catch (__unused NSException *e) {
        self.disabled = YES;
    }
}

// 未 start 之前只丢弃，不做任何初始化：确保日志挂钩不会在加载期拉起重逻辑。
- (void)logLine:(NSString *)line {
    if (!self.started || self.disabled || !line.length) return;
    @try {
        if (![self boolPath:@"log.upload" def:YES]) return;
        NSString *msg = line;
        if (msg.length > 1800) msg = [[msg substringToIndex:1800] stringByAppendingString:@"…"];
        NSDictionary *e = @{@"ts": HBCloudStamp(), @"level": @"info",
                            @"event": @"plugin_log", @"msg": msg};
        [self.lock lock];
        if (self.events.count >= 300) [self.events removeObjectAtIndex:0];
        [self.events addObject:e];
        NSUInteger n = self.events.count;
        [self.lock unlock];
        NSInteger batch = MAX(1, MIN(200, [self intPath:@"log.batchMax" def:50]));
        if (n >= (NSUInteger)batch) [self flushLogs];
    } @catch (__unused NSException *e) {
        [self noteFailure];
    }
}

- (void)tick {
    if (!self.started || self.disabled) return;
    @try {
        NSTimeInterval now = [NSDate timeIntervalSinceReferenceDate];
        if (now - self.lastConfigAt > 300) [self fetchConfig];
        [self flushLogs];
    } @catch (__unused NSException *e) {
        [self noteFailure];
    }
}

// 连续异常自动停用云模块：宁可没有日志，也不能拖累插件。
- (void)noteFailure {
    @synchronized (self) {
        self.failures += 1;
        if (self.failures >= 5) {
            self.disabled = YES;
            if (self.timer) { [self.timer invalidate]; self.timer = nil; }
        }
    }
}

- (id)cfgPath:(NSString *)path {
    id cur = self.cfgCache;
    for (NSString *p in [path componentsSeparatedByString:@"."]) {
        if ([cur isKindOfClass:[NSDictionary class]] && cur[p] && cur[p] != [NSNull null]) cur = cur[p];
        else return nil;
    }
    return (cur == [NSNull null]) ? nil : cur;
}

- (BOOL)boolPath:(NSString *)path def:(BOOL)def {
    id v = [self cfgPath:path];
    if ([v isKindOfClass:[NSNumber class]]) return [v boolValue];
    if ([v isKindOfClass:[NSString class]]) return [(NSString *)v boolValue];
    return def;
}

- (NSInteger)intPath:(NSString *)path def:(NSInteger)def {
    id v = [self cfgPath:path];
    if ([v isKindOfClass:[NSNumber class]]) return [v integerValue];
    if ([v isKindOfClass:[NSString class]]) return [(NSString *)v integerValue];
    return def;
}

- (NSString *)apiBase {
    NSString *b = HBStr(kBaseURL);
    return b.length ? b : kDefaultBase;
}

// 设备标识与机型全部避开 UIKit：UIDevice/identifierForVendor 只能在主线程调用。
- (NSString *)deviceID {
    NSString *d = HBStr(kHBDeviceID);
    if (d.length) return d;
    @try {
        NSString *v = [[NSUUID UUID] UUIDString];
        NSString *hex = [[v stringByReplacingOccurrencesOfString:@"-" withString:@""] lowercaseString];
        if (hex.length > 12) hex = [hex substringToIndex:12];
        d = [NSString stringWithFormat:@"ios-%@", hex];
        HBSetStr(kHBDeviceID, d);
    } @catch (__unused NSException *e) {
        d = @"ios-unknown";
    }
    return d;
}

- (NSString *)hwMachine {
    @try {
        size_t sz = 0;
        if (sysctlbyname("hw.machine", NULL, &sz, NULL, 0) == 0 && sz > 0 && sz < 128) {
            char buf[128] = {0};
            if (sysctlbyname("hw.machine", buf, &sz, NULL, 0) == 0 && buf[0])
                return [NSString stringWithUTF8String:buf];
        }
    } @catch (__unused NSException *e) {}
    return @"iPhone";
}

- (NSString *)osVersionText {
    @try {
        NSString *s = [[NSProcessInfo processInfo] operatingSystemVersionString];
        if (s.length) return s;
    } @catch (__unused NSException *e) {}
    return @"";
}

// 0.5.14：临时详细日志——只有后台把本机 deviceId 列进 debug.devices、
// 且当前时间未过 debug.until 时才额外上报 debug 明细。
- (BOOL)debugForDevice {
    @try {
        id devs = [self cfgPath:@"debug.devices"];
        if (![devs isKindOfClass:[NSArray class]] || ![(NSArray *)devs count]) return NO;
        NSString *until = [self cfgPath:@"debug.until"];
        if ([until isKindOfClass:[NSString class]] && until.length) {
            NSDateFormatter *f = [[NSDateFormatter alloc] init];
            f.dateFormat = @"yyyy-MM-dd HH:mm:ss";
            NSDate *d = [f dateFromString:until];
            if (d && [[NSDate date] compare:d] != NSOrderedAscending) return NO;
        }
        return [(NSArray *)devs containsObject:[self deviceID]];
    } @catch (__unused NSException *e) { return NO; }
}

- (void)logDebug:(NSString *)msg {
    if (!self.started || self.disabled || !msg.length) return;
    @try {
        if (![self boolPath:@"log.upload" def:YES]) return;
        NSDictionary *e = @{@"ts": HBCloudStamp(), @"level": @"debug",
                            @"event": @"plugin_debug", @"msg": msg};
        [self.lock lock];
        if (self.events.count < 300) [self.events addObject:e];
        [self.lock unlock];
    } @catch (__unused NSException *e) { }
}

// 0.5.15：结构化状态埋点（服务端按白名单裁剪 ctx，未知字段丢弃）。
- (void)logTelemetry:(NSString *)event ctx:(NSDictionary *)ctx level:(NSString *)level {
    if (!self.started || self.disabled || !event.length) return;
    @try {
        if (![self boolPath:@"log.upload" def:YES]) return;
        NSMutableDictionary *e = [NSMutableDictionary dictionary];
        e[@"ts"] = HBCloudStamp();
        e[@"level"] = level.length ? level : @"info";
        e[@"event"] = event;
        // 服务端按“事件根字段白名单”过滤，ctx 必须摊平进事件体，不能嵌套。
        if ([ctx isKindOfClass:[NSDictionary class]]) {
            for (NSString *k in ctx) {
                if ([k isEqualToString:@"ts"] || [k isEqualToString:@"level"] ||
                    [k isEqualToString:@"event"] || [k isEqualToString:@"msg"]) continue;
                id v = ctx[k];
                if ([v isKindOfClass:[NSNumber class]] || [v isKindOfClass:[NSString class]]) e[k] = v;
            }
        }
        [self.lock lock];
        if (self.events.count < 300) [self.events addObject:e];
        [self.lock unlock];
    } @catch (__unused NSException *e) { }
}

- (void)fetchConfig {
    if (!self.started || self.disabled) return;
    NSString *base = [self apiBase];
    NSString *token = HBStr(kToken);
    if (!base.length || !token.length) return;
    self.lastConfigAt = [NSDate timeIntervalSinceReferenceDate];
    @try {
        NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:
            [NSURL URLWithString:[base stringByAppendingString:@"/api/robot/config"]]];
        req.HTTPMethod = @"GET";
        req.timeoutInterval = 12;
        [req setValue:[NSString stringWithFormat:@"Bearer %@", token] forHTTPHeaderField:@"Authorization"];
        NSURLSessionDataTask *t = [[NSURLSession sharedSession] dataTaskWithRequest:req
            completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
                @try {
                    NSInteger code = [(NSHTTPURLResponse *)resp statusCode];
                    if (err || code != 200 || !data.length) return;
                    NSDictionary *j = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
                    if ([j isKindOfClass:[NSDictionary class]] && [j[@"ok"] boolValue]) {
                        HBCloud *c = [HBCloud shared];
                        c.cfgCache = j;
                        [HBDef() setObject:j forKey:kHBCloudCfg];
                    }
                } @catch (__unused NSException *e) {}
            }];
        [t resume];
    } @catch (__unused NSException *e) {
        [self noteFailure];
    }
}

- (void)flushLogs {
    if (!self.started || self.disabled) return;
    NSString *base = [self apiBase];
    NSString *token = HBStr(kToken);
    if (!base.length || !token.length) return;
    if (![self boolPath:@"log.upload" def:YES]) return;

    NSArray *batchEvents = nil;
    [self.lock lock];
    if (self.inFlight || self.events.count == 0) {
        [self.lock unlock];
        return;
    }
    NSInteger batch = MAX(1, MIN(200, [self intPath:@"log.batchMax" def:50]));
    NSUInteger take = MIN(self.events.count, (NSUInteger)batch);
    batchEvents = [self.events subarrayWithRange:NSMakeRange(0, take)];
    [self.events removeObjectsInRange:NSMakeRange(0, take)];
    self.inFlight = YES;
    [self.lock unlock];

    @try {
        NSDictionary *body = @{
            @"source": @"plugin",
            @"deviceId": [self deviceID],
            @"model": [self hwMachine],
            @"appVersion": kVersion,
            @"osVersion": [self osVersionText],
            @"wxName": HBSelfNickCached() ?: @"",
            @"events": batchEvents
        };
        NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:
            [NSURL URLWithString:[base stringByAppendingString:@"/api/robot/logs"]]];
        req.HTTPMethod = @"POST";
        req.timeoutInterval = 12;
        [req setValue:@"application/json" forHTTPHeaderField:@"Content-Type"];
        [req setValue:[NSString stringWithFormat:@"Bearer %@", token] forHTTPHeaderField:@"Authorization"];
        req.HTTPBody = [NSJSONSerialization dataWithJSONObject:body options:0 error:nil];
        NSURLSessionDataTask *t = [[NSURLSession sharedSession] dataTaskWithRequest:req
            completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
                // 日志仅用于排查：失败不回灌、不重试，避免堆积或与主轮询抢连接。
                HBCloud *c = [HBCloud shared];
                [c.lock lock];
                c.inFlight = NO;
                [c.lock unlock];
            }];
        [t resume];
    } @catch (__unused NSException *e) {
        self.inFlight = NO;
        [self noteFailure];
    }
}

@end

#pragma mark - 轻量状态埋点（0.5.15）

// 当前前后台状态，直接用 UIApplication 口径，避免自己维护状态漂移。
static NSString *HBAppStateText(void) {
    @try {
        switch ([[UIApplication sharedApplication] applicationState]) {
            case UIApplicationStateActive:   return @"fg";
            case UIApplicationStateInactive: return @"inactive";
            case UIApplicationStateBackground: return @"bg";
            default: break;
        }
    } @catch (__unused NSException *e) {}
    return @"?";
}

static BOOL HBFeatureOn(NSString *name) {
    @try {
        id v = [[HBCloud shared] cfgPath:[@"features." stringByAppendingString:name]];
        if (v) return [v boolValue];
    } @catch (__unused NSException *e) { }
    return YES;
}

static __attribute__((unused)) void HBCloudIngest(NSString *line) {
    @try {
        [[HBCloud shared] logLine:line];
    } @catch (__unused NSException *e) {}
}


static void HBLog(NSString *fmt, ...) {
    va_list args;
    va_start(args, fmt);
    NSString *line = [[NSString alloc] initWithFormat:fmt arguments:args];
    va_end(args);
    NSDateFormatter *df = [[NSDateFormatter alloc] init];
    df.dateFormat = @"HH:mm:ss";
    NSString *full = [NSString stringWithFormat:@"[%@] %@\n", [df stringFromDate:[NSDate date]], line];
    @try {
        NSString *path = HBLogPath();
        NSFileHandle *fh = [NSFileHandle fileHandleForWritingAtPath:path];
        if (!fh) [full writeToFile:path atomically:YES encoding:NSUTF8StringEncoding error:nil];
        else {
            [fh seekToEndOfFile];
            [fh writeData:[full dataUsingEncoding:NSUTF8StringEncoding]];
            [fh closeFile];
        }
        NSDictionary *attr = [[NSFileManager defaultManager] attributesOfItemAtPath:path error:nil];
        if (attr && [attr[NSFileSize] unsignedLongLongValue] > 512ULL * 1024ULL)
            [[NSFileManager defaultManager] removeItemAtPath:path error:nil];
    } @catch (__unused NSException *e) { }
#if HB_CLOUD_ON
    HBCloudIngest(full);
#endif
}

static BOOL HBBool(NSString *key, BOOL def) {
    id v = [HBDef() objectForKey:key];
    return v ? [v boolValue] : def;
}

static void HBBoolSet(NSString *key, BOOL value) {
    [HBDef() setObject:@(value) forKey:key];
    [HBDef() synchronize];
}

static BOOL HBSet(id obj, NSString *key, id value) {
    @try { [obj setValue:value forKey:key]; return YES; }
    @catch (__unused NSException *e) { return NO; }
}

static UIViewController *HBTopVC(void) {
    UIViewController *top = nil;
    for (UIWindow *w in [UIApplication sharedApplication].windows) {
        if (w.isKeyWindow && w.rootViewController) { top = w.rootViewController; break; }
    }
    if (!top) top = [UIApplication sharedApplication].windows.firstObject.rootViewController;
    while (top.presentedViewController) top = top.presentedViewController;
    return top;
}

static NSString *HBUsrFromVC(UIViewController *vc) {
    if (!vc) return nil;
    Class cls = NSClassFromString(@"BaseMsgContentViewController");
    BOOL isChat = (cls && [vc isKindOfClass:cls])
        || [vc respondsToSelector:NSSelectorFromString(@"getChatContact")]
        || [vc respondsToSelector:NSSelectorFromString(@"GetChatContact")];
    if (!isChat) return nil;
    for (NSString *selName in @[@"getChatContact", @"GetChatContact"]) {
        SEL s = NSSelectorFromString(selName);
        if (![vc respondsToSelector:s]) continue;
        IMP imp = [vc methodForSelector:s];
        id (*fn)(id, SEL) = (id (*)(id, SEL))imp;
        id c = fn(vc, s);
        for (NSString *k in @[@"m_nsUsrName", @"m_nsUserName"]) {
            id v = nil;
            @try { v = [c valueForKey:k]; } @catch (__unused NSException *e) { }
            if ([v isKindOfClass:[NSString class]] && [v length]) return v;
        }
    }
    for (NSString *k in @[@"m_oChatContact", @"m_chatContact"]) {
        id c = nil;
        @try { c = [vc valueForKey:k]; } @catch (__unused NSException *e) { }
        for (NSString *ck in @[@"m_nsUsrName", @"m_nsUserName"]) {
            id v = nil;
            @try { v = [c valueForKey:ck]; } @catch (__unused NSException *e) { }
            if ([v isKindOfClass:[NSString class]] && [v length]) return v;
        }
    }
    for (NSString *k in @[@"m_chatName", @"m_nsChatName", @"m_nsToUsr"]) {
        id v = nil;
        @try { v = [vc valueForKey:k]; } @catch (__unused NSException *e) { }
        if ([v isKindOfClass:[NSString class]] && [v length]) return v;
    }
    return nil;
}

static NSString *HBFindChatUsr(void) {
    Class cls = NSClassFromString(@"BaseMsgContentViewController");
    if (!cls) HBLog(@"抓群：找不到 BaseMsgContentViewController，改按聊天 VC 方法探测");
    // 面板是从聊天页 presented 出来的，presenting 链上的聊天 VC 才是“当前群”。
    UIViewController *top = HBTopVC();
    for (UIViewController *p = top; p; p = p.presentingViewController) {
        NSString *g = HBUsrFromVC(p);
        if (g.length) return g;
    }
    UIWindow *keyWin = nil;
    for (UIWindow *w in [UIApplication sharedApplication].windows) {
        if (w.isKeyWindow) { keyWin = w; break; }
    }
    if (!keyWin) keyWin = [UIApplication sharedApplication].windows.firstObject;
    if (!keyWin.rootViewController) return nil;

    NSMutableArray *queue = [NSMutableArray array];
    for (UIWindow *w in [UIApplication sharedApplication].windows) {
        if (w.rootViewController) [queue addObject:w.rootViewController];
    }
    if (!queue.count) [queue addObject:keyWin.rootViewController];
    NSInteger guard = 0;
    while (queue.count && guard++ < 800) {
        UIViewController *vc = queue.firstObject;
        [queue removeObjectAtIndex:0];
        NSString *g = HBUsrFromVC(vc);
        if (g.length) return g;
        for (UIViewController *c in vc.childViewControllers) [queue addObject:c];
        if ([vc isKindOfClass:[UINavigationController class]])
            for (UIViewController *c in ((UINavigationController *)vc).viewControllers) [queue addObject:c];
        if ([vc isKindOfClass:[UITabBarController class]])
            for (UIViewController *c in ((UITabBarController *)vc).viewControllers) [queue addObject:c];
        if (vc.presentedViewController) [queue addObject:vc.presentedViewController];
    }
    return nil;
}

static void HBPresent(UIViewController *vc) {
    dispatch_async(dispatch_get_main_queue(), ^{
        UIViewController *top = HBTopVC();
        if (!top || !vc) return;
        [top presentViewController:vc animated:YES completion:nil];
    });
}

@class HBWxRobotPanelController;

// 聊天页右上角常驻「机器人」入口：从当前群直接打开设置，保证此刻能抓到群 ID。
@interface HBOpenRobotTarget : NSObject
@property (nonatomic, weak) UIViewController *host;
@end

@implementation HBOpenRobotTarget
- (void)tap {
    Class cls = NSClassFromString(@"HBWxRobotPanelController");
    if (!cls) return;
    id panel = [[cls alloc] init];
    if ([panel isKindOfClass:[UIViewController class]]) HBPresent((UIViewController *)panel);
}
@end

static HBOpenRobotTarget *gHBRobotOpenTarget = nil;
static char kHBRobotFloatKey;

// 聊天页右上角入口。微信聊天页用的是自绘导航栏，navigationItem 上的按钮
// 在真机上不会显示，所以直接贴一个悬浮胶囊按钮到聊天页视图右上角。
static void HBInstallChatEntry(UIViewController *vc) {
    if (!vc || ![vc isKindOfClass:[UIViewController class]]) return;
    UIButton *old = objc_getAssociatedObject(vc, &kHBRobotFloatKey);
    if (old && old.superview) return;
    if (!gHBRobotOpenTarget) {
        gHBRobotOpenTarget = [[HBOpenRobotTarget alloc] init];
    }
    gHBRobotOpenTarget.host = vc;
    UIButton *btn = [UIButton buttonWithType:UIButtonTypeSystem];
    btn.translatesAutoresizingMaskIntoConstraints = NO;
    btn.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.94];
    btn.layer.cornerRadius = 14;
    btn.layer.borderWidth = 0.5;
    btn.layer.borderColor = [UIColor colorWithWhite:0.0 alpha:0.12].CGColor;
    btn.layer.shadowColor = [UIColor blackColor].CGColor;
    btn.layer.shadowOpacity = 0.10;
    btn.layer.shadowRadius = 4;
    btn.layer.shadowOffset = CGSizeMake(0, 1);
    [btn setTitle:@"机器人" forState:UIControlStateNormal];
    [btn setTitleColor:[UIColor colorWithRed:0.12 green:0.38 blue:0.92 alpha:1.0]
                forState:UIControlStateNormal];
    btn.titleLabel.font = [UIFont boldSystemFontOfSize:11];
    [btn addTarget:gHBRobotOpenTarget action:@selector(tap)
    forControlEvents:UIControlEventTouchUpInside];
    [vc.view addSubview:btn];
    // 右上角、给微信自己的“...”留出约 46pt，避免重叠。
    [NSLayoutConstraint activateConstraints:@[
        [btn.trailingAnchor constraintEqualToAnchor:vc.view.safeAreaLayoutGuide.trailingAnchor
                                            constant:-48],
        [btn.topAnchor constraintEqualToAnchor:vc.view.safeAreaLayoutGuide.topAnchor
                                       constant:4],
        [btn.widthAnchor constraintEqualToConstant:58],
        [btn.heightAnchor constraintEqualToConstant:28],
    ]];
    objc_setAssociatedObject(vc, &kHBRobotFloatKey, btn,
                             OBJC_ASSOCIATION_RETAIN_NONATOMIC);
}

static void HBToast(NSString *text) {
    dispatch_async(dispatch_get_main_queue(), ^{
        UIAlertController *a = [UIAlertController alertControllerWithTitle:@"微信推送机器人"
                                                                   message:text
                                                            preferredStyle:UIAlertControllerStyleAlert];
        [a addAction:[UIAlertAction actionWithTitle:@"好" style:UIAlertActionStyleDefault handler:nil]];
        HBPresent(a);
    });
}

#pragma mark - 微信发消息（沿用现有插件的 CMessageMgr 路径）

static id HBMessageMgr(void) {
    Class mgrCls = objc_getClass("CMessageMgr");
    if (!mgrCls) return nil;
    @try {
        Class msc = objc_getClass("MMServiceCenter");
        SEL dcSel = NSSelectorFromString(@"defaultCenter");
        SEL gsSel = NSSelectorFromString(@"getService:");
        if (msc && [msc respondsToSelector:dcSel]) {
            id center = ((id (*)(id, SEL))objc_msgSend)(msc, dcSel);
            if ([center respondsToSelector:gsSel]) {
                id svc = ((id (*)(id, SEL, id))objc_msgSend)(center, gsSel, mgrCls);
                if (svc) return svc;
            }
        }
        SEL siSel = NSSelectorFromString(@"sharedInstance");
        if ([mgrCls respondsToSelector:siSel]) return ((id (*)(id, SEL))objc_msgSend)(mgrCls, siSel);
        return [[mgrCls alloc] init];
    } @catch (__unused NSException *e) { return nil; }
}

static id HBWrap(unsigned int msgType) {
    Class cls = objc_getClass("CMessageWrap");
    if (!cls) return nil;
    for (NSString *selName in @[@"initWithMsgType:", @"initWithType:"]) {
        SEL sel = NSSelectorFromString(selName);
        if ([cls instancesRespondToSelector:sel]) {
            @try {
                id obj = ((id (*)(id, SEL, unsigned int))objc_msgSend)([cls alloc], sel, msgType);
                if (obj) return obj;
            } @catch (__unused NSException *e) { }
        }
    }
    return [[cls alloc] init];
}

static id HBService(NSString *className) {
    Class cls = objc_getClass([className UTF8String]);
    if (!cls) return nil;
    Class msc = objc_getClass("MMServiceCenter");
    SEL dcSel = NSSelectorFromString(@"defaultCenter");
    SEL gsSel = NSSelectorFromString(@"getService:");
    if (msc && [msc respondsToSelector:dcSel]) {
        @try {
            id center = ((id (*)(id, SEL))objc_msgSend)(msc, dcSel);
            if ([center respondsToSelector:gsSel]) {
                id svc = ((id (*)(id, SEL, id))objc_msgSend)(center, gsSel, cls);
                if (svc) return svc;
            }
        } @catch (__unused NSException *e) { }
    }
    return nil;
}

static id HBSelfContact(void) {
    id mgr = HBService(@"CContactMgr");
    if (!mgr) return nil;
    for (NSString *name in @[@"getSelfContact", @"GetSelfContact"]) {
        SEL sel = NSSelectorFromString(name);
        if ([mgr respondsToSelector:sel]) {
            @try {
                id v = ((id (*)(id, SEL))objc_msgSend)(mgr, sel);
                if (v) return v;
            } @catch (__unused NSException *e) { }
        }
    }
    return nil;
}

static NSString *HBSelfUsr(void) {
    id mgr = HBMessageMgr();
    if (mgr) {
        for (NSString *name in @[@"GetSelfUsrName", @"getSelfUsrName", @"selfUsrName"]) {
            SEL sel = NSSelectorFromString(name);
            if ([mgr respondsToSelector:sel]) {
                @try {
                    id v = ((id (*)(id, SEL))objc_msgSend)(mgr, sel);
                    if ([v isKindOfClass:[NSString class]] && [v length]) return v;
                } @catch (__unused NSException *e) { }
            }
        }
        // 有的微信版本只暴露属性，没有 GetSelfUsrName 方法。
        for (NSString *key in @[@"m_nsUsrName", @"m_nsUserName", @"m_nsSelfUsrName"]) {
            @try {
                id v = [mgr valueForKey:key];
                if ([v isKindOfClass:[NSString class]] && [v length]) return v;
            } @catch (__unused NSException *e) { }
        }
    }
    // 关键兜底：从自己的通讯录联系人拿 wxid，避免取到昵称或空值导致艾特判定失败。
    id contact = HBSelfContact();
    for (NSString *key in @[@"m_nsUsrName", @"m_nsUserName"]) {
        @try {
            id v = [contact valueForKey:key];
            if ([v isKindOfClass:[NSString class]] && [v length]) return v;
        } @catch (__unused NSException *e) { }
    }
    return nil;
}

static NSString *HBSelfNick(void) {
    id contact = HBSelfContact();
    for (NSString *key in @[@"m_nsNickName", @"m_nsDisplayName", @"m_nsRemark"]) {
        @try {
            id v = [contact valueForKey:key];
            if ([v isKindOfClass:[NSString class]] && [v length]) return v;
        } @catch (__unused NSException *e) { }
    }
    return nil;
}

// 0.5.13：机器人自身昵称/微信号只读一次并缓存，供日志与拉取队列上报后台使用。
// 必须在主线程调用（微信联系人服务非线程安全）；取不到就返回空，不影响收发。
static NSString *HBSelfNickCached(void) {
    static NSString *cache = nil;
    if (cache.length) return cache;
    @try {
        NSString *n = HBSelfNick();
        if (n.length) cache = n;
    } @catch (__unused NSException *e) { }
    return cache ?: @"";
}

static NSString *HBSelfUsrCached(void) {
    static NSString *cache = nil;
    if (cache.length) return cache;
    @try {
        NSString *u = HBSelfUsr();
        if (u.length) cache = u;
    } @catch (__unused NSException *e) { }
    return cache ?: @"";
}

static NSArray<NSString *> *HBSelfNames(void) {
    NSMutableArray *names = [NSMutableArray array];
    for (NSString *v in @[HBSelfUsr() ?: @"", HBSelfNick() ?: @"",
                          @"机器人", @"公寓管家", @"微信推送机器人"]) {
        if (v.length && ![names containsObject:v]) [names addObject:v];
    }
    return names;
}

// 按 wxid 取这个好友在本机微信里的备注/昵称。
// 注意：绑定指令里的 from 是“发绑定的那个微信好友”，不是机器人自己，
// 所以不能用 HBSelfNick，否则后台所有绑定记录都会变成机器人号的名字。
static NSString *HBFirstNonEmptyString(id object, NSArray<NSString *> *keys) {
    if (!object || !keys.count) return nil;
    for (NSString *key in keys) {
        @try {
            id value = [object valueForKey:key];
            if ([value isKindOfClass:[NSString class]]) {
                NSString *text = [(NSString *)value stringByTrimmingCharactersInSet:
                                   [NSCharacterSet whitespaceAndNewlineCharacterSet]];
                if (text.length) return text;
            }
        } @catch (__unused NSException *e) { }
    }
    return nil;
}

static NSString *HBContactDisplayName(id contact) {
    if (!contact) return nil;

    // 群成员可能不是好友，m_nsRemark/m_nsNickName 可能为空；微信自己的显示名方法
    // 和群昵称字段反而可能有值。全部用动态调用，旧版/新版缺字段时不会闪退。
    NSString *remark = HBFirstNonEmptyString(contact, @[
        @"m_nsRemark", @"m_nsGroupNickName", @"m_nsGroupDisplayName",
        @"m_nsDisplayName", @"m_nsNickName"
    ]);
    NSString *nick = HBFirstNonEmptyString(contact, @[@"m_nsNickName"]);

    if (!remark.length) {
        for (NSString *selName in @[@"getContactDisplayName",
                                    @"getChatRoomMemberDisplayName",
                                    @"getDisplayName"]) {
            SEL sel = NSSelectorFromString(selName);
            @try {
                if ([contact respondsToSelector:sel]) {
                    id value = ((id (*)(id, SEL))objc_msgSend)(contact, sel);
                    if ([value isKindOfClass:[NSString class]] && [(NSString *)value length]) {
                        remark = value;
                        break;
                    }
                }
            } @catch (__unused NSException *e) { }
        }
    }

    // 备注和昵称不一样时两个都留，后台一眼能对上人和微信名；一样就不重复拼。
    if (remark.length && nick.length && ![remark isEqualToString:nick] &&
        ![remark containsString:nick] && ![nick containsString:remark]) {
        return [NSString stringWithFormat:@"%@(%@)", remark, nick];
    }
    return remark.length ? remark : nick;
}

static NSString *HBContactName(NSString *wxid) {
    if (![wxid isKindOfClass:[NSString class]] || !wxid.length) return nil;
    @try {
        id mgr = HBService(@"CContactMgr");
        if (!mgr) return nil;
        id contact = nil;
        for (NSString *selName in @[@"getContactByUsrName:",
                                    @"getContactByUserName:",
                                    @"GetContactByUsrName:"]) {
            SEL sel = NSSelectorFromString(selName);
            if ([mgr respondsToSelector:sel]) {
                contact = ((id (*)(id, SEL, NSString *))objc_msgSend)(mgr, sel, wxid);
                if (contact) break;
            }
        }
        return HBContactDisplayName(contact);
    } @catch (__unused NSException *e) {
        return nil;
    }
}

// 群 ID 形如 45349751208@chatroom，设置页只展示 @ 前最后 6 位，方便和后台核对。
static NSString *HBGroupTail(NSString *groupID) {
    NSString *head = [[groupID componentsSeparatedByString:@"@"] firstObject] ?: @"";
    if (head.length > 6) head = [head substringFromIndex:head.length - 6];
    return head.length ? head : @"----";
}

// 下行发送连续失败的退避秒数：第 1 次 15 秒，第 2 次 1 分钟，之后 5 分钟。
// 微信在锁屏/后台被系统挂起时短重试只会空转刷日志，拉长间隔等它恢复更稳。
static NSTimeInterval HBSendBackoff(NSInteger fails) {
    // 0.5.13：秒数由服务端配置中心下发（backoffSec），后台一处就能改，不用重新出包。
    NSInteger idx = (fails <= 1) ? 0 : (fails == 2 ? 1 : 2);
    double preset[3] = {15, 60, 300};
    double v = preset[idx];
    @try {
        id cfg = nil;
#if HB_CLOUD_ON
        cfg = [HBDef() dictionaryForKey:kHBCloudCfg];
#endif
        if ([cfg isKindOfClass:[NSDictionary class]]) {
            id arr = [cfg valueForKey:@"backoffSec"];
            if ([arr isKindOfClass:[NSArray class]] && [(NSArray *)arr count] > (NSUInteger)idx) {
                double c = [[(NSArray *)arr objectAtIndex:idx] doubleValue];
                if (c >= 5 && c <= 3600) v = c;
            }
        }
    } @catch (__unused NSException *e) { }
    return v;
}

// 发送调用成功 ≠ 消息真的进了微信。
// 微信发出的消息 m_ui64MesSvrID 常常一直是 0，不能拿它当唯一标准；
// 改为：先等服务端 SvrID，再回查 CMessageMgr 本地会话里是否真的写入了这条消息。
static BOOL HBLocalMessageExists(id wrap, NSString *toUsr) {
    @try {
        NSNumber *local = [wrap valueForKey:@"m_uiMesLocalID"];
        if (![local isKindOfClass:[NSNumber class]] || local.unsignedIntValue == 0) return NO;
        id mgr = HBMessageMgr();
        SEL sel = NSSelectorFromString(@"GetMsg:LocalID:");
        if (!mgr || ![mgr respondsToSelector:sel]) return NO;
        id stored = ((id (*)(id, SEL, id, unsigned int))objc_msgSend)(
            mgr, sel, toUsr, local.unsignedIntValue);
        return stored != nil;
    } @catch (__unused NSException *e) { return NO; }
}

static BOOL HBWaitMessageAccepted(id wrap, NSString *toUsr, NSTimeInterval timeout) {
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:timeout];
    while ([deadline timeIntervalSinceNow] > 0) {
        @try {
            NSNumber *sid = [wrap valueForKey:@"m_ui64MesSvrID"];
            if ([sid isKindOfClass:[NSNumber class]] && sid.unsignedLongLongValue != 0) {
                HBLog(@"发送确认：拿到服务端 SvrID");
                return YES;
            }
        } @catch (__unused NSException *e) { }
        if (HBLocalMessageExists(wrap, toUsr)) {
            HBLog(@"发送确认：消息已写入本地会话 %@", toUsr);
            return YES;
        }
        usleep(120 * 1000);
    }
    if (HBLocalMessageExists(wrap, toUsr)) {
        HBLog(@"发送确认：消息已写入本地会话 %@", toUsr);
        return YES;
    }
    @try {
        NSNumber *status = [wrap valueForKey:@"m_uiStatus"];
        NSNumber *sid = [wrap valueForKey:@"m_ui64MesSvrID"];
        NSNumber *local = [wrap valueForKey:@"m_uiMesLocalID"];
        HBLog(@"发送未落库：status=%@ svrID=%@ localID=%@ to=%@，不回 ack，等微信回到前台后重试", status, sid, local, toUsr);
    } @catch (__unused NSException *e) { }
    // 只有真正拿到服务端回执，或消息确实写进了本地会话，才算发送成功。
    // 锁屏/后台时 AddMsg 可能返回但 localID=0，以前这里返回 YES 会把消息永久吞掉。
    return NO;
}

static BOOL HBSendTextWithAt(NSString *toUsr, NSString *text, NSString *atWxid) {
    if (toUsr.length == 0 || text.length == 0) return NO;
    // 群聊 @chatroom 走群发；普通 wxid 走好友私聊（绑定通知/个人数据推送）。
    if (!([toUsr hasSuffix:@"@chatroom"] || [toUsr hasPrefix:@"wxid_"] ||
          [toUsr rangeOfString:@"@"].location == NSNotFound)) {
        HBLog(@"拒绝发送：目标既不是群也不是微信好友（%@）", toUsr);
        return NO;
    }
    id wrap = HBWrap(1);
    if (!wrap) { HBLog(@"拿不到 CMessageWrap"); return NO; }

    NSString *displayText = text;
    BOOL groupAt = atWxid.length && [toUsr hasSuffix:@"@chatroom"] && [text hasPrefix:@"@"];
    if (groupAt) {
        // 微信手动 @ 后使用 U+2005 作为昵称分隔符；普通空格在部分版本不会把正文识别成 @ 段。
        NSRange firstSpace = [text rangeOfString:@" "];
        if (firstSpace.location != NSNotFound && firstSpace.location > 1 &&
            firstSpace.location <= 80) {
            NSMutableString *normalized = [text mutableCopy];
            [normalized replaceCharactersInRange:firstSpace withString:@"\u2005"];
            displayText = normalized;
        }
    }

    HBSet(wrap, @"m_uiMessageType", @(1));
    HBSet(wrap, @"m_nsContent", displayText);
    HBSet(wrap, @"m_nsToUsr", toUsr);
    HBSet(wrap, @"m_uiStatus", @(1));
    HBSet(wrap, @"m_uiCreateTime", @((unsigned int)[[NSDate date] timeIntervalSince1970]));
    NSString *me = HBSelfUsr();
    if (me.length) HBSet(wrap, @"m_nsFromUsr", me);
    if (groupAt) {
        // 正文里的 @昵称 负责显示；m_nsAtUserList 和 m_nsMsgSource 双通道写入，
        // 兼容不同微信版本读取群 @ 成员 wxid 的位置。
        HBSet(wrap, @"m_nsAtUserList", @[atWxid]);
        NSString *msgSource = [NSString stringWithFormat:
            @"<msgsource><atuserlist>%@</atuserlist></msgsource>", atWxid];
        HBSet(wrap, @"m_nsMsgSource", msgSource);
        HBLog(@"群@发送字段已写入 wxid=有 contentLen=%lu", (unsigned long)displayText.length);
    }

    id mgr = HBMessageMgr();
    if (!mgr) { HBLog(@"拿不到 CMessageMgr"); return NO; }

    NSArray *candidates = @[@"AsyncSendMsg:Scene:", @"AsyncSendMsg:", @"SendMsg:Scene:", @"AddMsg:MsgWrap:"];
    for (NSString *name in candidates) {
        SEL sel = NSSelectorFromString(name);
        if (![mgr respondsToSelector:sel]) continue;
        @try {
            if ([name isEqualToString:@"AsyncSendMsg:Scene:"] || [name isEqualToString:@"SendMsg:Scene:"])
                ((void (*)(id, SEL, id, int))objc_msgSend)(mgr, sel, wrap, 0);
            else if ([name isEqualToString:@"AddMsg:MsgWrap:"])
                ((void (*)(id, SEL, id, id))objc_msgSend)(mgr, sel, toUsr, wrap);
            else
                ((void (*)(id, SEL, id))objc_msgSend)(mgr, sel, wrap);
            HBLog(@"已调用发送 via %@ → %@，等待微信接收确认", name, toUsr);
            BOOL accepted = HBWaitMessageAccepted(wrap, toUsr, 4.0);
            HBLog(@"发送确认结果 %@ via %@ → %@", accepted ? @"成功" : @"失败/超时", name, toUsr);
            return accepted;
        } @catch (NSException *e) {
            HBLog(@"发送 %@ 异常：%@", name, e.reason);
        }
    }
    return NO;
}

static BOOL HBSendText(NSString *toUsr, NSString *text) {
    return HBSendTextWithAt(toUsr, text, nil);
}

// 微信单条文本太长会在客户端截断；按行切成多条发完，保证最后一段不丢。
static BOOL HBSendLongTextWithAt(NSString *toUsr, NSString *text, NSString *atWxid) {
    if (!toUsr.length || !text.length) return NO;
    const NSUInteger maxLen = 900;
    if (text.length <= maxLen) return HBSendTextWithAt(toUsr, text, atWxid);
    NSUInteger pos = 0, total = text.length;
    while (pos < total) {
        NSUInteger remain = total - pos;
        NSUInteger len = MIN(maxLen, remain);
        if (remain > maxLen) {
            NSRange search = NSMakeRange(pos, len);
            NSRange nl = [text rangeOfString:@"\n" options:NSBackwardsSearch range:search];
            if (nl.location != NSNotFound && nl.location > pos + 120)
                len = nl.location - pos + 1;
            unichar c = [text characterAtIndex:pos + len - 1];
            if (c >= 0xD800 && c <= 0xDBFF) len -= 1;
        }
        if (len == 0) break;
        NSString *chunk = [text substringWithRange:NSMakeRange(pos, len)];
        BOOL ok = (pos == 0 && atWxid.length)
            ? HBSendTextWithAt(toUsr, chunk, atWxid)
            : HBSendText(toUsr, chunk);
        if (!ok) return NO;
        pos += len;
        if (pos < total) usleep(700 * 1000);
    }
    return YES;
}

static BOOL HBSendLongText(NSString *toUsr, NSString *text) {
    return HBSendLongTextWithAt(toUsr, text, nil);
}

#pragma mark - 后台保活（静音音频 + background task 续期）

static NSData *HBSilenceWAV(void) {
    // 8kHz / 单声道 / 16bit / 1 秒静音
    const uint32_t sampleRate = 8000;
    const uint16_t channels = 1;
    const uint16_t bits = 16;
    const uint32_t dataSize = sampleRate * channels * (bits / 8);
    NSMutableData *d = [NSMutableData dataWithCapacity:44 + dataSize];
    void (^u32)(uint32_t) = ^(uint32_t v) { [d appendBytes:&v length:4]; };
    void (^u16)(uint16_t) = ^(uint16_t v) { [d appendBytes:&v length:2]; };
    [d appendBytes:"RIFF" length:4];
    u32(36 + dataSize);
    [d appendBytes:"WAVEfmt " length:8];
    u32(16); u16(1); u16(channels); u32(sampleRate);
    u32(sampleRate * channels * (bits / 8)); u16(channels * (bits / 8)); u16(bits);
    [d appendBytes:"data" length:4];
    u32(dataSize);
    [d appendData:[NSMutableData dataWithLength:dataSize]];
    return d;
}

// 埋点函数定义在保活类之后，这里先声明，供保活类内部调用。
static void HBTel(NSString *event, NSString *level, NSDictionary *ctx);
static void HBTelForce(NSString *event, NSDictionary *ctx);

@interface HBKeepAlive : NSObject
@property (nonatomic, strong) AVAudioPlayer *player;
@property (nonatomic, strong) NSTimer *timer;
@property (nonatomic, assign) UIBackgroundTaskIdentifier task;
@property (nonatomic, assign) BOOL observing;
// 0.5.15：上次记录的“静音音频是否在播”，只在翻转时上报，避免刷日志。
@property (nonatomic, assign) BOOL lastPlaying;
@end

@implementation HBKeepAlive

+ (instancetype)shared {
    static HBKeepAlive *k = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ k = [[HBKeepAlive alloc] init]; });
    return k;
}

- (void)start {
    if (!HBBool(kKeepAlive, YES)) return;
    dispatch_async(dispatch_get_main_queue(), ^{
        if (!self.observing) {
            self.observing = YES;
            [NSNotificationCenter.defaultCenter addObserver:self
                selector:@selector(onAudioInterruption:)
                name:AVAudioSessionInterruptionNotification object:nil];
        }
        if (!self.player) {
            NSError *err = nil;
            AVAudioSession *s = [AVAudioSession sharedInstance];
            [s setCategory:AVAudioSessionCategoryPlayback
                   withOptions:AVAudioSessionCategoryOptionMixWithOthers error:nil];
            [s setActive:YES error:nil];
            self.player = [[AVAudioPlayer alloc] initWithData:HBSilenceWAV() error:&err];
            if (err) HBLog(@"静音音频初始化失败：%@", err.localizedDescription);
            self.player.numberOfLoops = -1;
            self.player.volume = 0.02;
            [self.player prepareToPlay];
        }
        if (!self.player.isPlaying) [self.player play];
        [self renew];
        if (!self.timer || !self.timer.isValid) {
            self.timer = [NSTimer scheduledTimerWithTimeInterval:10.0 repeats:YES block:^(NSTimer *t) {
                [self renew];
            }];
        }
        HBLog(@"后台保活已启动");
    });
}

- (void)renew {
    dispatch_async(dispatch_get_main_queue(), ^{
        // 锁屏、来电、其他 App 抢音频后，audio session 会被系统停掉；
        // 光调 player play 不够，必须重新激活 session，否则后台静默播放会断。
        NSError *actErr = nil;
        [[AVAudioSession sharedInstance] setActive:YES error:&actErr];
        if (actErr) HBTel(@"ka_session_fail", @"warn", @{@"code": @(actErr.code)});
        if (self.task != UIBackgroundTaskInvalid) {
            [[UIApplication sharedApplication] endBackgroundTask:self.task];
            self.task = UIBackgroundTaskInvalid;
        }
        self.task = [[UIApplication sharedApplication]
                     beginBackgroundTaskWithName:@"HBWxRobotKeepAlive"
                     expirationHandler:^{
            HBTel(@"bg_expire", @"warn", nil);
            if (self.task != UIBackgroundTaskInvalid) {
                [[UIApplication sharedApplication] endBackgroundTask:self.task];
                self.task = UIBackgroundTaskInvalid;
            }
        }];
        BOOL wasPlaying = self.lastPlaying;
        BOOL playOk = YES;
        if (!self.player.isPlaying) playOk = [self.player play];
        BOOL nowPlaying = self.player.isPlaying;
        if (nowPlaying != wasPlaying) {
            self.lastPlaying = nowPlaying;
            HBTelForce(@"ka_state", @{@"playing": @(nowPlaying ? 1 : 0)});
        } else if (!playOk) {
            HBTel(@"ka_play_fail", @"warn", nil);
        }
    });
}

- (void)onAudioInterruption:(NSNotification *)n {
    NSNumber *type = n.userInfo[AVAudioSessionInterruptionTypeKey];
    if (type.unsignedIntegerValue != AVAudioSessionInterruptionTypeEnded) return;
    HBLog(@"后台保活：音频中断结束，重新激活");
    [[AVAudioSession sharedInstance] setActive:YES error:nil];
    if (!self.player.isPlaying) [self.player play];
    [self renew];
}

- (void)stop {
    dispatch_async(dispatch_get_main_queue(), ^{
        [self.timer invalidate];
        self.timer = nil;
        [self.player stop];
        if (self.task != UIBackgroundTaskInvalid) {
            [[UIApplication sharedApplication] endBackgroundTask:self.task];
            self.task = UIBackgroundTaskInvalid;
        }
        [[AVAudioSession sharedInstance] setActive:NO error:nil];
        if (self.observing) {
            self.observing = NO;
            [NSNotificationCenter.defaultCenter removeObserver:self
                name:AVAudioSessionInterruptionNotification object:nil];
        }
        HBLog(@"后台保活已停止");
    });
}
@end

// 不引 SystemConfiguration：只看本机已 UP 的接口名，区分 Wi-Fi / 蜂窝 / 其他。
// 这里不记录 IP、SSID 等身份信息，只保留网络大类，用于判断是不是切网/蜂窝断流。
static NSString *HBNetworkType(void) {
    struct ifaddrs *list = NULL;
    if (getifaddrs(&list) != 0) return @"unknown";
    BOOL wifi = NO, cellular = NO, other = NO;
    for (struct ifaddrs *item = list; item != NULL; item = item->ifa_next) {
        if (!item->ifa_addr || !(item->ifa_flags & IFF_UP) || (item->ifa_flags & IFF_LOOPBACK)) continue;
        NSString *name = [NSString stringWithUTF8String:item->ifa_name ?: ""];
        if (!name.length) continue;
        if ([name hasPrefix:@"pdp_ip"]) cellular = YES;
        else if ([name isEqualToString:@"en0"] || [name hasPrefix:@"en"]) wifi = YES;
        else if ([name hasPrefix:@"utun"] || [name hasPrefix:@"ipsec"] || [name hasPrefix:@"ppp"]) other = YES;
    }
    freeifaddrs(list);
    if (cellular) return @"cell";
    if (wifi) return @"wifi";
    if (other) return @"vpn";
    return @"other";
}

static NSInteger HBDateDiffMs(NSDate *start, NSDate *end) {
    if (![start isKindOfClass:[NSDate class]] || ![end isKindOfClass:[NSDate class]]) return -1;
    return (NSInteger)MAX(0, [end timeIntervalSinceDate:start] * 1000.0);
}

// 上报自身上下文：后台剩余时间、保活音乐是否真的在播、距上次拉取成功多久。
static NSDictionary *HBTelCtx(void) {
    NSMutableDictionary *d = [NSMutableDictionary dictionary];
    @try { d[@"net"] = HBNetworkType(); } @catch (__unused NSException *e) {}
    @try { d[@"state"] = HBAppStateText(); } @catch (__unused NSException *e) {}
    @try {
        NSTimeInterval rem = [[UIApplication sharedApplication] backgroundTimeRemaining];
        if (rem > 0 && rem < 1e9) d[@"bgRemain"] = @((NSInteger)rem);
    } @catch (__unused NSException *e) {}
    @try { d[@"kaPlaying"] = @([HBKeepAlive shared].player.isPlaying ? 1 : 0); }
    @catch (__unused NSException *e) {}
    @try { d[@"protected"] = @([[UIApplication sharedApplication] isProtectedDataAvailable] ? 1 : 0); }
    @catch (__unused NSException *e) {}
    return d;
}

// 常规事件（info）只发给后台登记过的调试设备；warn/error 一律上报，保证异常不丢。
static void HBTel(NSString *event, NSString *level, NSDictionary *ctx) {
    @try {
        BOOL anomaly = ![level isEqualToString:@"info"] && ![level isEqualToString:@"debug"];
        if (!anomaly && ![[HBCloud shared] debugForDevice]) return;
        NSMutableDictionary *d = [NSMutableDictionary dictionaryWithDictionary:HBTelCtx()];
        if ([ctx isKindOfClass:[NSDictionary class]]) [d addEntriesFromDictionary:ctx];
        [[HBCloud shared] logTelemetry:event ctx:d level:level];
    } @catch (__unused NSException *e) {}
}

// 前后台切换、保活状态翻转这类关键节点，少数几条始终上报，不受调试开关限制。
static void HBTelForce(NSString *event, NSDictionary *ctx) {
    @try {
        NSMutableDictionary *d = [NSMutableDictionary dictionaryWithDictionary:HBTelCtx()];
        if ([ctx isKindOfClass:[NSDictionary class]]) [d addEntriesFromDictionary:ctx];
        [[HBCloud shared] logTelemetry:event ctx:d level:@"info"];
    } @catch (__unused NSException *e) {}
}

#pragma mark - 系统级锁屏探针（0.5.16）

// 越狱/音频保活场景下，App 可能不进后台，UIApplication 状态无法代表锁屏。
// 这里直接听 SpringBoard 的 Darwin 锁屏广播 + 失去焦点 + 数据保护不可用，
// 三类信号互相印证；全部只上报事件，不做任何拉起/杀进程动作。
static void HBDarwinLockCallback(CFNotificationCenterRef center, void *observer,
                                 CFNotificationName name, const void *object,
                                 CFDictionaryRef userInfo) {
    @autoreleasepool {
        @try {
            NSString *n = (__bridge NSString *)name;
            HBTelForce(@"sys_lock", @{@"darwin": n.length ? n : @"unknown"});
        } @catch (__unused NSException *e) {}
    }
}

static void HBLockMonitorStart(void) {
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        @try {
            NSNotificationCenter *nc = [NSNotificationCenter defaultCenter];
            [nc addObserverForName:UIApplicationWillResignActiveNotification object:nil
                             queue:[NSOperationQueue mainQueue]
                        usingBlock:^(__unused NSNotification *n) {
                HBTelForce(@"app_resign", nil);
            }];
            [nc addObserverForName:UIApplicationProtectedDataWillBecomeUnavailable
                            object:nil queue:[NSOperationQueue mainQueue]
                        usingBlock:^(__unused NSNotification *n) {
                HBTelForce(@"protected_lock", nil);
            }];
            [nc addObserverForName:UIApplicationProtectedDataDidBecomeAvailable
                            object:nil queue:[NSOperationQueue mainQueue]
                        usingBlock:^(__unused NSNotification *n) {
                HBTelForce(@"protected_unlock", nil);
            }];

            CFNotificationCenterRef dc = CFNotificationCenterGetDarwinNotifyCenter();
            if (dc) {
                CFNotificationCenterAddObserver(dc, NULL, HBDarwinLockCallback,
                    CFSTR("com.apple.springboard.lockstate"), NULL,
                    CFNotificationSuspensionBehaviorDeliverImmediately);
                CFNotificationCenterAddObserver(dc, NULL, HBDarwinLockCallback,
                    CFSTR("com.apple.springboard.lockcomplete"), NULL,
                    CFNotificationSuspensionBehaviorDeliverImmediately);
                CFNotificationCenterAddObserver(dc, NULL, HBDarwinLockCallback,
                    CFSTR("com.apple.springboard.unlock"), NULL,
                    CFNotificationSuspensionBehaviorDeliverImmediately);
            }
            HBTelForce(@"lock_monitor_on", nil);
        } @catch (__unused NSException *e) {}
    });
}

#pragma mark - 轮询核心

// 0.5.19：pull 快速失败/退避参数全部允许由云端 network 块覆盖；未下发时使用保守默认。
// 这里只读取配置，不把服务器地址、令牌等敏感字段带入日志。
static NSInteger HBPullCfgInt(NSString *key, NSInteger def, NSInteger lo, NSInteger hi) {
    NSInteger v = def;
    @try {
        v = [[HBCloud shared] intPath:[@"network." stringByAppendingString:key] def:def];
    } @catch (__unused NSException *e) { v = def; }
    return MAX(lo, MIN(hi, v));
}

static BOOL HBPullCfgBool(NSString *key, BOOL def) {
    @try {
        id v = [[HBCloud shared] cfgPath:[@"network." stringByAppendingString:key]];
        if ([v isKindOfClass:[NSNumber class]]) return [v boolValue];
        if ([v isKindOfClass:[NSString class]]) return [(NSString *)v boolValue];
    } @catch (__unused NSException *e) {}
    return def;
}

static NSTimeInterval HBPullBackoffDelay(NSInteger failCount) {
    NSArray *preset = @[@1, @2, @5, @10];
    NSUInteger idx = (NSUInteger)MAX(0, MIN((NSInteger)preset.count - 1, failCount - 1));
    double v = [preset[idx] doubleValue];
    @try {
        id arr = [[HBCloud shared] cfgPath:@"network.pullBackoffSec"];
        if ([arr isKindOfClass:[NSArray class]] && [(NSArray *)arr count]) {
            id item = [(NSArray *)arr objectAtIndex:MIN(idx, [(NSArray *)arr count] - 1)];
            if ([item isKindOfClass:[NSNumber class]]) {
                double c = [(NSNumber *)item doubleValue];
                if (c >= 1 && c <= 120) v = c;
            }
        }
    } @catch (__unused NSException *e) {}
    return v;
}

static void HBFetchToken(NSString *base, NSString *code, void (^done)(NSString *token, NSString *error));
static void HBBindHTTP(NSString *method, NSString *path, NSDictionary *body,
                       void (^done)(NSDictionary *obj, NSString *error));

@interface HBWxRobotCore : NSObject <NSURLSessionTaskDelegate>
@property (nonatomic, strong) NSURLSession *session;
@property (nonatomic, strong) NSTimer *pollTimer;
@property (nonatomic, strong) NSTimer *watchdog;
@property (nonatomic, assign) BOOL polling;
// 0.5.18：记录在飞 pull 请求。iOS 偶发不触发 10/20 秒超时回调时，看门狗显式 cancel，
// 避免一个死掉的请求把 polling 永久占住，后续 3 秒轮询全部被入口拦截。
@property (nonatomic, strong) NSURLSessionDataTask *pullTask;
@property (nonatomic, assign) NSTimeInterval pullStartedRef;
@property (nonatomic, assign) NSInteger pullGeneration;
@property (nonatomic, copy) NSString *lastNetType;
// 0.5.19：pull 传输失败退避、系统网络变化监听和连续失败告警节流。
@property (nonatomic, assign) NSInteger pullFailCount;
@property (nonatomic, assign) NSTimeInterval pullRetryNotBefore;
@property (nonatomic, assign) NSTimeInterval lastPullOutageAt;
@property (nonatomic, assign) NSTimeInterval lastNetKickAt;
@property (nonatomic, assign) BOOL pollImmediately;
@property (nonatomic, strong) nw_path_monitor_t pathMonitor;
@property (nonatomic, assign) BOOL pathHasUpdate;
@property (nonatomic, assign) BOOL pathSatisfied;
@property (nonatomic, assign) BOOL pathExpensive;
// 0.5.15：上次拉取成功时刻 / 心跳计数，用于上报“多久没成功过”和锁屏存活曲线。
@property (nonatomic, assign) NSTimeInterval lastPollOkAt;
@property (nonatomic, assign) NSInteger hbTicks;
@property (nonatomic, assign) BOOL consuming;
@property (nonatomic, assign) BOOL enrolling;
@property (nonatomic, assign) NSTimeInterval lastEnrollAt;
@property (nonatomic, assign) BOOL started;
@property (nonatomic, assign) NSInteger lastId;
@property (nonatomic, strong) NSString *serverInfo;
@property (nonatomic, strong) NSMutableSet *sentIDs;
@property (nonatomic, strong) NSMutableSet *pendingAcks;
@property (nonatomic, strong) NSMutableDictionary<NSNumber *, NSNumber *> *sendFails;
@property (nonatomic, assign) BOOL ackInFlight;
@property (nonatomic, strong) NSString *lastError;
@property (nonatomic, assign) NSTimeInterval retryNotBefore;
@end

@implementation HBWxRobotCore

+ (instancetype)shared {
    static HBWxRobotCore *c = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ c = [[HBWxRobotCore alloc] init]; });
    return c;
}

- (instancetype)init {
    self = [super init];
    if (self) {
        NSURLSessionConfiguration *cfg = [NSURLSessionConfiguration defaultSessionConfiguration];
        cfg.timeoutIntervalForRequest = HBPullCfgInt(@"timeoutSec", 12, 5, 30);
        cfg.timeoutIntervalForResource = HBPullCfgInt(@"resourceTimeoutSec", 25, 10, 90);
        _session = [NSURLSession sessionWithConfiguration:cfg delegate:self delegateQueue:nil];
        _lastId = [[HBDef() objectForKey:kLastID] integerValue];
        NSArray *saved = [HBDef() arrayForKey:kSentIDs];
        _sentIDs = [NSMutableSet setWithCapacity:200];
        for (id v in saved) [_sentIDs addObject:v];
        NSArray *savedAcks = [HBDef() arrayForKey:kPendingAcks];
        _pendingAcks = [NSMutableSet setWithCapacity:200];
        for (id v in savedAcks) {
            if ([v isKindOfClass:[NSNumber class]]) [_pendingAcks addObject:v];
        }
        _sendFails = [NSMutableDictionary dictionary];
        _lastNetType = HBNetworkType();
    }
    return self;
}

- (BOOL)enabled { return [[HBDef() objectForKey:kEnabled] boolValue]; }

- (void)start {
    if (self.started) {
        [self refreshRuntime];
        return;
    }
    self.started = YES;
    [NSNotificationCenter.defaultCenter addObserver:self selector:@selector(onBackground:)
                                               name:UIApplicationDidEnterBackgroundNotification object:nil];
    [NSNotificationCenter.defaultCenter addObserver:self selector:@selector(onForeground:)
                                               name:UIApplicationWillEnterForegroundNotification object:nil];
    [NSNotificationCenter.defaultCenter addObserver:self selector:@selector(onForeground:)
                                               name:UIApplicationDidBecomeActiveNotification object:nil];
    dispatch_async(dispatch_get_main_queue(), ^{
        if (!self.pollTimer) {
            self.pollTimer = [NSTimer scheduledTimerWithTimeInterval:3.0 repeats:YES block:^(NSTimer *t) {
                [self poll];
            }];
        }
        if (!self.watchdog) {
            self.watchdog = [NSTimer scheduledTimerWithTimeInterval:30.0 repeats:YES block:^(NSTimer *t) {
                [self watchdogTick];
            }];
        }
        // 0.5.13：先在主线程把自身昵称/微信号读进缓存，之后任何线程只读缓存，不碰微信服务。
        (void)HBSelfNickCached();
        (void)HBSelfUsrCached();
        // 云端配置/日志上报在微信启动完成后才起（主线程 NSTimer），加载期不跑。
        [[HBCloud shared] start];
        HBLockMonitorStart();
        [self startNetworkMonitor];
        [self refreshRuntime];
        HBLog(@"机器人核心启动，enabled=%d lastId=%ld", (int)[self enabled], (long)self.lastId);
    });
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        [self poll];
        HBRechargeFlush();
        HBRechargeHeartbeat();
    });
}

- (void)refreshRuntime {
    BOOL on = [self enabled];
    if (on && HBBool(kKeepAlive, YES)) [HBKeepAlive.shared start];
    else [HBKeepAlive.shared stop];
    if (on) [self poll];
}

- (void)onBackground:(NSNotification *)n {
    if ([self enabled] && HBBool(kKeepAlive, YES)) [HBKeepAlive.shared start];
    NSTimeInterval requestAge = self.pullStartedRef > 0
        ? [NSDate timeIntervalSinceReferenceDate] - self.pullStartedRef : 0;
    HBTelForce(@"app_bg", @{@"polling": @(self.polling ? 1 : 0),
                            @"pullAgeMs": @((NSInteger)(requestAge * 1000))});
}
- (void)onForeground:(NSNotification *)n {
    if ([self enabled] && HBBool(kKeepAlive, YES)) [HBKeepAlive.shared start];
    NSTimeInterval requestAge = self.pullStartedRef > 0
        ? [NSDate timeIntervalSinceReferenceDate] - self.pullStartedRef : 0;
    HBTelForce(@"app_fg", @{@"polling": @(self.polling ? 1 : 0),
                            @"pullAgeMs": @((NSInteger)(requestAge * 1000)),
                            @"lastOkAge": @(self.lastPollOkAt > 0
                                ? (NSInteger)([NSDate timeIntervalSinceReferenceDate] - self.lastPollOkAt) : -1)});
    // 回到前台先清掉 pull 网络退避；若旧请求超过云端阈值仍未收口，作废旧连接再立刻补拉。
    // 注意：发送退避 retryNotBefore 不清，避免微信发送尚未恢复时盲目重发群消息。
    NSTimeInterval fgCancelSec = HBPullCfgInt(@"foregroundCancelSec", 12, 6, 60);
    if (self.polling && requestAge >= fgCancelSec && self.pullTask) {
        [self abandonCurrentPullForEvent:@"poll_foreground_cancel"
                                     age:requestAge
                                   extra:@{@"thresholdMs": @((NSInteger)(fgCancelSec * 1000))}
                           scheduleRetry:NO];
    }
    self.retryNotBefore = 0;
    self.pullRetryNotBefore = 0;
    self.pollImmediately = YES;
    [self poll];
    HBRechargeFlush();
    HBRechargeHeartbeat();
}

- (void)watchdogTick {
    if (!HBBool(kWatchdog, YES)) return;

    NSString *net = HBNetworkType();
    if (self.lastNetType.length && ![net isEqualToString:self.lastNetType]) {
        HBTelForce(@"net_change", @{@"from": self.lastNetType ?: @"unknown", @"to": net});
    }
    self.lastNetType = net;

    NSDate *last = [HBDef() objectForKey:kLastPoll];
    NSTimeInterval age = last ? -[last timeIntervalSinceNow] : 99999;
    NSTimeInterval requestAge = self.pullStartedRef > 0
        ? [NSDate timeIntervalSinceReferenceDate] - self.pullStartedRef : 0;
    NSTimeInterval forceCancelSec = HBPullCfgInt(@"forceCancelSec", 18, 8, 90);
    if ([self enabled] && self.polling && self.pullTask && requestAge >= forceCancelSec) {
        [self abandonCurrentPullForEvent:@"poll_force_cancel"
                                     age:requestAge
                                   extra:@{
            @"thresholdMs": @((NSInteger)(forceCancelSec * 1000)),
            @"pollAge": @((NSInteger)age),
            @"since": @((NSInteger)self.lastId)
        } scheduleRetry:YES];
    } else if ([self enabled] && age > 120) {
        HBLog(@"看门狗：轮询超过 %.0f 秒没动，重启轮询", age);
        HBTelForce(@"poll_watchdog_kick", @{@"pollAge": @((NSInteger)age),
                                            @"polling": @(self.polling ? 1 : 0)});
        [self poll];
    }
    self.hbTicks += 1;
    if (self.hbTicks % 10 == 0) {
        NSDictionary *last = [HBDef() objectForKey:kLastPoll];
        NSTimeInterval pollAge = last ? -[(NSDate *)last timeIntervalSinceNow] : -1;
        HBTelForce(@"hb", @{@"pollAge": @((NSInteger)pollAge),
                            @"lastOkAge": @(self.lastPollOkAt > 0
                                            ? (NSInteger)([NSDate timeIntervalSinceReferenceDate] - self.lastPollOkAt) : -1),
                            @"retry": @((NSInteger)(self.retryNotBefore > 0
                                                    ? MAX(0.0, self.retryNotBefore - [[NSDate date] timeIntervalSince1970]) : 0.0))});
    }
    [HBKeepAlive.shared renew];
    [self flushAcks];
    HBRechargeFlush();
    HBRechargeHeartbeat();
}

- (void)saveSentIDs {
    NSMutableArray *arr = [NSMutableArray array];
    for (id v in self.sentIDs) [arr addObject:v];
    if (arr.count > 300) {
        NSArray *sorted = [arr sortedArrayUsingComparator:^NSComparisonResult(id a, id b) {
            return [a compare:b];
        }];
        arr = [[sorted subarrayWithRange:NSMakeRange(sorted.count - 300, 300)] mutableCopy];
    }
    [HBDef() setObject:arr forKey:kSentIDs];
    [HBDef() synchronize];
}

// 调用方需已持有 @synchronized(self)。
- (void)savePendingAcksLocked {
    NSMutableArray *arr = [[self.pendingAcks allObjects] mutableCopy];
    if (arr.count > 1000) {
        NSArray *sorted = [arr sortedArrayUsingComparator:^NSComparisonResult(id a, id b) {
            return [a compare:b];
        }];
        arr = [[sorted subarrayWithRange:NSMakeRange(sorted.count - 1000, 1000)] mutableCopy];
        self.pendingAcks = [NSMutableSet setWithArray:arr];
    }
    [HBDef() setObject:[self.pendingAcks allObjects] forKey:kPendingAcks];
    [HBDef() synchronize];
}

- (void)fail:(NSString *)reason {
    self.lastError = reason ?: @"";
    HBSetStr(kLastError, self.lastError);
    HBLog(@"%@", reason);
}

// 把单条发送失败的原因回传服务器：服务端累计 3 次就终结这条并转企微备选，
// 不再让一条坏消息在队列里挂满 15 分钟，也不再堵住后面的消息。
- (void)reportFail:(NSInteger)ident reason:(NSString *)reason {
    NSString *base = HBStr(kBaseURL);
    NSString *token = HBStr(kToken);
    if (!base.length || !token.length || ident <= 0) return;
    if ([base hasSuffix:@"/"]) base = [base substringToIndex:base.length - 1];
    NSString *why = reason.length ? reason : @"send_failed";
    if (why.length > 40) why = [why substringToIndex:40];
    NSURL *url = [NSURL URLWithString:[base stringByAppendingString:@"/api/robot/ack"]];
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:url];
    req.HTTPMethod = @"POST";
    req.timeoutInterval = 10;
    [req setValue:@"application/json" forHTTPHeaderField:@"Content-Type"];
    [req setValue:[@"Bearer " stringByAppendingString:token] forHTTPHeaderField:@"Authorization"];
    req.HTTPBody = [NSJSONSerialization dataWithJSONObject:@{
        @"ids": @[],
        @"fails": @[@{@"id": @(ident), @"reason": why}]
    } options:0 error:nil];
    [[self.session dataTaskWithRequest:req
             completionHandler:^(NSData *d, NSURLResponse *r, NSError *e) {}] resume];
}

- (void)recoverTokenIfPossible {
    if (self.enrolling) return;
    NSTimeInterval now = [[NSDate date] timeIntervalSince1970];
    if (now - self.lastEnrollAt < 60) return;
    self.lastEnrollAt = now;
    NSString *base = HBStr(kBaseURL);
    NSString *code = HBStr(kCode);
    // 只读码位数由服务器决定，不再在插件里写死 4 位；只要非空就尝试换发，
    // 码错误时服务器会明确返回失败。
    if (!code.length) {
        [self fail:@"未填写接入码，请在设置里填写后重试"];
        return;
    }
    self.enrolling = YES;
    __weak typeof(self) weakSelf = self;
    HBFetchToken(base, code, ^(NSString *token, NSString *error) {
        typeof(self) self2 = weakSelf;
        if (!self2) return;
        self2.enrolling = NO;
        if (!token.length) {
            [self2 fail:error ?: @"令牌已失效，重新获取失败"];
            return;
        }
        HBSetStr(kToken, token);
        [self2 fail:@""];
        HBLog(@"令牌失效，已用只读码自动换新令牌");
        [self2 poll];
    });
}

#pragma mark - NSURLSession 网络阶段指标（0.5.18）

- (void)URLSession:(NSURLSession *)session task:(NSURLSessionTask *)task
didFinishCollectingMetrics:(NSURLSessionTaskMetrics *)metrics {
    @try {
        NSString *path = task.originalRequest.URL.path ?: @"";
        if (![path containsString:@"/api/robot/pull"]) return;
        NSURLSessionTaskTransactionMetrics *m = metrics.transactionMetrics.lastObject;
        if (!m) return;
        NSMutableDictionary *ctx = [NSMutableDictionary dictionaryWithDictionary:@{
            @"taskId": @(task.taskIdentifier),
            @"count": @(metrics.transactionMetrics.count),
            @"totalMs": @(HBDateDiffMs(m.fetchStartDate, m.responseEndDate)),
            @"dnsMs": @(HBDateDiffMs(m.domainLookupStartDate, m.domainLookupEndDate)),
            @"connectMs": @(HBDateDiffMs(m.connectStartDate, m.connectEndDate)),
            @"tlsMs": @(HBDateDiffMs(m.secureConnectionStartDate, m.secureConnectionEndDate)),
            @"reqMs": @(HBDateDiffMs(m.requestStartDate, m.requestEndDate)),
            @"waitMs": @(HBDateDiffMs(m.requestEndDate, m.responseStartDate)),
            @"respMs": @(HBDateDiffMs(m.responseStartDate, m.responseEndDate)),
            @"reused": @(m.reusedConnection ? 1 : 0)
        }];
        if ([task.response isKindOfClass:[NSHTTPURLResponse class]]) {
            ctx[@"httpcode"] = @(((NSHTTPURLResponse *)task.response).statusCode);
        }
        if (task.error) {
            ctx[@"errcode"] = @(task.error.code);
            ctx[@"domain"] = task.error.domain ?: @"";
        }
        BOOL slow = [ctx[@"totalMs"] integerValue] >= 10000 || task.error != nil;
        HBTel(slow ? @"poll_net_metrics_warn" : @"poll_net_metrics",
              slow ? @"warn" : @"debug", ctx);
    } @catch (__unused NSException *e) {}
}

#pragma mark - pull 网络快速恢复（0.5.19）

- (void)startNetworkMonitor {
    if (self.pathMonitor || !HBPullCfgBool(@"networkChangeKick", YES)) return;
    @try {
        nw_path_monitor_t monitor = nw_path_monitor_create();
        if (!monitor) return;
        self.pathMonitor = monitor;
        nw_path_monitor_set_queue(monitor, dispatch_get_main_queue());
        __weak typeof(self) weakSelf = self;
        nw_path_monitor_set_update_handler(monitor, ^(nw_path_t path) {
            BOOL satisfied = (nw_path_get_status(path) == nw_path_status_satisfied);
            BOOL expensive = nw_path_is_expensive(path);
            [weakSelf handlePathSatisfied:satisfied expensive:expensive];
        });
        nw_path_monitor_start(monitor);
    } @catch (__unused NSException *e) {}
}

- (void)handlePathSatisfied:(BOOL)satisfied expensive:(BOOL)expensive {
    if (!self.pathHasUpdate) {
        self.pathHasUpdate = YES;
        self.pathSatisfied = satisfied;
        self.pathExpensive = expensive;
        return;
    }
    BOOL recovered = satisfied && !self.pathSatisfied;
    BOOL switched = satisfied && self.pathSatisfied && expensive != self.pathExpensive;
    self.pathSatisfied = satisfied;
    self.pathExpensive = expensive;
    if (![self enabled]) return;
    if (recovered || switched) {
        [self networkKickNow:recovered ? @"path_recover" : @"path_switch"
                   expensive:expensive];
    }
}

- (void)networkKickNow:(NSString *)reason expensive:(BOOL)expensive {
    NSTimeInterval now = [NSDate timeIntervalSinceReferenceDate];
    if (now - self.lastNetKickAt < 1.0) return;
    self.lastNetKickAt = now;

    NSTimeInterval requestAge = self.pullStartedRef > 0 ? now - self.pullStartedRef : 0;
    HBTelForce(@"poll_net_kick", @{
        @"reason": reason ?: @"change",
        @"expensive": @(expensive ? 1 : 0),
        @"polling": @(self.polling ? 1 : 0),
        @"ageMs": @((NSInteger)(requestAge * 1000)),
        @"failCount": @(self.pullFailCount)
    });

    self.pullRetryNotBefore = 0;
    // 切网/恢复时旧连接大概率绑定在失效接口上；请求已发出超过 1 秒就作废，立即走新网络。
    if (self.polling && self.pullTask && requestAge >= 1.0) {
        [self abandonCurrentPullForEvent:@"poll_network_cancel"
                                     age:requestAge
                                   extra:@{@"reason": reason ?: @"change"}
                           scheduleRetry:NO];
    }
    self.pollImmediately = YES;
    [self poll];
}

- (NSTimeInterval)notePullFailureWithCode:(NSInteger)code
                                   domain:(NSString *)domain
                                   costMs:(NSInteger)costMs {
    self.pullFailCount += 1;
    NSTimeInterval delay = HBPullBackoffDelay(self.pullFailCount);
    NSTimeInterval now = [[NSDate date] timeIntervalSince1970];
    self.pullRetryNotBefore = now + delay;

    NSInteger threshold = HBPullCfgInt(@"outageFailCount", 5, 2, 30);
    NSTimeInterval alertGap = HBPullCfgInt(@"outageAlertSec", 300, 60, 3600);
    if (self.pullFailCount >= threshold &&
        now - self.lastPullOutageAt >= alertGap) {
        self.lastPullOutageAt = now;
        HBTelForce(@"poll_outage", @{
            @"failCount": @(self.pullFailCount),
            @"backoffMs": @((NSInteger)(delay * 1000)),
            @"costMs": @(costMs),
            @"errcode": @(code),
            @"domain": domain.length ? domain : @"",
            @"net": HBNetworkType()
        });
    }
    return delay;
}

- (void)notePullSuccess {
    self.pullFailCount = 0;
    self.pullRetryNotBefore = 0;
}

- (void)abandonCurrentPullForEvent:(NSString *)event
                               age:(NSTimeInterval)age
                             extra:(NSDictionary *)extra
                     scheduleRetry:(BOOL)scheduleRetry {
    if (!self.pullTask && !self.polling) return;

    NSInteger taskId = self.pullTask.taskIdentifier;
    NSInteger generation = self.pullGeneration;
    NSMutableDictionary *ctx = [NSMutableDictionary dictionaryWithDictionary:@{
        @"ageMs": @((NSInteger)(age * 1000)),
        @"taskId": @(taskId),
        @"gen": @(generation),
        @"since": @((NSInteger)self.lastId),
        @"failCount": @(self.pullFailCount)
    }];
    if ([extra isKindOfClass:[NSDictionary class]]) [ctx addEntriesFromDictionary:extra];
    HBTelForce(event ?: @"poll_abandon", ctx);

    NSURLSessionDataTask *stuck = self.pullTask;
    // 先递增代次并清状态，再 cancel；旧 completion 会因 generation 不匹配直接退出，
    // 避免取消回调和新一轮请求同时改 polling/游标状态。
    self.pullGeneration += 1;
    self.polling = NO;
    self.pullTask = nil;
    self.pullStartedRef = 0;
    [stuck cancel];

    if (scheduleRetry) {
        [self notePullFailureWithCode:NSURLErrorTimedOut
                               domain:@"local_force_cancel"
                               costMs:(NSInteger)(age * 1000)];
    }
}

- (void)poll {
    // polling=YES 表示请求在飞；consuming=YES 表示上一批还在逐条发送。
    // 两者任一为真都不再拉取，否则同一批会因游标未推进而被重复消费（双发根因）。
    // 0.5.14：serialSend 关掉时退回旧行为（不再拦“上一批未发完”），默认仍开。
    if (self.polling || (self.consuming && HBFeatureOn(@"serialSend"))) return;
    if (![self enabled]) return;
    if (self.retryNotBefore > 0 &&
        [[NSDate date] timeIntervalSince1970] < self.retryNotBefore) return;
    if (self.pullRetryNotBefore > 0 &&
        [[NSDate date] timeIntervalSince1970] < self.pullRetryNotBefore) return;

    // 0.5.14：轮询间隔由云端 pollIntervalSec 下发（2–60 秒），后台改完下一轮生效。
    // 定时器仍是 3 秒心跳，这里只做节流，不重建 NSTimer，避免引入新的生命周期问题。
    // 0.5.19：切网/回前台明确要求立即探测时，只跳过普通间隔节流，不跳过发送退避。
    BOOL immediate = self.pollImmediately;
    self.pollImmediately = NO;
    if (!immediate) {
        NSInteger psec = 3;
        @try { psec = [[HBCloud shared] intPath:@"pollIntervalSec" def:3]; } @catch (__unused NSException *e) {}
        psec = MAX(2, MIN(60, psec));
        id lastPoll = [HBDef() objectForKey:kLastPoll];
        if ([lastPoll isKindOfClass:[NSDate class]] &&
            -[(NSDate *)lastPoll timeIntervalSinceNow] < (NSTimeInterval)psec - 0.05) return;
    }

    NSString *base = HBStr(kBaseURL);
    NSString *token = HBStr(kToken);
    NSString *group = HBStr(kGroupID);
    if (!base.length || !token.length) {
        static time_t lastWarn = 0;
        time_t now = time(NULL);
        if (now - lastWarn > 60) {
            lastWarn = now;
            HBLog(@"未配置完整：base=%@ token=%@ group=%@", base.length ? @"有" : @"无",
                  token.length ? @"有" : @"无", group.length ? @"有" : @"无");
        }
        return;
    }

    self.polling = YES;
    self.pullStartedRef = [NSDate timeIntervalSinceReferenceDate];
    NSInteger pollGeneration = ++self.pullGeneration;
    NSTimeInterval hbPollT0 = self.pullStartedRef;
    HBTel(@"poll_start", @"debug", @{@"since": @((NSInteger)self.lastId),
                                     @"gen": @(pollGeneration)});
    [HBDef() setObject:[NSDate date] forKey:kLastPoll];
    // 外部看门狗靠这个 plist 的修改时间判断插件还活着，必须每次落盘。
    [HBDef() synchronize];
    NSString *urlStr = [base stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if ([urlStr hasSuffix:@"/"]) urlStr = [urlStr substringToIndex:urlStr.length - 1];
    NSString *selfUsr = HBSelfUsrCached() ?: @"";
    NSString *selfNick = HBFeatureOn(@"nickReport") ? (HBSelfNickCached() ?: @"") : @"";
    urlStr = [NSString stringWithFormat:@"%@/api/robot/pull?since=%ld&limit=20&self=%@&wxName=%@",
              urlStr, (long)self.lastId,
              [selfUsr stringByAddingPercentEncodingWithAllowedCharacters:
               [NSCharacterSet URLQueryAllowedCharacterSet]] ?: @"",
              [selfNick stringByAddingPercentEncodingWithAllowedCharacters:
               [NSCharacterSet URLQueryAllowedCharacterSet]] ?: @""];

    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:[NSURL URLWithString:urlStr]];
    req.timeoutInterval = HBPullCfgInt(@"timeoutSec", 12, 5, 30);
    [req setValue:[@"Bearer " stringByAppendingString:token] forHTTPHeaderField:@"Authorization"];
    [req setValue:@"application/json" forHTTPHeaderField:@"Accept"];

    __weak typeof(self) weakSelf = self;
    NSURLSessionDataTask *task = [self.session dataTaskWithRequest:req completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
        typeof(self) self2 = weakSelf;
        if (!self2) return;
        if (pollGeneration != self2.pullGeneration) {
            HBTel(@"poll_stale_callback", @"debug", @{@"gen": @(pollGeneration),
                                                      @"currentGen": @(self2.pullGeneration),
                                                      @"errcode": @(err.code)});
            return;
        }
        self2.polling = NO;
        self2.pullTask = nil;
        self2.pullStartedRef = 0;
        double hbCostMs = ([NSDate timeIntervalSinceReferenceDate] - hbPollT0) * 1000.0;
        if (err) {
            // 断网、超时、连接被系统掐掉都走这里：与“心跳还在跳”一起看就能区分挂起还是断网。
            NSMutableDictionary *failCtx = [NSMutableDictionary dictionaryWithDictionary:@{
                @"costMs": @((NSInteger)hbCostMs),
                @"timeout": @([err code] == NSURLErrorTimedOut ? 1 : 0),
                @"canceled": @([err code] == NSURLErrorCancelled ? 1 : 0),
                @"errcode": @([err code]),
                @"since": @((NSInteger)self2.lastId),
                @"taskId": @(task.taskIdentifier),
                @"gen": @(pollGeneration),
                @"main": @([NSThread isMainThread] ? 1 : 0)
            }];
            if (err.domain.length) failCtx[@"domain"] = err.domain;
            id streamDomain = err.userInfo[@"_kCFStreamErrorDomainKey"];
            id streamCode = err.userInfo[@"_kCFStreamErrorCodeKey"];
            if (streamDomain) failCtx[@"streamDomain"] = streamDomain;
            if (streamCode) failCtx[@"streamCode"] = streamCode;
            NSTimeInterval backoff = [self2 notePullFailureWithCode:err.code
                                                             domain:err.domain
                                                             costMs:(NSInteger)hbCostMs];
            failCtx[@"failCount"] = @(self2.pullFailCount);
            failCtx[@"backoffMs"] = @((NSInteger)(backoff * 1000));
            HBTel(@"poll_fail", @"warn", failCtx);
            [self2 fail:[NSString stringWithFormat:@"拉取失败：%@（%.0f秒后重试）",
                        err.localizedDescription, backoff]];
            return;
        }
        NSInteger code = [(NSHTTPURLResponse *)resp statusCode];
        if (code == 401) {
            HBTel(@"poll_fail", @"warn", @{@"costMs": @((NSInteger)hbCostMs), @"httpcode": @401});
            [self2 fail:@"拉取 HTTP 401，令牌已失效，正在自动换新"];
            [self2 recoverTokenIfPossible];
            return;
        }
        if (code != 200) {
            HBTel(@"poll_fail", @"warn", @{@"costMs": @((NSInteger)hbCostMs), @"httpcode": @(code)});
            [self2 fail:[NSString stringWithFormat:@"拉取 HTTP %ld", (long)code]]; return;
        }
        NSError *jsonErr = nil;
        id obj = data.length ? [NSJSONSerialization JSONObjectWithData:data options:0 error:&jsonErr] : nil;
        if (![obj isKindOfClass:[NSDictionary class]]) {
            [self2 fail:[@"返回不是 JSON：" stringByAppendingString:jsonErr.localizedDescription ?: @""]];
            return;
        }
        // 只要服务器返回了合法业务响应，就说明手机到服务器的网络链路已恢复，清掉传输失败退避。
        [self2 notePullSuccess];
        NSArray *items = obj[@"items"];
        {
            NSTimeInterval nowOk = [NSDate timeIntervalSinceReferenceDate];
            NSInteger gapSec = (self2.lastPollOkAt > 0)
                ? (NSInteger)(nowOk - self2.lastPollOkAt) : -1;
            HBTel(@"poll_ok", @"debug", @{@"costMs": @((NSInteger)hbCostMs),
                                          @"gapSec": @(gapSec),
                                          @"items": @([items isKindOfClass:[NSArray class]] ? items.count : 0),
                                          @"since": @((NSInteger)self2.lastId)});
            self2.lastPollOkAt = nowOk;
        }
        if (![items isKindOfClass:[NSArray class]] || items.count == 0) {
            if ([[HBCloud shared] debugForDevice])
                [[HBCloud shared] logDebug:[NSString stringWithFormat:
                    @"拉取成功，本轮无新消息（since=%ld）", (long)self2.lastId]];
            self2.lastError = @"";
            HBSetStr(kLastError, @"");
            // 没有新消息时也顺手补报之前失败的 ack。
            [self2 flushAcks];
            return;
        }
        [self2 consume:items group:group];
    }];
    self.pullTask = task;
    [task resume];

    // 0.5.19：不依赖 30 秒看门狗定时器。iOS 偶发不回调 timeout 时，用一次性主队列任务兜底；
    // 若请求已正常结束，generation/task 身份校验会让这个 block 直接跳过。
    NSTimeInterval forceSec = HBPullCfgInt(@"forceCancelSec", 18, 8, 90);
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(forceSec * NSEC_PER_SEC)),
                   dispatch_get_main_queue(), ^{
        if (pollGeneration == self.pullGeneration && self.polling && self.pullTask == task) {
            [self abandonCurrentPullForEvent:@"poll_dispatch_force_cancel"
                                         age:forceSec
                                       extra:@{@"via": @"dispatch_after"}
                               scheduleRetry:YES];
        }
    });
}

- (void)consume:(NSArray *)items group:(NSString *)group {
    @synchronized (self) {
        if (self.consuming) return;
        self.consuming = YES;
    }
    @try {
        [self consumeItems:items group:group];
    } @finally {
        @synchronized (self) { self.consuming = NO; }
    }
}

- (void)consumeItems:(NSArray *)items group:(NSString *)group {
    NSMutableArray *acks = [NSMutableArray array];
    __block NSInteger maxId = self.lastId;
    for (NSDictionary *it in items) {
        if (![it isKindOfClass:[NSDictionary class]]) continue;
        NSNumber *nid = it[@"id"];
        if (![nid isKindOfClass:[NSNumber class]]) continue;
        NSInteger ident = nid.integerValue;
        NSString *text = it[@"text"];
        if (![text isKindOfClass:[NSString class]] || !text.length) {
            NSString *title = it[@"title"] ?: @"";
            NSString *body = it[@"body"] ?: @"";
            text = [title stringByAppendingFormat:@"%@%@", title.length && body.length ? @"\n" : @"", body];
        }
        if (!text.length) { [acks addObject:nid]; maxId = MAX(maxId, ident); continue; }
        if ([self.sentIDs containsObject:nid]) {
            [acks addObject:nid];
            maxId = MAX(maxId, ident);
            continue;
        }
        NSString *targetType = it[@"targetType"];
        NSString *target = it[@"targetUser"];
        if (![target isKindOfClass:[NSString class]] || !target.length) target = it[@"targetGroup"];
        if (![target isKindOfClass:[NSString class]] || !target.length) target = it[@"target"];
        BOOL toUser = [targetType isEqualToString:@"user"] ||
                      ([target isKindOfClass:[NSString class]] && target.length &&
                       ![target hasSuffix:@"@chatroom"] && ![target hasSuffix:@"@imchatroom"]);
        if (toUser) {
            if (![target isKindOfClass:[NSString class]] || !target.length) {
                // 坏消息只跳过它自己，不能中断整轮——否则后面的房源/指令全被堵死。
                [self reportFail:ident reason:@"no_target_user"];
                [self fail:[NSString stringWithFormat:@"消息 id=%ld 缺少私聊目标 wxid，跳过", (long)ident]];
                maxId = MAX(maxId, ident);
                continue;
            }
        } else {
            if (![target isKindOfClass:[NSString class]] || !target.length) target = group;
            if (![target hasSuffix:@"@chatroom"]) target = group;
            if (![target hasSuffix:@"@chatroom"]) {
                [self reportFail:ident reason:@"no_target_group"];
                [self fail:[NSString stringWithFormat:@"消息 id=%ld 没有目标群，跳过", (long)ident]];
                maxId = MAX(maxId, ident);
                continue;
            }
        }
        // 不再截到 1800，长文案交给 HBSendLongText 分条发完。
        BOOL ok = HBSendLongText(target, text);
        if (!ok) {
            // 微信在后台/锁屏时可能只收下消息但不落库；不 ack，并把原因回传服务器。
            NSInteger localFails = [self.sendFails[@(ident)] integerValue] + 1;
            NSInteger serverFails = 0;
            id sf = it[@"fail_count"];
            if ([sf isKindOfClass:[NSNumber class]]) serverFails = [sf integerValue];
            NSInteger fails = MAX(localFails, serverFails + 1);
            self.sendFails[@(ident)] = @(fails);
            NSTimeInterval backoff = HBSendBackoff(fails);
            self.retryNotBefore = [[NSDate date] timeIntervalSince1970] + backoff;
            [self reportFail:ident reason:@"send_failed"];
            if (fails >= kMaxSendFailsBeforeSkip) {
                // 连续太多次仍发不出去：本地游标先越过它，避免后面的消息被永久堵死。
                // 注意这里故意不加入 acks，服务器端该消息仍是 claimed，
                // 超过领取时限后会自动转企微备选通道，不会无声丢失。
                [self.sendFails removeObjectForKey:@(ident)];
                maxId = MAX(maxId, ident);
                [self fail:[NSString stringWithFormat:
                            @"id=%ld 连续 %ld 次发送失败，本地先跳过，等待服务器转备选通道",
                            (long)ident, (long)fails]];
                break;
            }
            [self fail:[NSString stringWithFormat:
                        @"发送未落库 id=%ld（第 %ld 次），%.0f 秒后重试",
                        (long)ident, (long)fails, backoff]];
            break;
        }
        [self.sendFails removeObjectForKey:@(ident)];
        [self.sentIDs addObject:nid];
        [self saveSentIDs];
        [acks addObject:nid];
        maxId = MAX(maxId, ident);
        HBLog(@"已转发 id=%ld → %@ (%@)", (long)ident, target, toUser ? @"私聊" : @"群");
        usleep(300 * 1000);
    }
    if (maxId > self.lastId) {
        self.lastId = maxId;
        [HBDef() setObject:@(maxId) forKey:kLastID];
        [HBDef() synchronize];
    }
    if (acks.count) [self ack:acks];
}

- (void)ack:(NSArray *)ids {
    @synchronized (self) {
        if (ids.count) {
            [self.pendingAcks addObjectsFromArray:ids];
            [self savePendingAcksLocked];
        }
    }
    [self flushAcks];
}

// 把本地积住的 ack 批量补报给服务器；服务器 ack 幂等，重复上报安全。
- (void)flushAcks {
    NSString *base = HBStr(kBaseURL);
    NSString *token = HBStr(kToken);
    if (!base.length || !token.length) return;

    NSArray *batch = nil;
    @synchronized (self) {
        if (self.ackInFlight) return;
        if (!self.pendingAcks.count) return;
        batch = [[self.pendingAcks allObjects] sortedArrayUsingComparator:
                 ^NSComparisonResult(id a, id b) { return [a compare:b]; }];
        self.ackInFlight = YES;
    }
    if ([base hasSuffix:@"/"]) base = [base substringToIndex:base.length - 1];
    NSURL *url = [NSURL URLWithString:[base stringByAppendingString:@"/api/robot/ack"]];
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:url];
    req.HTTPMethod = @"POST";
    req.timeoutInterval = 10;
    [req setValue:@"application/json" forHTTPHeaderField:@"Content-Type"];
    [req setValue:[@"Bearer " stringByAppendingString:token] forHTTPHeaderField:@"Authorization"];
    req.HTTPBody = [NSJSONSerialization dataWithJSONObject:@{@"ids": batch} options:0 error:nil];
    __weak typeof(self) weakSelf = self;
    [[self.session dataTaskWithRequest:req completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
        typeof(self) self2 = weakSelf;
        if (!self2) return;
        BOOL ok = NO;
        if (!err && [(NSHTTPURLResponse *)resp statusCode] == 200 && data.length) {
            id obj = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
            ok = [obj isKindOfClass:[NSDictionary class]] && [obj[@"ok"] boolValue];
        }
        @synchronized (self2) {
            self2.ackInFlight = NO;
            if (ok) {
                [self2.pendingAcks minusSet:[NSSet setWithArray:batch]];
                [self2 savePendingAcksLocked];
            } else {
                HBLog(@"ack 上报失败，已保留 %lu 条待下次补报：%@",
                      (unsigned long)batch.count,
                      err ? err.localizedDescription : [NSString stringWithFormat:@"HTTP %ld",
                                                        (long)[(NSHTTPURLResponse *)resp statusCode]]);
            }
        }
    }] resume];
}

- (void)sendTest {
    NSString *group = HBStr(kGroupID);
    if (!group.length) { HBToast(@"先设置群 ID，或在目标群里打开一次后点“抓当前群”。"); return; }
    BOOL ok = HBSendText(group, [NSString stringWithFormat:@"🤖 机器人测试 · %@",
                                  [NSDateFormatter localizedStringFromDate:[NSDate date]
                                                                 dateStyle:NSDateFormatterNoStyle
                                                                 timeStyle:NSDateFormatterMediumStyle]]);
    HBToast(ok ? @"测试消息已提交给微信发送。" : @"发送失败，看 HBWxRobot.log。");
}
@end

#pragma mark - 令牌获取 / 日志导出 / 状态

static NSString *HBTrimSlash(NSString *s) {
    s = [s stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    while (s.length > 1 && [s hasSuffix:@"/"]) s = [s substringToIndex:s.length - 1];
    return s;
}

static void HBFetchToken(NSString *base, NSString *code, void (^done)(NSString *token, NSString *error)) {
    base = HBTrimSlash(base);
    code = [code stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (!base.length || !code.length) { done(nil, @"先填服务器地址和接入码"); return; }
    NSURL *url = [NSURL URLWithString:[base stringByAppendingString:@"/api/robot/token"]];
    if (!url) { done(nil, @"服务器地址格式不对"); return; }
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:url];
    req.HTTPMethod = @"POST";
    req.timeoutInterval = 10;
    [req setValue:@"application/json" forHTTPHeaderField:@"Content-Type"];
    req.HTTPBody = [NSJSONSerialization dataWithJSONObject:@{@"code": code} options:0 error:nil];
    [[[NSURLSession sharedSession] dataTaskWithRequest:req completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
        dispatch_async(dispatch_get_main_queue(), ^{
            if (err) { done(nil, [@"网络失败：" stringByAppendingString:err.localizedDescription]); return; }
            NSInteger codeInt = [(NSHTTPURLResponse *)resp statusCode];
            id obj = data.length ? [NSJSONSerialization JSONObjectWithData:data options:0 error:nil] : nil;
            if (codeInt == 200 && [obj isKindOfClass:[NSDictionary class]]) {
                NSString *t = obj[@"token"];
                if ([t isKindOfClass:[NSString class]] && t.length) { done(t, nil); return; }
                done(nil, @"服务器没返回令牌");
                return;
            }
            if (codeInt == 401) { done(nil, @"接入码不对"); return; }
            if (codeInt == 429) { done(nil, @"试错太多，等 10 分钟再试"); return; }
            if (codeInt == 503) { done(nil, @"服务器未配置机器人令牌"); return; }
            NSString *e = [obj isKindOfClass:[NSDictionary class]] ? obj[@"error"] : nil;
            done(nil, [NSString stringWithFormat:@"获取失败 HTTP %ld%@", (long)codeInt,
                       e.length ? [@"：" stringByAppendingString:e] : @""]);
        });
    }] resume];
}

static void HBRefreshHealth(void (^done)(NSDictionary *info, NSString *error)) {
    NSString *base = HBTrimSlash(HBStr(kBaseURL));
    if (!base.length) { done(nil, @"没填服务器地址"); return; }
    NSURL *url = [NSURL URLWithString:[base stringByAppendingString:@"/api/robot/health"]];
    if (!url) { done(nil, @"服务器地址格式不对"); return; }
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:url];
    req.timeoutInterval = 10;
    [[[NSURLSession sharedSession] dataTaskWithRequest:req completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
        dispatch_async(dispatch_get_main_queue(), ^{
            if (err) { done(nil, [@"网络失败：" stringByAppendingString:err.localizedDescription]); return; }
            NSInteger code = [(NSHTTPURLResponse *)resp statusCode];
            id obj = data.length ? [NSJSONSerialization JSONObjectWithData:data options:0 error:nil] : nil;
            if (code != 200 || ![obj isKindOfClass:[NSDictionary class]]) {
                done(nil, [NSString stringWithFormat:@"状态接口 HTTP %ld", (long)code]);
                return;
            }
            done(obj, nil);
        });
    }] resume];
}

static void HBPostServerTest(void (^done)(BOOL ok, NSString *message)) {
    NSString *base = HBTrimSlash(HBStr(kBaseURL));
    NSString *token = HBStr(kToken);
    if (!base.length || !token.length) { done(NO, @"先获取令牌"); return; }
    NSURL *url = [NSURL URLWithString:[base stringByAppendingString:@"/api/robot/test"]];
    if (!url) { done(NO, @"服务器地址格式不对"); return; }
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:url];
    req.HTTPMethod = @"POST";
    req.timeoutInterval = 10;
    [req setValue:@"application/json" forHTTPHeaderField:@"Content-Type"];
    [req setValue:[@"Bearer " stringByAppendingString:token] forHTTPHeaderField:@"Authorization"];
    req.HTTPBody = [NSJSONSerialization dataWithJSONObject:@{} options:0 error:nil];
    [[[NSURLSession sharedSession] dataTaskWithRequest:req completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
        dispatch_async(dispatch_get_main_queue(), ^{
            if (err) { done(NO, [@"网络失败：" stringByAppendingString:err.localizedDescription]); return; }
            NSInteger code = [(NSHTTPURLResponse *)resp statusCode];
            id obj = data.length ? [NSJSONSerialization JSONObjectWithData:data options:0 error:nil] : nil;
            if (code == 200 && [obj isKindOfClass:[NSDictionary class]] && [obj[@"ok"] boolValue]) {
                done(YES, @"已提交到服务器队列，3 秒内会转发到群");
            } else if (code == 401) {
                done(NO, @"令牌不对，重新获取");
            } else {
                done(NO, [NSString stringWithFormat:@"测试推送失败 HTTP %ld", (long)code]);
            }
        });
    }] resume];
}

static UIViewController *HBNav(UIViewController *vc) {
    if (!vc) return nil;
    return [[UINavigationController alloc] initWithRootViewController:vc];
}

static void HBExportLog(void) {
    NSString *path = HBLogPath();
    if (![[NSFileManager defaultManager] fileExistsAtPath:path]) {
        HBToast(@"还没有日志文件，先让机器人跑一会儿。");
        return;
    }
    NSURL *url = [NSURL fileURLWithPath:path];
    UIActivityViewController *avc = [[UIActivityViewController alloc] initWithActivityItems:@[url] applicationActivities:nil];
    UIViewController *top = HBTopVC();
    if (!top) return;
    if (avc.popoverPresentationController) {
        avc.popoverPresentationController.sourceView = top.view;
        avc.popoverPresentationController.sourceRect = CGRectMake(top.view.bounds.size.width / 2, top.view.bounds.size.height / 2, 1, 1);
    }
    [top presentViewController:avc animated:YES completion:nil];
}

#pragma mark - 设置界面

static UIColor *HBPanelColor(NSUInteger hex) {
    return [UIColor colorWithRed:((hex >> 16) & 0xFF) / 255.0
                           green:((hex >> 8) & 0xFF) / 255.0
                            blue:(hex & 0xFF) / 255.0 alpha:1.0];
}

static UILabel *HBLabel(NSString *text, UIFont *font, UIColor *color) {
    UILabel *l = [[UILabel alloc] init];
    l.text = text;
    l.font = font;
    l.textColor = color;
    l.numberOfLines = 0;
    return l;
}

@interface HBWxRobotPanelController : UIViewController <UITextFieldDelegate>
@property (nonatomic, strong) UIScrollView *scroll;
@property (nonatomic, strong) UIStackView *stack;
@property (nonatomic, strong) UIView *header;
@property (nonatomic, strong) CAGradientLayer *headerGradient;
@property (nonatomic, strong) UILabel *statusLabel;
@property (nonatomic, strong) UILabel *summaryLabel;
@property (nonatomic, strong) UITextField *urlField;
@property (nonatomic, strong) UITextField *codeField;
@property (nonatomic, strong) UITextField *groupField;
@property (nonatomic, strong) UILabel *houseSummaryLabel;
@property (nonatomic, copy) NSString *houseGroupName;
@property (nonatomic, strong) UITextField *mahjongGroupField;
@property (nonatomic, strong) UISwitch *enabledSwitch;
@property (nonatomic, strong) UISwitch *keepAliveSwitch;
@property (nonatomic, strong) UISwitch *watchdogSwitch;
@property (nonatomic, strong) UILabel *tokenLabel;
@property (nonatomic, strong) UILabel *rechargeLabel;
@property (nonatomic, copy) NSString *statusLine;
@property (nonatomic, strong) NSTimer *healthTimer;
@property (nonatomic, assign) BOOL healthBusy;
@property (nonatomic, assign) BOOL panelVisible;
- (void)refreshHouseSummary;
@end

@implementation HBWxRobotPanelController

- (instancetype)init {
    self = [super init];
    if (self) {
        self.title = @"";
        _statusLine = @"配置服务器和 4 位只读码，机器人就会把推送转发到群";
    }
    return self;
}

- (void)viewDidLoad {
    [super viewDidLoad];
    self.view.backgroundColor = [UIColor systemGroupedBackgroundColor];
    self.navigationItem.rightBarButtonItem =
        [[UIBarButtonItem alloc] initWithBarButtonSystemItem:UIBarButtonSystemItemDone
                                                       target:self action:@selector(close)];

    [self buildFields];
    [self buildHeader];

    self.scroll = [[UIScrollView alloc] init];
    self.scroll.translatesAutoresizingMaskIntoConstraints = NO;
    self.scroll.alwaysBounceVertical = YES;
    self.scroll.keyboardDismissMode = UIScrollViewKeyboardDismissModeInteractive;
    [self.view addSubview:self.scroll];

    self.stack = [[UIStackView alloc] init];
    self.stack.translatesAutoresizingMaskIntoConstraints = NO;
    self.stack.axis = UILayoutConstraintAxisVertical;
    self.stack.spacing = 12;
    self.stack.alignment = UIStackViewAlignmentFill;
    [self.scroll addSubview:self.stack];

    [NSLayoutConstraint activateConstraints:@[
        [self.scroll.leadingAnchor constraintEqualToAnchor:self.view.leadingAnchor],
        [self.scroll.trailingAnchor constraintEqualToAnchor:self.view.trailingAnchor],
        [self.scroll.topAnchor constraintEqualToAnchor:self.header.bottomAnchor constant:12],
        [self.scroll.bottomAnchor constraintEqualToAnchor:self.view.bottomAnchor],
        [self.stack.leadingAnchor constraintEqualToAnchor:self.scroll.contentLayoutGuide.leadingAnchor constant:16],
        [self.stack.trailingAnchor constraintEqualToAnchor:self.scroll.contentLayoutGuide.trailingAnchor constant:-16],
        [self.stack.topAnchor constraintEqualToAnchor:self.scroll.contentLayoutGuide.topAnchor constant:16],
        [self.stack.bottomAnchor constraintEqualToAnchor:self.scroll.contentLayoutGuide.bottomAnchor constant:-24],
        [self.stack.widthAnchor constraintEqualToAnchor:self.scroll.frameLayoutGuide.widthAnchor constant:-32],
    ]];

    [self buildCards];
    [self updateStatusUI];

    [[NSNotificationCenter defaultCenter] addObserver:self selector:@selector(keyboardChanged:)
                                                 name:UIKeyboardWillChangeFrameNotification object:nil];
}

- (void)viewWillAppear:(BOOL)animated {
    [super viewWillAppear:animated];
    self.urlField.text = HBStr(kBaseURL) ?: kDefaultBase;
    NSString *code = HBStr(kCode);
    if (code.length != 4) code = @"9823";
    self.codeField.text = code;
    // 房源兜底群只认用户显式点「抓当前群」保存的值；打开面板不再自动跟随当前群。
    self.groupField.text = HBStr(kGroupID) ?: @"";
    [self refreshHouseSummary];
    self.enabledSwitch.on = HBBool(kEnabled, NO);
    self.keepAliveSwitch.on = HBBool(kKeepAlive, YES);
    self.watchdogSwitch.on = HBBool(kWatchdog, YES);
    [self loadHouseGroup];
    [self loadMahjongGroup];
    [self refreshRechargeUI];
}

- (void)viewDidAppear:(BOOL)animated {
    [super viewDidAppear:animated];
    self.panelVisible = YES;
    [self startHealthTimer];
}

- (void)dealloc {
    [self.healthTimer invalidate];
    [[NSNotificationCenter defaultCenter] removeObserver:self];
}

- (void)startHealthTimer {
    [self.healthTimer invalidate];
    self.healthTimer = [NSTimer scheduledTimerWithTimeInterval:15.0
                                                       target:self
                                                     selector:@selector(healthTick)
                                                     userInfo:nil
                                                      repeats:YES];
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.35 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        [self healthTick];
    });
}

- (void)healthTick {
    if (!self.panelVisible || self.healthBusy) return;
    self.healthBusy = YES;
    HBRefreshHealth(^(NSDictionary *info, NSString *error) {
        self.healthBusy = NO;
        if (!self.panelVisible) return;
        if (error || ![info isKindOfClass:[NSDictionary class]]) {
            [self setConnectionText:[@"● 未连接服务器" stringByAppendingString:(error.length ? [@" · " stringByAppendingString:error] : @"")]
                               color:[UIColor systemRedColor]];
            return;
        }
        NSInteger age = [info[@"pullAgeSec"] integerValue];
        BOOL never = [info[@"neverPulled"] boolValue];
        NSString *state;
        UIColor *color;
        if (never) {
            state = @"● 服务器已连接 · 等待插件首次拉取";
            color = [UIColor systemOrangeColor];
        } else if (age >= 0 && age <= 120) {
            state = [NSString stringWithFormat:@"● 在线 · 拉取 %ld 秒前", (long)age];
            color = [UIColor systemGreenColor];
        } else {
            state = [NSString stringWithFormat:@"● 服务器已连接 · 插件 %ld 秒未拉取", (long)MAX(0, age)];
            color = [UIColor systemOrangeColor];
        }
        NSInteger pending = [info[@"pending"] integerValue];
        NSString *text = [NSString stringWithFormat:@"%@｜待发 %ld", state, (long)pending];
        [self setConnectionText:text color:color];
        self.summaryLabel.text = [NSString stringWithFormat:@"队列 %@ 条 · 待发 %@ · 已发 %@ · 最近拉取 %@",
                                   info[@"total"] ?: @0, info[@"pending"] ?: @0,
                                   info[@"delivered"] ?: @0,
                                   never ? @"尚未拉取" : [NSString stringWithFormat:@"%ld 秒前", (long)MAX(0, age)]];
    });
}

- (void)setConnectionText:(NSString *)text color:(UIColor *)color {
    self.statusLabel.text = [NSString stringWithFormat:@"  %@  ", text ?: @""];
    self.statusLabel.textColor = color;
    self.statusLabel.backgroundColor = [color colorWithAlphaComponent:0.11];
}

- (void)viewDidLayoutSubviews {
    [super viewDidLayoutSubviews];
    self.headerGradient.frame = self.header.bounds;
    self.headerGradient.cornerRadius = 22;
}

- (void)keyboardChanged:(NSNotification *)n {
    NSDictionary *u = n.userInfo;
    CGRect end = [u[UIKeyboardFrameEndUserInfoKey] CGRectValue];
    CGFloat overlap = MAX(0, self.view.bounds.size.height - end.origin.y - self.view.safeAreaInsets.bottom);
    self.scroll.contentInset = UIEdgeInsetsMake(0, 0, overlap, 0);
    self.scroll.verticalScrollIndicatorInsets = self.scroll.contentInset;
}

- (void)close {
    [self saveConfig];
    [self dismissViewControllerAnimated:YES completion:nil];
}

- (void)viewWillDisappear:(BOOL)animated {
    [super viewWillDisappear:animated];
    self.panelVisible = NO;
    [self.healthTimer invalidate];
    self.healthTimer = nil;
    [self saveConfig];
}

- (void)saveConfig {
    NSString *u = HBTrimSlash(self.urlField.text ?: @"");
    if (!u.length) u = kDefaultBase;
    HBSetStr(kBaseURL, u);
    NSString *code = [self.codeField.text stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    HBSetStr(kCode, code);
    NSString *group = [self.groupField.text stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    HBSetStr(kGroupID, group);
    if (group.length) [self syncHouseGroup:group name:nil];
}

- (UITextField *)pillFieldWithFont:(UIFont *)font alignment:(NSTextAlignment)alignment {
    UITextField *f = [[UITextField alloc] init];
    f.translatesAutoresizingMaskIntoConstraints = NO;
    f.font = font;
    f.textAlignment = alignment;
    f.textColor = [UIColor labelColor];
    f.backgroundColor = [UIColor tertiarySystemFillColor];
    f.layer.cornerRadius = 8;
    f.layer.masksToBounds = YES;
    f.clearButtonMode = UITextFieldViewModeNever;
    UIView *pad = [[UIView alloc] initWithFrame:CGRectMake(0, 0, 9, 1)];
    f.leftView = pad;
    f.leftViewMode = UITextFieldViewModeAlways;
    return f;
}

- (void)buildFields {
    self.urlField = [self pillFieldWithFont:[UIFont monospacedSystemFontOfSize:11 weight:UIFontWeightRegular]
                                  alignment:NSTextAlignmentLeft];
    self.urlField.keyboardType = UIKeyboardTypeURL;
    self.urlField.autocapitalizationType = UITextAutocapitalizationTypeNone;
    self.urlField.autocorrectionType = UITextAutocorrectionTypeNo;
    self.urlField.delegate = self;

    self.codeField = [self pillFieldWithFont:[UIFont monospacedSystemFontOfSize:15 weight:UIFontWeightBold]
                                   alignment:NSTextAlignmentCenter];
    self.codeField.keyboardType = UIKeyboardTypeNumberPad;
    self.codeField.placeholder = @"9823";
    self.codeField.delegate = self;

    self.groupField = [self pillFieldWithFont:[UIFont monospacedSystemFontOfSize:10 weight:UIFontWeightRegular]
                                    alignment:NSTextAlignmentLeft];
    self.groupField.keyboardType = UIKeyboardTypeASCIICapable;
    self.groupField.autocapitalizationType = UITextAutocapitalizationTypeNone;
    self.groupField.autocorrectionType = UITextAutocorrectionTypeNo;
    self.groupField.placeholder = @"未设置";
    self.groupField.delegate = self;

    self.mahjongGroupField = [self pillFieldWithFont:[UIFont monospacedSystemFontOfSize:10 weight:UIFontWeightRegular]
                                           alignment:NSTextAlignmentLeft];
    self.mahjongGroupField.keyboardType = UIKeyboardTypeASCIICapable;
    self.mahjongGroupField.autocapitalizationType = UITextAutocapitalizationTypeNone;
    self.mahjongGroupField.autocorrectionType = UITextAutocorrectionTypeNo;
    self.mahjongGroupField.placeholder = @"点下方抓当前群";
    self.mahjongGroupField.delegate = self;

    for (UITextField *f in @[self.urlField, self.codeField, self.groupField, self.mahjongGroupField]) {
        [f setContentCompressionResistancePriority:UILayoutPriorityDefaultLow forAxis:UILayoutConstraintAxisHorizontal];
    }
    self.enabledSwitch = [[UISwitch alloc] init];
    [self.enabledSwitch addTarget:self action:@selector(enabledChanged:) forControlEvents:UIControlEventValueChanged];
    self.keepAliveSwitch = [[UISwitch alloc] init];
    [self.keepAliveSwitch addTarget:self action:@selector(keepAliveChanged:) forControlEvents:UIControlEventValueChanged];
    self.watchdogSwitch = [[UISwitch alloc] init];
    [self.watchdogSwitch addTarget:self action:@selector(watchdogChanged:) forControlEvents:UIControlEventValueChanged];
}

- (UIView *)headerView {
    UIView *h = [[UIView alloc] init];
    h.translatesAutoresizingMaskIntoConstraints = NO;
    h.backgroundColor = [UIColor secondarySystemGroupedBackgroundColor];
    h.layer.cornerRadius = 20;
    h.layer.masksToBounds = NO;
    h.layer.shadowColor = [UIColor blackColor].CGColor;
    h.layer.shadowOpacity = 0.06;
    h.layer.shadowRadius = 12;
    h.layer.shadowOffset = CGSizeMake(0, 4);
    self.header = h;
    self.headerGradient = [CAGradientLayer layer];
    self.headerGradient.hidden = YES;
    [h.layer insertSublayer:self.headerGradient atIndex:0];

    UIView *iconBox = [[UIView alloc] init];
    iconBox.translatesAutoresizingMaskIntoConstraints = NO;
    iconBox.backgroundColor = [HBPanelColor(0x2F6BFF) colorWithAlphaComponent:0.10];
    iconBox.layer.cornerRadius = 11;
    [h addSubview:iconBox];
    UIImageView *icon = [[UIImageView alloc] initWithImage:[UIImage systemImageNamed:@"cpu"]];
    icon.translatesAutoresizingMaskIntoConstraints = NO;
    icon.tintColor = HBPanelColor(0x2F6BFF);
    icon.contentMode = UIViewContentModeScaleAspectFit;
    [iconBox addSubview:icon];

    UILabel *title = HBLabel(@"微信推送机器人", [UIFont systemFontOfSize:18 weight:UIFontWeightBold], [UIColor labelColor]);
    title.translatesAutoresizingMaskIntoConstraints = NO;
    [h addSubview:title];
    UILabel *sub = HBLabel(@"服务器队列  ·  房源群播报  ·  个人通知私聊", [UIFont systemFontOfSize:10.5 weight:UIFontWeightRegular],
                            [UIColor secondaryLabelColor]);
    sub.translatesAutoresizingMaskIntoConstraints = NO;
    [h addSubview:sub];

    self.statusLabel = HBLabel(self.statusLine, [UIFont systemFontOfSize:10.5 weight:UIFontWeightSemibold], HBPanelColor(0x2F6BFF));
    self.statusLabel.translatesAutoresizingMaskIntoConstraints = NO;
    self.statusLabel.backgroundColor = [HBPanelColor(0x2F6BFF) colorWithAlphaComponent:0.09];
    self.statusLabel.layer.cornerRadius = 9;
    self.statusLabel.layer.masksToBounds = YES;
    self.statusLabel.textAlignment = NSTextAlignmentCenter;
    self.statusLabel.numberOfLines = 1;
    [h addSubview:self.statusLabel];

    [NSLayoutConstraint activateConstraints:@[
        [h.heightAnchor constraintEqualToConstant:112],
        [iconBox.leadingAnchor constraintEqualToAnchor:h.leadingAnchor constant:16],
        [iconBox.topAnchor constraintEqualToAnchor:h.topAnchor constant:14],
        [iconBox.widthAnchor constraintEqualToConstant:38],
        [iconBox.heightAnchor constraintEqualToConstant:38],
        [icon.leadingAnchor constraintEqualToAnchor:iconBox.leadingAnchor constant:8],
        [icon.trailingAnchor constraintEqualToAnchor:iconBox.trailingAnchor constant:-8],
        [icon.topAnchor constraintEqualToAnchor:iconBox.topAnchor constant:8],
        [icon.bottomAnchor constraintEqualToAnchor:iconBox.bottomAnchor constant:-8],
        [title.leadingAnchor constraintEqualToAnchor:iconBox.trailingAnchor constant:11],
        [title.topAnchor constraintEqualToAnchor:h.topAnchor constant:15],
        [title.trailingAnchor constraintEqualToAnchor:h.trailingAnchor constant:-16],
        [sub.leadingAnchor constraintEqualToAnchor:title.leadingAnchor],
        [sub.topAnchor constraintEqualToAnchor:title.bottomAnchor constant:1],
        [sub.trailingAnchor constraintEqualToAnchor:title.trailingAnchor],
        [self.statusLabel.leadingAnchor constraintEqualToAnchor:h.leadingAnchor constant:16],
        [self.statusLabel.trailingAnchor constraintEqualToAnchor:h.trailingAnchor constant:-16],
        [self.statusLabel.bottomAnchor constraintEqualToAnchor:h.bottomAnchor constant:-12],
        [self.statusLabel.heightAnchor constraintEqualToConstant:26],
    ]];
    return h;
}

- (UIView *)rowWithSymbol:(NSString *)symbol color:(UIColor *)color title:(NSString *)title
                    right:(UIView *)right action:(SEL)action {
    UIView *row = [[UIView alloc] init];
    row.translatesAutoresizingMaskIntoConstraints = NO;
    [row.heightAnchor constraintEqualToConstant:48].active = YES;

    UIView *box = [[UIView alloc] init];
    box.translatesAutoresizingMaskIntoConstraints = NO;
    box.backgroundColor = [color colorWithAlphaComponent:0.11];
    box.layer.cornerRadius = 7;
    [row addSubview:box];
    UIImageView *iv = [[UIImageView alloc] initWithImage:[UIImage systemImageNamed:symbol]];
    iv.translatesAutoresizingMaskIntoConstraints = NO;
    iv.tintColor = color;
    iv.contentMode = UIViewContentModeScaleAspectFit;
    [box addSubview:iv];

    UILabel *lab = HBLabel(title, [UIFont systemFontOfSize:14 weight:UIFontWeightMedium], [UIColor labelColor]);
    lab.translatesAutoresizingMaskIntoConstraints = NO;
    lab.lineBreakMode = NSLineBreakByTruncatingTail;
    [row addSubview:lab];

    if (right) {
        right.translatesAutoresizingMaskIntoConstraints = NO;
        [row addSubview:right];
        [NSLayoutConstraint activateConstraints:@[
            [right.trailingAnchor constraintEqualToAnchor:row.trailingAnchor constant:(action ? -28 : -14)],
            [right.centerYAnchor constraintEqualToAnchor:row.centerYAnchor],
        ]];
    }
    [NSLayoutConstraint activateConstraints:@[
        [box.leadingAnchor constraintEqualToAnchor:row.leadingAnchor constant:14],
        [box.centerYAnchor constraintEqualToAnchor:row.centerYAnchor],
        [box.widthAnchor constraintEqualToConstant:27],
        [box.heightAnchor constraintEqualToConstant:27],
        [iv.leadingAnchor constraintEqualToAnchor:box.leadingAnchor constant:5],
        [iv.trailingAnchor constraintEqualToAnchor:box.trailingAnchor constant:-5],
        [iv.topAnchor constraintEqualToAnchor:box.topAnchor constant:5],
        [iv.bottomAnchor constraintEqualToAnchor:box.bottomAnchor constant:-5],
        [lab.leadingAnchor constraintEqualToAnchor:box.trailingAnchor constant:10],
        [lab.centerYAnchor constraintEqualToAnchor:row.centerYAnchor],
    ]];
    if (right) {
        [lab.trailingAnchor constraintLessThanOrEqualToAnchor:right.leadingAnchor constant:-8].active = YES;
    } else {
        [lab.trailingAnchor constraintLessThanOrEqualToAnchor:row.trailingAnchor constant:(action ? -30 : -14)].active = YES;
    }

    UIView *line = [[UIView alloc] init];
    line.translatesAutoresizingMaskIntoConstraints = NO;
    line.backgroundColor = [UIColor separatorColor];
    [row addSubview:line];
    [NSLayoutConstraint activateConstraints:@[
        [line.leadingAnchor constraintEqualToAnchor:row.leadingAnchor constant:51],
        [line.trailingAnchor constraintEqualToAnchor:row.trailingAnchor constant:-14],
        [line.bottomAnchor constraintEqualToAnchor:row.bottomAnchor],
        [line.heightAnchor constraintEqualToConstant:(1.0 / [UIScreen mainScreen].scale)],
    ]];

    if (action) {
        UIButton *tap = [UIButton buttonWithType:UIButtonTypeCustom];
        tap.translatesAutoresizingMaskIntoConstraints = NO;
        [tap addTarget:self action:action forControlEvents:UIControlEventTouchUpInside];
        [row addSubview:tap];
        [NSLayoutConstraint activateConstraints:@[
            [tap.leadingAnchor constraintEqualToAnchor:row.leadingAnchor],
            [tap.trailingAnchor constraintEqualToAnchor:row.trailingAnchor],
            [tap.topAnchor constraintEqualToAnchor:row.topAnchor],
            [tap.bottomAnchor constraintEqualToAnchor:row.bottomAnchor],
        ]];
        right.userInteractionEnabled = NO;
        UIImageView *chev = [[UIImageView alloc] initWithImage:[UIImage systemImageNamed:@"chevron.right"]];
        chev.translatesAutoresizingMaskIntoConstraints = NO;
        chev.tintColor = [UIColor tertiaryLabelColor];
        [row addSubview:chev];
        [NSLayoutConstraint activateConstraints:@[
            [chev.trailingAnchor constraintEqualToAnchor:row.trailingAnchor constant:-14],
            [chev.centerYAnchor constraintEqualToAnchor:row.centerYAnchor],
            [chev.widthAnchor constraintEqualToConstant:8],
            [chev.heightAnchor constraintEqualToConstant:13],
        ]];
    }
    return row;
}

- (UIView *)statusBox {
    UIView *box = [[UIView alloc] init];
    box.translatesAutoresizingMaskIntoConstraints = NO;
    box.backgroundColor = [UIColor tertiarySystemFillColor];
    box.layer.cornerRadius = 10;

    self.summaryLabel = HBLabel(@"连接服务器后显示队列状态", [UIFont systemFontOfSize:10.5 weight:UIFontWeightRegular],
                                [UIColor secondaryLabelColor]);
    self.summaryLabel.translatesAutoresizingMaskIntoConstraints = NO;
    self.summaryLabel.numberOfLines = 0;
    self.summaryLabel.textAlignment = NSTextAlignmentLeft;
    [box addSubview:self.summaryLabel];
    [NSLayoutConstraint activateConstraints:@[
        [self.summaryLabel.leadingAnchor constraintEqualToAnchor:box.leadingAnchor constant:11],
        [self.summaryLabel.trailingAnchor constraintEqualToAnchor:box.trailingAnchor constant:-11],
        [self.summaryLabel.topAnchor constraintEqualToAnchor:box.topAnchor constant:9],
        [self.summaryLabel.bottomAnchor constraintEqualToAnchor:box.bottomAnchor constant:-9],
    ]];
    return box;
}

- (UIView *)cardWithSymbol:(NSString *)symbol color:(UIColor *)color title:(NSString *)title
                  subtitle:(NSString *)subtitle rows:(NSArray<UIView *> *)rows {
    UIView *card = [[UIView alloc] init];
    card.translatesAutoresizingMaskIntoConstraints = NO;
    card.backgroundColor = [UIColor secondarySystemGroupedBackgroundColor];
    card.layer.cornerRadius = 16;
    card.layer.shadowColor = [UIColor blackColor].CGColor;
    card.layer.shadowOpacity = 0.045;
    card.layer.shadowRadius = 9;
    card.layer.shadowOffset = CGSizeMake(0, 3);

    UIStackView *v = [[UIStackView alloc] init];
    v.translatesAutoresizingMaskIntoConstraints = NO;
    v.axis = UILayoutConstraintAxisVertical;
    v.spacing = 0;
    [card addSubview:v];

    UIView *head = [[UIView alloc] init];
    head.translatesAutoresizingMaskIntoConstraints = NO;

    UIView *iconTile = [[UIView alloc] init];
    iconTile.translatesAutoresizingMaskIntoConstraints = NO;
    iconTile.backgroundColor = [color colorWithAlphaComponent:0.13];
    iconTile.layer.cornerRadius = 9;
    [head addSubview:iconTile];
    UIImageView *iv = [[UIImageView alloc] initWithImage:[UIImage systemImageNamed:symbol]];
    iv.translatesAutoresizingMaskIntoConstraints = NO;
    iv.tintColor = color;
    iv.contentMode = UIViewContentModeScaleAspectFit;
    [iconTile addSubview:iv];

    UILabel *t = HBLabel(title, [UIFont systemFontOfSize:15 weight:UIFontWeightBold], [UIColor labelColor]);
    t.translatesAutoresizingMaskIntoConstraints = NO;
    [head addSubview:t];
    UILabel *s = HBLabel(subtitle, [UIFont systemFontOfSize:10.5 weight:UIFontWeightRegular], [UIColor secondaryLabelColor]);
    s.translatesAutoresizingMaskIntoConstraints = NO;
    s.numberOfLines = 2;
    s.hidden = subtitle.length == 0;
    [head addSubview:s];

    [NSLayoutConstraint activateConstraints:@[
        [head.heightAnchor constraintGreaterThanOrEqualToConstant:52],
        [iconTile.leadingAnchor constraintEqualToAnchor:head.leadingAnchor constant:14],
        [iconTile.centerYAnchor constraintEqualToAnchor:head.centerYAnchor],
        [iconTile.widthAnchor constraintEqualToConstant:30],
        [iconTile.heightAnchor constraintEqualToConstant:30],
        [iv.leadingAnchor constraintEqualToAnchor:iconTile.leadingAnchor constant:6],
        [iv.trailingAnchor constraintEqualToAnchor:iconTile.trailingAnchor constant:-6],
        [iv.topAnchor constraintEqualToAnchor:iconTile.topAnchor constant:6],
        [iv.bottomAnchor constraintEqualToAnchor:iconTile.bottomAnchor constant:-6],
        [t.leadingAnchor constraintEqualToAnchor:iconTile.trailingAnchor constant:10],
        [t.topAnchor constraintEqualToAnchor:head.topAnchor constant:11],
        [t.trailingAnchor constraintEqualToAnchor:head.trailingAnchor constant:-14],
        [s.leadingAnchor constraintEqualToAnchor:t.leadingAnchor],
        [s.topAnchor constraintEqualToAnchor:t.bottomAnchor constant:0],
        [s.trailingAnchor constraintEqualToAnchor:t.trailingAnchor],
        [s.bottomAnchor constraintLessThanOrEqualToAnchor:head.bottomAnchor constant:-9],
    ]];
    if (!subtitle.length) {
        [t.centerYAnchor constraintEqualToAnchor:head.centerYAnchor].active = YES;
    }

    [v addArrangedSubview:head];
    for (UIView *r in rows) [v addArrangedSubview:r];

    UIView *bottom = [[UIView alloc] init];
    [bottom.heightAnchor constraintEqualToConstant:8].active = YES;
    [v addArrangedSubview:bottom];

    [NSLayoutConstraint activateConstraints:@[
        [v.leadingAnchor constraintEqualToAnchor:card.leadingAnchor],
        [v.trailingAnchor constraintEqualToAnchor:card.trailingAnchor],
        [v.topAnchor constraintEqualToAnchor:card.topAnchor],
        [v.bottomAnchor constraintEqualToAnchor:card.bottomAnchor],
    ]];
    return card;
}

- (void)buildHeader {
    self.header = [self headerView];
    [self.view addSubview:self.header];
    [NSLayoutConstraint activateConstraints:@[
        [self.header.leadingAnchor constraintEqualToAnchor:self.view.leadingAnchor constant:16],
        [self.header.trailingAnchor constraintEqualToAnchor:self.view.trailingAnchor constant:-16],
        [self.header.topAnchor constraintEqualToAnchor:self.view.safeAreaLayoutGuide.topAnchor constant:10],
    ]];
}

- (void)buildCards {
    // 输入框不再写死 170/176 宽，避免窄屏把内容顶出卡片；只给上限，余下由行内自适应。
    [self.urlField.widthAnchor constraintLessThanOrEqualToConstant:190].active = YES;
    [self.codeField.widthAnchor constraintEqualToConstant:58].active = YES;
    [self.groupField.widthAnchor constraintLessThanOrEqualToConstant:190].active = YES;
    [self.mahjongGroupField.widthAnchor constraintLessThanOrEqualToConstant:190].active = YES;

    self.tokenLabel = HBLabel(@"未获取", [UIFont systemFontOfSize:11 weight:UIFontWeightSemibold],
                              [UIColor systemOrangeColor]);
    self.tokenLabel.textAlignment = NSTextAlignmentRight;
    self.tokenLabel.lineBreakMode = NSLineBreakByTruncatingTail;

    UIView *tokenRow = [self rowWithSymbol:@"key.fill" color:HBPanelColor(0x2F6BFF)
                                     title:@"机器人令牌" right:self.tokenLabel action:@selector(fetchToken)];
    UIView *fetchRow = [self rowWithSymbol:@"arrow.triangle.2.circlepath" color:HBPanelColor(0x2F6BFF)
                                      title:@"用只读码获取 / 更新" right:nil action:@selector(fetchToken)];
    [self.stack addArrangedSubview:[self cardWithSymbol:@"server.rack" color:HBPanelColor(0x2F6BFF)
                                                  title:@"服务器接入"
                                               subtitle:@"只填后台「只读接入」的 4 位码"
                                                   rows:@[
        [self rowWithSymbol:@"server.rack" color:HBPanelColor(0x2F6BFF) title:@"服务器地址" right:self.urlField action:nil],
        [self rowWithSymbol:@"number" color:HBPanelColor(0x2F6BFF) title:@"只读接入码" right:self.codeField action:nil],
        tokenRow, fetchRow
    ]]];

    self.houseSummaryLabel = HBLabel(@"正在读取房源群…",
                                     [UIFont systemFontOfSize:11.5 weight:UIFontWeightSemibold],
                                     [UIColor secondaryLabelColor]);
    self.houseSummaryLabel.textAlignment = NSTextAlignmentRight;
    self.houseSummaryLabel.numberOfLines = 2;
    self.houseSummaryLabel.lineBreakMode = NSLineBreakByTruncatingTail;
    [self.houseSummaryLabel.widthAnchor constraintLessThanOrEqualToConstant:205].active = YES;
    UIView *houseSummaryRow = [self rowWithSymbol:@"person.3.fill" color:HBPanelColor(0x0EA5E9)
                                           title:@"当前群" right:self.houseSummaryLabel action:nil];

    UIView *grabRow = [self rowWithSymbol:@"scope" color:HBPanelColor(0x0EA5E9)
                                     title:@"重新抓取当前群" right:nil action:@selector(grabGroup)];
    UIView *copyRow = [self rowWithSymbol:@"doc.on.doc" color:HBPanelColor(0x0EA5E9)
                                     title:@"复制当前群 ID" right:nil action:@selector(copyGroupID)];
    UIView *sendTestRow = [self rowWithSymbol:@"paperplane.fill" color:HBPanelColor(0x0EA5E9)
                                         title:@"发一条测试消息到群" right:nil action:@selector(sendGroupTest)];
    [self.stack addArrangedSubview:[self cardWithSymbol:@"person.3.fill" color:HBPanelColor(0x0EA5E9)
                                                  title:@"房源播报群（自动同步后台）"
                                               subtitle:@"显示群名和群号尾号；在目标群打开本页点「重新抓取当前群」即可写回后台"
                                                   rows:@[
        houseSummaryRow,
        [self rowWithSymbol:@"number" color:HBPanelColor(0x0EA5E9) title:@"群 ID（高级/手工）" right:self.groupField action:nil],
        grabRow, copyRow, sendTestRow
    ]]];
    [self refreshHouseSummary];

    UIView *mjGrabRow = [self rowWithSymbol:@"scope" color:HBPanelColor(0xF97316)
                                     title:@"抓当前群 → 设为麻将播报群" right:nil action:@selector(grabMahjongGroup)];
    UIView *mjTestRow = [self rowWithSymbol:@"paperplane.fill" color:HBPanelColor(0xF97316)
                                      title:@"测试发一条到麻将群" right:nil action:@selector(sendMahjongTest)];
    [self.stack addArrangedSubview:[self cardWithSymbol:@"trophy.fill" color:HBPanelColor(0xF97316)
                                                  title:@"麻将播报群"
                                               subtitle:@"麻将战绩由服务器自动发到这个群；不改房号，所有房间都发这里"
                                                   rows:@[
        [self rowWithSymbol:@"person.3.fill" color:HBPanelColor(0xF97316) title:@"群 ID" right:self.mahjongGroupField action:nil],
        mjGrabRow, mjTestRow
    ]]];

    UIView *bindHintRow = [self rowWithSymbol:@"person.crop.circle.badge.plus" color:HBPanelColor(0x8B5CF6)
                                        title:@"用户私聊发送「绑定」即可接个人通知" right:nil action:nil];
    UIView *adminHintRow = [self rowWithSymbol:@"person.badge.key.fill" color:HBPanelColor(0x8B5CF6)
                                         title:@"管理员私聊发「菜单」查看全局指令" right:nil action:nil];
    [self.stack addArrangedSubview:[self cardWithSymbol:@"link.badge.plus" color:HBPanelColor(0x8B5CF6)
                                                  title:@"微信绑定"
                                               subtitle:@"房源动态只发播报群；电表、经营、待办、系统通知私聊给绑定用户；后台管理员自动开启管理员指令"
                                                   rows:@[bindHintRow, adminHintRow]]];

    self.rechargeLabel = HBLabel(@"尚未捕获", [UIFont systemFontOfSize:11 weight:UIFontWeightRegular], [UIColor secondaryLabelColor]);
    self.rechargeLabel.textAlignment = NSTextAlignmentRight;
    self.rechargeLabel.numberOfLines = 2;
    UIView *rechargeLastRow = [self rowWithSymbol:@"creditcard.fill" color:HBPanelColor(0xEC4899)
                                            title:@"最近捕获" right:self.rechargeLabel action:nil];
    UIView *rechargeBackfillRow = [self rowWithSymbol:@"clock.arrow.circlepath" color:HBPanelColor(0xEC4899)
                                                title:@"补抓当前公众号历史" right:nil action:@selector(backfillRecharge)];
    UIView *rechargeHintRow = [self rowWithSymbol:@"info.circle.fill" color:HBPanelColor(0xEC4899)
                                              title:@"先打开「米兰公馆」公众号聊天，再回来点补抓" right:nil action:nil];
    [self.stack addArrangedSubview:[self cardWithSymbol:@"envelope.badge.fill" color:HBPanelColor(0xEC4899)
                                                  title:@"公众号充值捕获"
                                               subtitle:@"只识别 gh_ 公众号的「充值成功通知」；不读群聊、不碰其他聊天"
                                                   rows:@[rechargeLastRow, rechargeBackfillRow, rechargeHintRow]]];

    UIView *enabledRow = [self rowWithSymbol:@"power" color:HBPanelColor(0x10B981)
                                        title:@"机器人总开关" right:self.enabledSwitch action:nil];
    UIView *keepRow = [self rowWithSymbol:@"heart.fill" color:HBPanelColor(0x10B981)
                                     title:@"后台保活" right:self.keepAliveSwitch action:nil];
    UIView *dogRow = [self rowWithSymbol:@"shield.fill" color:HBPanelColor(0x10B981)
                                    title:@"看门狗" right:self.watchdogSwitch action:nil];
    [self.stack addArrangedSubview:[self cardWithSymbol:@"power" color:HBPanelColor(0x10B981)
                                                  title:@"运行开关"
                                               subtitle:@"保活让微信切后台后继续跑；看门狗每 30 秒检查拉取线程"
                                                   rows:@[enabledRow, keepRow, dogRow]]];

    UIView *serverTestRow = [self rowWithSymbol:@"bolt.fill" color:HBPanelColor(0xF59E0B)
                                           title:@"服务器测试推送" right:nil action:@selector(serverTest)];
    UIView *refreshRow = [self rowWithSymbol:@"arrow.clockwise" color:HBPanelColor(0xF59E0B)
                                        title:@"刷新连接状态" right:nil action:@selector(refreshStatus)];
    UIView *logRow = [self rowWithSymbol:@"doc.text.fill" color:HBPanelColor(0xF59E0B)
                                   title:@"导出日志" right:nil action:@selector(exportLog)];
    UIView *summaryBox = [self statusBox];
    [self.stack addArrangedSubview:[self cardWithSymbol:@"stethoscope" color:HBPanelColor(0xF59E0B)
                                                  title:@"测试与诊断"
                                               subtitle:@"服务器测试只入队；群播报和个人私聊都由这台手机完成"
                                                   rows:@[serverTestRow, refreshRow, logRow, summaryBox]]];

    UILabel *ver = HBLabel([@"HBWxRobot " stringByAppendingString:kVersion],
                            [UIFont systemFontOfSize:10 weight:UIFontWeightRegular],
                            [UIColor tertiaryLabelColor]);
    ver.textAlignment = NSTextAlignmentCenter;
    [self.stack addArrangedSubview:ver];
}

- (void)updateStatusUI {
    self.statusLabel.text = [NSString stringWithFormat:@"  %@  ", self.statusLine ?: @""];
    self.statusLabel.textAlignment = NSTextAlignmentCenter;
    NSString *token = HBStr(kToken);
    if (token.length) {
        self.tokenLabel.text = [NSString stringWithFormat:@"已下发 %@…", [token substringToIndex:MIN(6, token.length)]];
        self.tokenLabel.textColor = [UIColor systemGreenColor];
    } else {
        self.tokenLabel.text = @"未获取";
        self.tokenLabel.textColor = [UIColor systemOrangeColor];
    }
}

- (void)setStatus:(NSString *)text {
    self.statusLine = text ?: @"";
    [self updateStatusUI];
}

- (BOOL)textField:(UITextField *)textField shouldChangeCharactersInRange:(NSRange)range replacementString:(NSString *)string {
    if (textField == self.codeField) {
        NSString *next = [textField.text stringByReplacingCharactersInRange:range withString:string];
        if (next.length > 4) return NO;
        NSCharacterSet *bad = [[NSCharacterSet decimalDigitCharacterSet] invertedSet];
        if ([next rangeOfCharacterFromSet:bad].location != NSNotFound) return NO;
    }
    return YES;
}

- (void)enabledChanged:(UISwitch *)s {
    HBBoolSet(kEnabled, s.on);
    [HBWxRobotCore.shared refreshRuntime];
}

- (void)keepAliveChanged:(UISwitch *)s {
    HBBoolSet(kKeepAlive, s.on);
    [HBWxRobotCore.shared refreshRuntime];
}

- (void)watchdogChanged:(UISwitch *)s {
    HBBoolSet(kWatchdog, s.on);
}

- (void)fetchToken {
    [self saveConfig];
    NSString *base = HBTrimSlash(self.urlField.text ?: @"");
    NSString *code = [self.codeField.text stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (code.length != 4) { [self setStatus:@"只读码是 4 位数字，先填对再获取"]; HBToast(@"只读码是 4 位数字"); return; }
    [self setStatus:@"正在用只读码换令牌…"];
    HBFetchToken(base, code, ^(NSString *token, NSString *error) {
        if (token.length) {
            HBSetStr(kToken, token);
            HBBoolSet(kEnabled, YES);
            self.enabledSwitch.on = YES;
            [self setStatus:@"令牌已下发，机器人已开启"];
            [HBWxRobotCore.shared refreshRuntime];
            HBToast(@"令牌已下发，机器人已开启");
        } else {
            [self setStatus:error ?: @"获取失败"];
        }
    });
}

- (void)refreshHouseSummary {
    if (!self.houseSummaryLabel) return;
    NSString *g = [self.groupField.text stringByTrimmingCharactersInSet:
                   [NSCharacterSet whitespaceAndNewlineCharacterSet]] ?: @"";
    if (!g.length) {
        self.houseSummaryLabel.text = @"未设置，点下方重新抓取";
        self.houseSummaryLabel.textColor = [UIColor secondaryLabelColor];
        return;
    }
    if (![g hasSuffix:@"@chatroom"]) {
        self.houseSummaryLabel.text = @"群 ID 格式不对，应以 @chatroom 结尾";
        self.houseSummaryLabel.textColor = [UIColor systemRedColor];
        return;
    }
    NSString *tail = HBGroupTail(g);
    if (!HBFeatureOn(@"groupCard")) {
        self.houseSummaryLabel.text = @"云端已关闭群设置卡片，请手填群 ID";
        self.houseSummaryLabel.textColor = [UIColor secondaryLabelColor];
        return;
    }
    if (self.houseGroupName.length) {
        self.houseSummaryLabel.text = [NSString stringWithFormat:@"%@\n群号尾 %@",
                                       self.houseGroupName, tail];
    } else {
        self.houseSummaryLabel.text = [NSString stringWithFormat:@"群号尾 %@", tail];
    }
    self.houseSummaryLabel.textColor = [UIColor secondaryLabelColor];
}

- (void)loadHouseGroup {
    if (![HBStr(kToken) length]) return;
    HBBindHTTP(@"GET", @"/api/robot/house/group", nil,
               ^(NSDictionary *obj, NSString *error) {
        if (error) return;
        NSString *g = obj[@"groupId"];
        if ([g isKindOfClass:[NSString class]] && [g hasSuffix:@"@chatroom"]) {
            // 服务器是权威：后端已有房源群时，插件面板直接显示服务器值。
            self.groupField.text = g;
            HBSetStr(kGroupID, g);
        }
        NSString *name = obj[@"groupName"];
        self.houseGroupName = [name isKindOfClass:[NSString class]] ? name : @"";
        [self refreshHouseSummary];
    });
}

- (void)syncHouseGroup:(NSString *)group name:(NSString *)name {
    if (![group hasSuffix:@"@chatroom"]) return;
    NSMutableDictionary *body = [@{@"groupId": group} mutableCopy];
    if ([name isKindOfClass:[NSString class]] && name.length) body[@"groupName"] = name;
    HBBindHTTP(@"POST", @"/api/robot/house/group", body,
               ^(NSDictionary *obj, NSString *error) {
        if (error) {
            [self setStatus:[@"房源群已存本机，同步服务器失败：" stringByAppendingString:error]];
            return;
        }
        NSString *savedName = obj[@"groupName"];
        if ([savedName isKindOfClass:[NSString class]] && savedName.length) {
            self.houseGroupName = savedName;
        }
        [self refreshHouseSummary];
        [self setStatus:[@"房源群已同步服务器：" stringByAppendingString:group]];
    });
}

- (void)loadMahjongGroup {
    if (![HBStr(kToken) length]) return;
    HBBindHTTP(@"GET", @"/api/robot/mahjong/group", nil,
               ^(NSDictionary *obj, NSString *error) {
        if (error) return;
        NSString *g = obj[@"groupId"];
        if ([g isKindOfClass:[NSString class]] && [g hasSuffix:@"@chatroom"]) {
            self.mahjongGroupField.text = g;
        }
    });
}

- (void)grabMahjongGroup {
    NSString *g = HBFindChatUsr();
    if (![g hasSuffix:@"@chatroom"]) g = HBStr(kLastGroup);
    if (![g hasSuffix:@"@chatroom"]) g = HBStr(kLastChat);
    if (![g hasSuffix:@"@chatroom"]) {
        [self setStatus:@"没抓到群：先打开麻将群，再回来点"];
        HBToast(@"先打开麻将群，或在麻将群发一条消息");
        return;
    }
    self.mahjongGroupField.text = g;
    [self setStatus:@"正在保存麻将播报群…"];
    HBBindHTTP(@"POST", @"/api/robot/mahjong/group", @{@"groupId": g},
               ^(NSDictionary *obj, NSString *error) {
        if (error) {
            [self setStatus:[@"保存麻将群失败：" stringByAppendingString:error]];
            return;
        }
        [self setStatus:[@"已设为麻将播报群：" stringByAppendingString:g]];
        HBToast(@"麻将播报群已保存到服务器");
    });
}

- (void)sendMahjongTest {
    [self setStatus:@"正在提交麻将测试…"];
    HBBindHTTP(@"POST", @"/api/robot/mahjong/test", @{},
               ^(NSDictionary *obj, NSString *error) {
        NSString *msg = obj[@"message"];
        if (![msg isKindOfClass:[NSString class]] || !msg.length) msg = error ?: @"已提交";
        [self setStatus:msg];
    });
}

- (void)grabGroup {
    NSString *g = HBFindChatUsr();
    HBLog(@"抓群：live=%@ lastGroup=%@ lastChat=%@", g, HBStr(kLastGroup), HBStr(kLastChat));
    if (![g hasSuffix:@"@chatroom"]) g = HBStr(kLastGroup);
    if (![g hasSuffix:@"@chatroom"]) g = HBStr(kLastChat);
    if (![g hasSuffix:@"@chatroom"]) {
        [self setStatus:@"没抓到群：先在目标群发一条消息，再回来点"];
        HBToast(@"没抓到群。先在目标群发一条消息或打开目标群，再回来点。");
        return;
    }
    self.groupField.text = g;
    HBSetStr(kGroupID, g);
    NSString *name = HBContactName(g) ?: @"";
    if (name.length) self.houseGroupName = name;
    [self refreshHouseSummary];
    [self setStatus:[@"已抓到房源群，正在同步服务器：" stringByAppendingString:g]];
    [self syncHouseGroup:g name:name];
}

- (void)copyGroupID {
    NSString *g = HBFindChatUsr();
    if (![g hasSuffix:@"@chatroom"]) g = HBStr(kLastGroup);
    if (![g hasSuffix:@"@chatroom"]) g = HBStr(kLastChat);
    if (![g hasSuffix:@"@chatroom"]) {
        [self setStatus:@"没抓到群，先在目标群打开一次"];
        HBToast(@"没抓到群，先在目标群打开一次");
        return;
    }
    [UIPasteboard generalPasteboard].string = g;
    self.groupField.text = g;
    HBSetStr(kGroupID, g);
    NSString *name = HBContactName(g) ?: @"";
    if (name.length) self.houseGroupName = name;
    [self refreshHouseSummary];
    [self syncHouseGroup:g name:name];
    [self setStatus:[@"已复制并同步房源群 ID：" stringByAppendingString:g]];
    HBToast(@"群 ID 已复制，并已同步到服务器");
}

- (void)sendGroupTest {
    [self saveConfig];
    if (![HBStr(kGroupID) hasSuffix:@"@chatroom"]) {
        [self setStatus:@"还没抓到群 ID，不能发群"];
        HBToast(@"先抓当前群");
        return;
    }
    [HBWxRobotCore.shared sendTest];
    [self setStatus:@"已请求发一条测试消息到群"];
}

- (void)serverTest {
    [self setStatus:@"正在提交服务器测试…"];
    HBPostServerTest(^(BOOL ok, NSString *message) {
        [self setStatus:message ?: (ok ? @"已入队" : @"失败")];
    });
}

- (void)refreshRechargeUI {
    NSString *last = HBStr(kLastRecharge);
    self.rechargeLabel.text = last.length ? last : @"尚未捕获";
}

- (void)backfillRecharge {
    NSString *from = HBStr(kLastGh);
    if (![from hasPrefix:@"gh_"]) {
        [self setStatus:@"先打开米兰公馆公众号聊天，再点补抓"];
        HBToast(@"请先打开公众号聊天");
        return;
    }
    [self setStatus:@"正在扫描该公众号历史消息…"];
    HBRechargeBackfill(from, ^(NSUInteger found, NSUInteger scanned, NSString *error) {
        if (error.length) {
            [self setStatus:error];
            HBToast(error);
            return;
        }
        NSString *line = found
            ? [NSString stringWithFormat:@"补抓完成：%lu 条充值，扫描 %lu 条消息", (unsigned long)found, (unsigned long)scanned]
            : [NSString stringWithFormat:@"没有新的充值记录（扫描 %lu 条）", (unsigned long)scanned];
        [self setStatus:line];
        [self refreshRechargeUI];
        HBToast(line);
    });
}

- (void)refreshStatus {
    [self setStatus:@"正在刷新连接状态…"];
    HBRefreshHealth(^(NSDictionary *info, NSString *error) {
        if (error) {
            [self setStatus:error];
            return;
        }
        self.summaryLabel.text = [NSString stringWithFormat:@"队列 %@ 条 · 待发 %@ · 已发 %@",
                                   info[@"total"] ?: @0, info[@"pending"] ?: @0, info[@"delivered"] ?: @0];
        [self setStatus:[NSString stringWithFormat:@"队列 %@ 条 · 待发 %@ · 已发 %@",
                          info[@"total"] ?: @0, info[@"pending"] ?: @0, info[@"delivered"] ?: @0]];
        HBSetStr(kServerInfo, self.statusLine);
    });
}

- (void)exportLog {
    HBExportLog();
}

@end

static void HBShowPanel(void) {
    dispatch_async(dispatch_get_main_queue(), ^{
        UIViewController *top = HBTopVC();
        if (!top) return;
        [top presentViewController:HBNav([[HBWxRobotPanelController alloc] init]) animated:YES completion:nil];
    });
}

#pragma mark - 「+」面板格子（与旧房源库插件错开）

static UIImage *HBRobotTileIcon(CGFloat side) {
    UIGraphicsImageRenderer *r = [[UIGraphicsImageRenderer alloc] initWithSize:CGSizeMake(side, side)];
    return [r imageWithActions:^(UIGraphicsImageRendererContext *ctx) {
        CGContextRef c = ctx.CGContext;
        CGRect rect = CGRectMake(0, 0, side, side);
        UIBezierPath *p = [UIBezierPath bezierPathWithRoundedRect:rect cornerRadius:side * 0.24];
        [p addClip];
        CGColorSpaceRef space = CGColorSpaceCreateDeviceRGB();
        NSArray *colors = @[(id)HBPanelColor(0x2F6BFF).CGColor, (id)HBPanelColor(0x7A4CFF).CGColor];
        CGGradientRef g = CGGradientCreateWithColors(space, (__bridge CFArrayRef)colors, NULL);
        CGContextDrawLinearGradient(c, g, CGPointMake(0, 0), CGPointMake(side, side), 0);
        CGGradientRelease(g); CGColorSpaceRelease(space);
        UIImage *sym = [[UIImage systemImageNamed:@"cpu"] imageWithTintColor:[UIColor whiteColor]
                                                              renderingMode:UIImageRenderingModeAlwaysOriginal];
        CGFloat inset = side * 0.26;
        [sym drawInRect:CGRectInset(rect, inset, inset)];
    }];
}

@interface HBRobotTileTarget : NSObject
+ (instancetype)shared;
- (void)tapped;
@end

@implementation HBRobotTileTarget
+ (instancetype)shared {
    static HBRobotTileTarget *t = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ t = [[HBRobotTileTarget alloc] init]; });
    return t;
}
- (void)tapped { HBShowPanel(); }
@end

static UIView *HBRobotTileView(void) {
    CGFloat w = 62, icon = 56;
    UIView *v = [[UIView alloc] initWithFrame:CGRectMake(0, 0, w, icon + 24)];
    v.backgroundColor = [UIColor clearColor];

    UIImageView *iv = [[UIImageView alloc] initWithFrame:CGRectMake((w - icon) / 2.0, 0, icon, icon)];
    iv.image = HBRobotTileIcon(icon * 2);
    iv.layer.cornerRadius = icon * 0.24;
    iv.clipsToBounds = YES;
    iv.userInteractionEnabled = NO;
    [v addSubview:iv];

    UILabel *l = [[UILabel alloc] initWithFrame:CGRectMake(-10, icon + 4, w + 20, 18)];
    l.text = @"推送机器人";
    l.font = [UIFont systemFontOfSize:11];
    l.textAlignment = NSTextAlignmentCenter;
    l.textColor = [UIColor colorWithWhite:0.35 alpha:1];
    [v addSubview:l];

    UITapGestureRecognizer *tap = [[UITapGestureRecognizer alloc] initWithTarget:[HBRobotTileTarget shared]
                                                                           action:@selector(tapped)];
    [v addGestureRecognizer:tap];
    v.userInteractionEnabled = YES;
    return v;
}

static BOOL HBOldListingPresent(void) {
    return NSClassFromString(@"HBListingPanelController") != Nil;
}

%hook SelectAttachmentViewController

- (NSInteger)numberOfAttachment {
    return %orig + 1;
}

- (id)viewForAttachmentAtIndex:(NSUInteger)idx {
    NSInteger n = ((NSInteger (*)(id, SEL))objc_msgSend)(self, sel_registerName("numberOfAttachment"));
    if (HBOldListingPresent()) {
        if (n >= 2 && (NSInteger)idx == n - 2) return HBRobotTileView();
    } else if (n >= 1 && (NSInteger)idx == n - 1) {
        return HBRobotTileView();
    }
    return %orig;
}

- (void)OnAttachmentClicked:(NSUInteger)idx {
    NSInteger n = ((NSInteger (*)(id, SEL))objc_msgSend)(self, sel_registerName("numberOfAttachment"));
    if (HBOldListingPresent()) {
        if (n >= 2 && (NSInteger)idx == n - 2) { HBShowPanel(); return; }
    } else if (n >= 1 && (NSInteger)idx == n - 1) {
        HBShowPanel(); return;
    }
    %orig;
}

%end

#pragma mark - 收纳插件登记（AnyiWCPluginsMgr）

static BOOL HBRobotBoxDone = NO;
static NSInteger HBRobotBoxTries = 0;

static BOOL HBRobotBoxListed(id mgr) {
    SEL selPlugins = NSSelectorFromString(@"plugins");
    if (![mgr respondsToSelector:selPlugins]) return YES;
    NSArray *arr = ((id (*)(id, SEL))objc_msgSend)(mgr, selPlugins);
    if (![arr isKindOfClass:[NSArray class]]) return NO;
    for (id m in arr) {
        id ident = [m valueForKey:@"identifier"];
        if ([ident isKindOfClass:[NSString class]] && [ident isEqualToString:@"com.hb.wxrobot"]) return YES;
    }
    return NO;
}

static void HBRobotBoxRegister(void) {
    if (HBRobotBoxDone || HBRobotBoxTries > 8) return;
    HBRobotBoxTries++;
    @try {
        Class mgrCls = NSClassFromString(@"AnyiWCPluginsMgr");
        if (!mgrCls) {
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
                HBRobotBoxRegister();
            });
            return;
        }
        id mgr = ((id (*)(id, SEL))objc_msgSend)((id)mgrCls, NSSelectorFromString(@"sharedInstance"));
        if (!mgr) return;

        NSString *ctrlName = NSStringFromClass([HBWxRobotPanelController class]);
        Class modelCls = NSClassFromString(@"AnyiWCPluginModel");
        SEL selEntry = NSSelectorFromString(@"registerPluginForCustomEntry:");
        SEL sel7 = NSSelectorFromString(@"registerControllerWithTitle:version:summary:identifier:primaryColorHex:secondaryColorHex:controller:");
        SEL sel3 = NSSelectorFromString(@"registerControllerWithTitle:version:controller:");

        if (modelCls && [mgr respondsToSelector:selEntry]) {
            id model = ((id (*)(id, SEL))objc_msgSend)((id)[modelCls alloc], NSSelectorFromString(@"init"));
            HBSet(model, @"title", @"微信推送机器人");
            HBSet(model, @"version", kVersion);
            HBSet(model, @"summary", @"公寓管家服务器推送自动转发到微信群");
            HBSet(model, @"author", @"房东本人");
            HBSet(model, @"identifier", @"com.hb.wxrobot");
            HBSet(model, @"primaryColorHex", @"#2F6BFF");
            HBSet(model, @"secondaryColorHex", @"#E8EFFF");
            HBSet(model, @"controller", ctrlName);
            HBSet(model, @"key", @"com.hb.wxrobot");
            HBSet(model, @"isController", @YES);
            ((void (*)(id, SEL, id))objc_msgSend)(mgr, selEntry, model);
            HBRobotBoxDone = HBRobotBoxListed(mgr);
            HBLog(@"插件箱：机器人 custom entry 提交，命中=%@", HBRobotBoxDone ? @"是" : @"否");
        }

        if (!HBRobotBoxDone && [mgr respondsToSelector:sel7]) {
            ((void (*)(id, SEL, id, id, id, id, id, id, id))objc_msgSend)(mgr, sel7,
                @"微信推送机器人", kVersion, @"公寓管家服务器推送自动转发到微信群",
                @"com.hb.wxrobot", @"#2F6BFF", @"#E8EFFF", ctrlName);
            HBRobotBoxDone = HBRobotBoxListed(mgr);
            HBLog(@"插件箱：机器人 controller 接口提交，命中=%@", HBRobotBoxDone ? @"是" : @"否");
        }

        if (!HBRobotBoxDone && [mgr respondsToSelector:sel3]) {
            ((void (*)(id, SEL, id, id, id))objc_msgSend)(mgr, sel3, @"微信推送机器人", kVersion, ctrlName);
            HBRobotBoxDone = HBRobotBoxListed(mgr);
            HBLog(@"插件箱：机器人简易接口提交，命中=%@", HBRobotBoxDone ? @"是" : @"否");
        }
    } @catch (NSException *e) {
        HBLog(@"机器人插件箱登记异常：%@", e.reason);
    }
    if (!HBRobotBoxDone && HBRobotBoxTries <= 8) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
            HBRobotBoxRegister();
        });
    }
}

static void HBBindHTTP(NSString *method, NSString *path, NSDictionary *body,
                       void (^done)(NSDictionary *obj, NSString *error)) {
    NSString *base = HBTrimSlash(HBStr(kBaseURL));
    NSString *token = HBStr(kToken);
    if (!base.length || !token.length) { done(nil, @"先填服务器地址并获取令牌"); return; }
    NSURL *url = [NSURL URLWithString:[base stringByAppendingString:path]];
    if (!url) { done(nil, @"服务器地址格式不对"); return; }
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:url];
    req.HTTPMethod = method;
    req.timeoutInterval = 10;
    [req setValue:@"application/json" forHTTPHeaderField:@"Content-Type"];
    [req setValue:[@"Bearer " stringByAppendingString:token] forHTTPHeaderField:@"Authorization"];
    if (body) req.HTTPBody = [NSJSONSerialization dataWithJSONObject:body options:0 error:nil];
    [[[NSURLSession sharedSession] dataTaskWithRequest:req completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
        dispatch_async(dispatch_get_main_queue(), ^{
            if (err) { done(nil, [@"网络失败：" stringByAppendingString:err.localizedDescription]); return; }
            NSInteger code = [(NSHTTPURLResponse *)resp statusCode];
            id obj = data.length ? [NSJSONSerialization JSONObjectWithData:data options:0 error:nil] : nil;
            if (![obj isKindOfClass:[NSDictionary class]]) {
                done(nil, [NSString stringWithFormat:@"服务返回异常 HTTP %ld", (long)code]);
                return;
            }
            if (code != 200) {
                NSString *msg = obj[@"message"] ?: obj[@"error"];
                done(obj, msg.length ? msg : [NSString stringWithFormat:@"HTTP %ld", (long)code]);
                return;
            }
            done(obj, nil);
        });
    }] resume];
}

// ---- 米兰公馆充值捕获（公众号模板消息 → 服务器总库） ----
static NSString *HBRechargeUnescape(NSString *raw) {
    NSString *s = raw ?: @"";
    s = [s stringByReplacingOccurrencesOfString:@"&lt;" withString:@"<"];
    s = [s stringByReplacingOccurrencesOfString:@"&gt;" withString:@">"];
    s = [s stringByReplacingOccurrencesOfString:@"&quot;" withString:@"\""];
    s = [s stringByReplacingOccurrencesOfString:@"&#39;" withString:@"'"];
    s = [s stringByReplacingOccurrencesOfString:@"&amp;" withString:@"&"];
    return s;
}

static NSString *HBRechargeFirst(NSString *text, NSString *pattern) {
    if (!text.length || !pattern.length) return @"";
    NSError *err = nil;
    NSRegularExpression *re = [NSRegularExpression regularExpressionWithPattern:pattern
                                        options:NSRegularExpressionCaseInsensitive error:&err];
    if (!re || err) return @"";
    NSTextCheckingResult *m = [re firstMatchInString:text options:0 range:NSMakeRange(0, text.length)];
    if (!m || m.numberOfRanges < 2) return @"";
    NSRange r = [m rangeAtIndex:1];
    if (r.location == NSNotFound || r.length == 0) return @"";
    return [text substringWithRange:r];
}

static NSDictionary *HBRechargeParse(NSString *from, NSString *content) {
    if (![from isKindOfClass:[NSString class]] || ![from hasPrefix:@"gh_"]) return nil;
    if (![content isKindOfClass:[NSString class]] || !content.length) return nil;
    NSString *text = HBRechargeUnescape(content);
    if (!([text containsString:@"充值成功"] || [text containsString:@"充值到账"] ||
          [text containsString:@"充值成功通知"])) return nil;
    NSString *uid = HBRechargeFirst(text, @"(?:房源地址|户号|电表号|电表)[^0-9]{0,60}(0[12][0-9]{4})");
    if (!uid.length) uid = HBRechargeFirst(text, @"\\b(0[12][0-9]{4})\\b");
    NSString *amount = HBRechargeFirst(text, @"(?:充值金额|到账金额|金额)[^0-9]{0,60}([0-9]+(?:\\.[0-9]+)?)");
    if (!amount.length) amount = HBRechargeFirst(text, @"([0-9]+(?:\\.[0-9]+)?)\\s*元");
    NSString *order = HBRechargeFirst(text, @"(?:交易单号|订单号|单号)[^A-Za-z0-9]{0,80}([A-Za-z0-9]{6,})");
    if (!order.length) order = HBRechargeFirst(text, @"\\b(KDE[0-9]{6,})\\b");
    if (!order.length) order = HBRechargeFirst(text, @"\\b([0-9]{12,})\\b");
    NSString *paid = HBRechargeFirst(text, @"(?:交易时间|充值时间|到账时间)[^0-9]{0,40}([0-9]{4}-[0-9]{1,2}-[0-9]{1,2}[^<\\n]{0,20})");
    if (!uid.length && !order.length) return nil;
    return @{
        @"uid": uid ?: @"",
        @"amount": @([amount doubleValue]),
        @"orderNo": order ?: @"",
        @"paidAt": paid ?: @"",
        @"raw": [text length] > 4000 ? [text substringToIndex:4000] : text,
        @"from": from ?: @"",
        @"capturedAt": @([[NSDate date] timeIntervalSince1970]),
    };
}

static BOOL HBRechargeHandle(NSString *from, NSString *content) {
    NSDictionary *item = HBRechargeParse(from, content);
    if (!item) return NO;
    HBRechargeEnqueue(item);
    return YES;
}

static void HBRechargeFlush(void) {
    NSArray *items = [HBDef() arrayForKey:kRechargePending] ?: @[];
    if (!items.count) return;
    if (!HBStr(kBaseURL).length || !HBStr(kToken).length) return;
    for (NSDictionary *item in items) {
        NSString *cid = item[@"clientId"] ?: @"";
        if (!cid.length) continue;
        HBBindHTTP(@"POST", @"/api/robot/recharge/report", item,
                   ^(NSDictionary *obj, NSString *error) {
            if (error) {
                HBLog(@"充值上报失败，留在待发队列：%@", error);
                return;
            }
            NSMutableArray *rest = [[HBDef() arrayForKey:kRechargePending] mutableCopy] ?: [NSMutableArray array];
            NSMutableArray *keep = [NSMutableArray array];
            for (NSDictionary *x in rest) {
                if (![x isKindOfClass:[NSDictionary class]]) continue;
                if (![x[@"clientId"] isEqual:cid]) [keep addObject:x];
            }
            [HBDef() setObject:keep forKey:kRechargePending];
            [HBDef() synchronize];
            HBLog(@"充值已上报服务器：uid=%@ order=%@ duplicate=%@",
                  obj[@"uid"] ?: @"", obj[@"orderNo"] ?: @"", obj[@"duplicate"] ?: @NO);
        });
    }
}

static BOOL HBRechargeStore(NSDictionary *item) {
    if (![item isKindOfClass:[NSDictionary class]]) return NO;
    NSMutableArray *arr = [[HBDef() arrayForKey:kRechargePending] mutableCopy] ?: [NSMutableArray array];
    NSString *order = item[@"orderNo"] ?: @"";
    for (NSDictionary *x in arr) {
        if ([x isKindOfClass:[NSDictionary class]] && order.length && [x[@"orderNo"] isEqual:order]) {
            HBLog(@"充值重复捕获，等待队列里已有同一订单：%@", order);
            return NO;
        }
    }
    NSMutableDictionary *m = [item mutableCopy];
    m[@"clientId"] = [[NSUUID UUID] UUIDString];
    [arr addObject:m];
    while (arr.count > 200) [arr removeObjectAtIndex:0];
    [HBDef() setObject:arr forKey:kRechargePending];
    [HBDef() setObject:[NSString stringWithFormat:@"%@ %@ %@", m[@"uid"] ?: @"", m[@"orderNo"] ?: @"", m[@"paidAt"] ?: m[@"capturedAt"] ?: @""]
                 forKey:kLastRecharge];
    [HBDef() synchronize];
    HBLog(@"捕获充值：uid=%@ amount=%@ order=%@ 待发=%lu",
          m[@"uid"] ?: @"", m[@"amount"] ?: @0, m[@"orderNo"] ?: @"", (unsigned long)arr.count);
    return YES;
}

static void HBRechargeEnqueue(NSDictionary *item) {
    if (HBRechargeStore(item)) HBRechargeFlush();
}

// 补抓当前公众号的历史消息：逐 localID 读取 CMessageWrap，只解析 gh_ 文本。
// 微信本地会话 ID 从 1 递增；连续 300 个空洞后停止，最多扫 3000 条。
static void HBRechargeBackfill(NSString *from, void (^done)(NSUInteger found, NSUInteger scanned, NSString *error)) {
    if (![from isKindOfClass:[NSString class]] || ![from hasPrefix:@"gh_"]) {
        if (done) done(0, 0, @"先打开米兰公馆公众号聊天");
        return;
    }
    id mgr = HBMessageMgr();
    SEL sel = NSSelectorFromString(@"GetMsg:LocalID:");
    if (!mgr || ![mgr respondsToSelector:sel]) {
        if (done) done(0, 0, @"当前微信版本不支持读取历史消息");
        return;
    }
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSUInteger found = 0, scanned = 0, misses = 0;
        BOOL any = NO;
        NSMutableArray *items = [NSMutableArray array];
        for (unsigned int i = 1; i <= 3000; i++) {
            @autoreleasepool {
                id wrap = nil;
                @try {
                    wrap = ((id (*)(id, SEL, id, unsigned int))objc_msgSend)(mgr, sel, from, i);
                } @catch (__unused NSException *e) { wrap = nil; }
                scanned++;
                if (!wrap) {
                    misses++;
                    if (misses >= 300 && (any || scanned >= 600)) break;
                    continue;
                }
                any = YES;
                misses = 0;
                NSString *content = nil, *fromUsr = from;
                @try {
                    id c = [wrap valueForKey:@"m_nsContent"];
                    if ([c isKindOfClass:[NSString class]]) content = c;
                    id f = [wrap valueForKey:@"m_nsFromUsr"];
                    if ([f isKindOfClass:[NSString class]] && [f length]) fromUsr = f;
                } @catch (__unused NSException *e) { }
                if (!content.length) continue;
                NSDictionary *item = HBRechargeParse(fromUsr, content);
                if (item) {
                    [items addObject:item];
                    found++;
                }
            }
        }
        // 先全部落待发队列，最后只发一轮请求，避免补抓几十条时刷接口。
        for (NSDictionary *item in items) HBRechargeStore(item);
        dispatch_async(dispatch_get_main_queue(), ^{
            HBRechargeFlush();
            if (done) done(found, scanned, nil);
        });
    });
}

static void HBRechargeHeartbeat(void) {
    NSArray *items = [HBDef() arrayForKey:kRechargePending] ?: @[];
    HBBindHTTP(@"POST", @"/api/robot/recharge/heartbeat",
               @{@"version": kVersion, @"pending": @(items.count),
                 @"last": HBStr(kLastRecharge) ?: @""},
               ^(NSDictionary *obj, NSString *error) {
        if (error) HBLog(@"充值心跳失败：%@", error);
    });
}

// 私聊文本统一入口：插件不再维护指令白名单，所有文本交给服务端判断。
// 服务端返回 reply 才发送；普通聊天返回 ignored，插件静默，不打扰聊天。
// 以后新增指令、菜单、权限、文案只改服务器，不需要重新编译插件。
static BOOL HBAdminCommand(NSString *from, NSString *content) {
    NSString *cmd = [content stringByTrimmingCharactersInSet:
                     [NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (!cmd.length || cmd.length > 400) return NO;
    if ([cmd hasPrefix:@"/"]) cmd = [cmd substringFromIndex:1];

    // 同一条私聊可能走两个 AsyncOnAddMsg 选择器，3 秒内同人同文只送一次。
    static NSMutableDictionary *lastAt = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{ lastAt = [NSMutableDictionary dictionary]; });
    NSString *key = [NSString stringWithFormat:@"%@|%@", from, cmd];
    NSDate *prev = lastAt[key];
    if (prev && [[NSDate date] timeIntervalSinceDate:prev] < 3.0) return YES;
    if (lastAt.count > 120) [lastAt removeAllObjects];
    lastAt[key] = [NSDate date];

    HBBindHTTP(@"POST", @"/api/robot/command",
               @{@"wxid": from, @"wxName": @"", @"text": cmd},
               ^(NSDictionary *obj, NSString *error) {
        if (error || ![obj isKindOfClass:[NSDictionary class]]) {
            // 服务器不可用时不在每条日常聊天后面刷错误；指令失败可重发。
            HBLog(@"私聊指令服务暂时不可用：%@", error ?: @"bad response");
            return;
        }
        if ([obj[@"ignored"] boolValue]) return;
        NSString *reply = obj[@"reply"];
        if ([reply isKindOfClass:[NSString class]] && reply.length) {
            HBSendLongText(from, reply);
        }
    });
    return YES;
}

// 私聊指令：绑定 / 解绑 / 我的绑定。只处理好友私聊文本，群里发的不理。
static BOOL HBBindCommand(NSString *from, NSString *content) {
    if (![from isKindOfClass:[NSString class]] || !from.length) return NO;
    if ([from hasSuffix:@"@chatroom"] || [from hasSuffix:@"@imchatroom"]) return NO;
    NSString *me = HBSelfUsr();
    if (me.length && [from isEqualToString:me]) return NO;
    NSString *cmd = [content stringByTrimmingCharactersInSet:
                     [NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (!cmd.length) return NO;
    BOOL isBind = [cmd isEqualToString:@"绑定"] || [cmd isEqualToString:@"绑定微信"];
    BOOL isUnbind = [cmd isEqualToString:@"解绑"] || [cmd isEqualToString:@"解除绑定"];
    BOOL isStatus = [cmd isEqualToString:@"我的绑定"] || [cmd isEqualToString:@"绑定状态"];
    if (!(isBind || isUnbind || isStatus)) return HBAdminCommand(from, cmd);

    static NSMutableDictionary *lastAt = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{ lastAt = [NSMutableDictionary dictionary]; });
    NSDate *prev = lastAt[from];
    if (prev && [[NSDate date] timeIntervalSinceDate:prev] < 3.0) return YES;
    lastAt[from] = [NSDate date];

    if (isBind) {
        // from 是发「绑定」的好友 wxid，取他的备注/昵称上报，后台才知道是谁在绑。
        NSString *bindWxName = HBContactName(from) ?: @"";
        HBBindHTTP(@"POST", @"/api/robot/bind/request",
                   @{@"wxid": from, @"wxName": bindWxName}, ^(NSDictionary *obj, NSString *error) {
            if (error) { HBSendText(from, [@"绑定服务暂时不可用：" stringByAppendingString:error]); return; }
            if ([obj[@"already"] boolValue]) {
                NSString *name = obj[@"username"] ?: @"";
                HBSendText(from, [NSString stringWithFormat:@"这个微信已经绑定「%@」。\n要给别的账号用，先发「解绑」再发「绑定」。", name]);
                return;
            }
            NSString *token = obj[@"bindToken"] ?: @"";
            NSString *url = obj[@"url"] ?: @"";
            NSString *link = url.length ? url : [NSString stringWithFormat:@"%@/bind?t=%@", HBTrimSlash(HBStr(kBaseURL)), token];
            NSString *reply = [NSString stringWithFormat:
                @"绑定链接：\n%@\n点击上方链接，填写绑定码（联系管理员获取）和用户名即可绑定成功。链接10分钟有效，过期重新发送「绑定」获取最新链接。\n绑定成功会发一条通知给你！",
                link];
            HBSendLongText(from, reply);
        });
        return YES;
    }
    if (isUnbind) {
        HBBindHTTP(@"POST", @"/api/robot/bind/unbind", @{@"wxid": from},
                   ^(NSDictionary *obj, NSString *error) {
            if (error) { HBSendText(from, [@"解绑失败：" stringByAppendingString:error]); return; }
            HBSendText(from, @"已解绑。这个微信以后不会再收到个人推送；发「绑定」可以重新绑。");
        });
        return YES;
    }
    NSString *encoded = [from stringByAddingPercentEncodingWithAllowedCharacters:
                         [NSCharacterSet URLQueryAllowedCharacterSet]];
    HBBindHTTP(@"GET", [NSString stringWithFormat:@"/api/robot/bind/status?wxid=%@", encoded], nil,
               ^(NSDictionary *obj, NSString *error) {
        if (error) { HBSendText(from, [@"查询失败：" stringByAppendingString:error]); return; }
        if ([obj[@"bound"] boolValue]) {
            HBSendText(from, [NSString stringWithFormat:@"这个微信已绑定公寓管家用户「%@」。\n发「解绑」可解除。", obj[@"username"] ?: @""]);
        } else {
            HBSendText(from, @"这个微信还没有绑定。发「绑定」，我会给你绑定链接。");
        }
    });
    return YES;
}

// 群聊查询：必须真的艾特到机器人本人才转发，不能“随便艾特谁都触发”。
static BOOL HBAtListHas(id atList, NSString *needle) {
    if (!atList || !needle.length) return NO;
    if ([atList isKindOfClass:[NSString class]]) {
        NSString *s = (NSString *)atList;
        for (NSString *part in [s componentsSeparatedByCharactersInSet:
                 [NSCharacterSet characterSetWithCharactersInString:@",，;； \t\n"]]) {
            if ([[part stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]
                    isEqualToString:needle]) return YES;
        }
        return NO;
    }
    if ([atList isKindOfClass:[NSArray class]]) {
        for (id item in (NSArray *)atList) {
            if ([item isKindOfClass:[NSString class]] && [item isEqualToString:needle]) return YES;
            if ([item isKindOfClass:[NSDictionary class]]) {
                for (id v in [(NSDictionary *)item allValues]) {
                    if ([v isKindOfClass:[NSString class]] && [v isEqualToString:needle]) return YES;
                }
            }
        }
    }
    return NO;
}

static NSString *HBFirstLine(NSString *text) {
    if (![text isKindOfClass:[NSString class]] || !text.length) return @"";
    NSRange nl = [text rangeOfString:@"\n"];
    NSString *line = nl.location == NSNotFound ? text : [text substringToIndex:nl.location];
    return [line stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
}

// 群消息发送者优先取消息对象字段；旧版微信没有公开字段时，再解析 “wxid:\n正文” 前缀。
static NSString *HBGroupSenderWxid(NSString *group, NSString *content, id wrap) {
    if (wrap) {
        for (NSString *key in @[@"m_nsFromChatroomUsr", @"m_nsChatroomUsr",
                                @"m_nsRealChatUsr", @"m_nsSenderUsr"]) {
            @try {
                id v = [wrap valueForKey:key];
                if ([v isKindOfClass:[NSString class]] && [(NSString *)v length] &&
                    ![(NSString *)v isEqualToString:group] &&
                    ![(NSString *)v hasSuffix:@"@chatroom"]) {
                    return [(NSString *)v stringByTrimmingCharactersInSet:
                            [NSCharacterSet whitespaceAndNewlineCharacterSet]];
                }
            } @catch (__unused NSException *e) { }
        }
    }
    NSString *first = HBFirstLine(content);
    NSRange colon = [first rangeOfString:@":"];
    if (colon.location == NSNotFound) colon = [first rangeOfString:@"："];
    if (colon.location >= 3 && colon.location <= 64) {
        NSString *sid = [first substringToIndex:colon.location];
        NSCharacterSet *allowed = [NSCharacterSet characterSetWithCharactersInString:
                                   @"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"];
        if (sid.length && ![sid isEqualToString:group] &&
            [[sid stringByTrimmingCharactersInSet:allowed] length] == 0) {
            return sid;
        }
    }
    return nil;
}

static BOOL HBObjectHasWxid(id object, NSString *wxid) {
    if (!object || !wxid.length) return NO;
    NSString *uid = HBFirstNonEmptyString(object, @[
        @"m_nsUsrName", @"m_nsUserName", @"m_nsMemberName",
        @"m_nsChatroomUsr", @"m_nsFromChatroomUsr"
    ]);
    return uid.length && [uid isEqualToString:wxid];
}

static NSString *HBGroupMemberNameFromCollection(id collection, NSString *senderWxid) {
    if (!collection || !senderWxid.length) return nil;

    if ([collection isKindOfClass:[NSArray class]]) {
        for (id member in (NSArray *)collection) {
            if (!HBObjectHasWxid(member, senderWxid)) continue;
            NSString *name = HBContactDisplayName(member);
            if (name.length) return name;
        }
    } else if ([collection isKindOfClass:[NSDictionary class]]) {
        for (id value in [(NSDictionary *)collection allValues]) {
            if (!HBObjectHasWxid(value, senderWxid)) continue;
            NSString *name = HBContactDisplayName(value);
            if (name.length) return name;
        }
    }
    return nil;
}

// 群成员不一定是好友，CContactMgr 按 wxid 可能查不到备注/昵称。
// 依次尝试微信不同版本暴露过的群成员列表和群资料属性，全部动态调用，缺方法不影响收消息。
static NSString *HBGroupMemberName(NSString *group, NSString *senderWxid) {
    if (![group hasSuffix:@"@chatroom"] || !senderWxid.length) return nil;

    @try {
        Class contactClass = objc_getClass("CContact");
        SEL memberSel = NSSelectorFromString(@"getChatRoomMemberWithoutMyself:");
        if (contactClass && [contactClass respondsToSelector:memberSel]) {
            id members = ((id (*)(Class, SEL, NSString *))objc_msgSend)(
                contactClass, memberSel, group);
            NSString *name = HBGroupMemberNameFromCollection(members, senderWxid);
            if (name.length) return name;
        }
    } @catch (__unused NSException *e) { }

    @try {
        id groupMgr = HBService(@"CGroupMgr");
        for (NSString *selName in @[@"GetChatRoomMember:",
                                    @"getChatRoomMemberList:",
                                    @"getGroupMemberListByChatRoomName:"]) {
            SEL sel = NSSelectorFromString(selName);
            if (![groupMgr respondsToSelector:sel]) continue;
            id members = ((id (*)(id, SEL, NSString *))objc_msgSend)(groupMgr, sel, group);
            NSString *name = HBGroupMemberNameFromCollection(members, senderWxid);
            if (name.length) return name;
        }
    } @catch (__unused NSException *e) { }

    @try {
        id contactMgr = HBService(@"CContactMgr");
        SEL contactSel = NSSelectorFromString(@"getContactByUsrName:");
        id groupContact = nil;
        if ([contactMgr respondsToSelector:contactSel]) {
            groupContact = ((id (*)(id, SEL, NSString *))objc_msgSend)(
                contactMgr, contactSel, group);
        }
        if (groupContact) {
            unsigned int propertyCount = 0;
            objc_property_t *properties = class_copyPropertyList(
                [groupContact class], &propertyCount);
            if (properties) {
                for (unsigned int i = 0; i < propertyCount; i++) {
                    NSString *name = [NSString stringWithUTF8String:
                                      property_getName(properties[i])];
                    if (![name localizedCaseInsensitiveContainsString:@"member"] &&
                        ![name localizedCaseInsensitiveContainsString:@"chatroom"]) {
                        continue;
                    }
                    @try {
                        id value = [groupContact valueForKey:name];
                        NSString *found = HBGroupMemberNameFromCollection(value, senderWxid);
                        if (found.length) {
                            free(properties);
                            return found;
                        }
                    } @catch (__unused NSException *e) { }
                }
                free(properties);
            }
        }
    } @catch (__unused NSException *e) { }

    return nil;
}

static NSString *HBGroupSenderName(NSString *group, NSString *senderWxid, id wrap) {
    (void)wrap;
    NSString *contact = HBContactName(senderWxid);
    NSString *source = contact.length ? @"contact" : nil;
    if (!contact.length) {
        contact = HBGroupMemberName(group, senderWxid);
        if (contact.length) source = @"groupMember";
    }
    if (!contact.length) return nil;

    // HBContactName 可能返回“备注(昵称)”；群里 @ 文案只放一个展示名。
    for (NSString *open in @[@"(", @"（"]) {
        NSRange p = [contact rangeOfString:open];
        if (p.location > 0) {
            contact = HBFirstLine([contact substringToIndex:p.location]);
            break;
        }
    }
    contact = HBFirstLine(contact);
    if (contact.length && source.length) {
        HBLog(@"群发送者昵称来源=%@ nameLen=%lu", source, (unsigned long)contact.length);
    }
    return contact;
}

static BOOL HBGroupQuery(NSString *group, NSString *content, id wrap) {
    if (![group isKindOfClass:[NSString class]] || ![group hasSuffix:@"@chatroom"]) return NO;
    if (![content isKindOfClass:[NSString class]] || !content.length || content.length > 160) return NO;

    NSString *senderWxid = HBGroupSenderWxid(group, content, wrap) ?: @"";
    NSString *senderName = HBGroupSenderName(group, senderWxid, wrap) ?: @"";
    HBLog(@"群发送者解析 wxid=%@ nameLen=%lu",
          senderWxid.length ? @"有" : @"无", (unsigned long)senderName.length);
    id atList = nil;
    @try { atList = [wrap valueForKey:@"m_nsAtUserList"]; } @catch (__unused NSException *e) { }
    NSArray<NSString *> *names = HBSelfNames();
    BOOL mentioned = NO;
    for (NSString *n in names) {
        if (HBAtListHas(atList, n)) { mentioned = YES; break; }
    }
    BOOL atEmpty = (!atList) || [atList isKindOfClass:[NSNull class]] ||
                   ([atList isKindOfClass:[NSString class]] && ![(NSString *)atList length]) ||
                   ([atList isKindOfClass:[NSArray class]] && ![(NSArray *)atList count]);
    // 手工输入 @ 时微信可能不填艾特列表；此时只认正文开头的机器人 wxid/昵称/别名。
    if (!mentioned && atEmpty && [content hasPrefix:@"@"]) {
        for (NSString *n in names) {
            if (n.length && [content hasPrefix:[@"@" stringByAppendingString:n]]) { mentioned = YES; break; }
        }
    }
    if (!mentioned) return NO;
    HBLog(@"群查询候选 self=%@ nick=%@ atList=%@ len=%lu", HBSelfUsr() ?: @"(空)",
          HBSelfNick() ?: @"(空)", atList ? @"有" : @"无", (unsigned long)content.length);
    // 微信同一条群消息可能走两个 AsyncOnAddMsg 选择器，3 秒内同文只答一次。
    static NSMutableDictionary *lastAt = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{ lastAt = [NSMutableDictionary dictionary]; });
    NSString *key = [NSString stringWithFormat:@"%@|%@|%@", group, senderWxid, content];
    NSDate *prev = lastAt[key];
    if (prev && [[NSDate date] timeIntervalSinceDate:prev] < 3.0) return YES;
    if (lastAt.count > 80) [lastAt removeAllObjects];
    lastAt[key] = [NSDate date];

    NSMutableDictionary *queryBody = [@{@"groupId": group, @"text": content} mutableCopy];
    if (senderWxid.length) queryBody[@"senderWxid"] = senderWxid;
    if (senderName.length) queryBody[@"senderName"] = senderName;
    HBBindHTTP(@"POST", @"/api/robot/mahjong/query", queryBody,
               ^(NSDictionary *obj, NSString *error) {
        if (error) {
            HBLog(@"麻将群查询失败：%@", error);
            return;
        }
        NSString *reply = obj[@"reply"];
        if (![reply isKindOfClass:[NSString class]] || !reply.length) return;
        NSString *atWxid = obj[@"mentionWxid"];
        if (![atWxid isKindOfClass:[NSString class]] || !atWxid.length) atWxid = senderWxid;
        if (atWxid.length && senderName.length && ![reply hasPrefix:@"@"]) {
            reply = [NSString stringWithFormat:@"@%@\u2005%@", senderName, reply];
        }
        if (atWxid.length && [reply hasPrefix:@"@"]) {
            HBLog(@"麻将回复走@发送 atWxid=有 replyLen=%lu", (unsigned long)reply.length);
            HBSendLongTextWithAt(group, reply, atWxid);
        } else {
            HBLog(@"麻将回复走普通发送 atWxid=%@ replyAt=%d senderNameLen=%lu",
                  atWxid.length ? @"有" : @"无",
                  [reply hasPrefix:@"@"], (unsigned long)senderName.length);
            HBSendLongText(group, reply);
        }
    });
    return YES;
}

#pragma mark - Hooks

%hook BaseMsgContentViewController
- (void)viewDidAppear:(BOOL)animated {
    %orig;
    @try {
        HBInstallChatEntry((UIViewController *)self);
        NSString *g = HBUsrFromVC((UIViewController *)self);
        if (g.length) {
            HBSetStr(kLastChat, g);
            if ([g hasPrefix:@"gh_"]) HBSetStr(kLastGh, g);
            if ([g hasSuffix:@"@chatroom"]) HBSetStr(kLastGroup, g);
        }
    } @catch (__unused NSException *e) { }
}
- (void)setChatContact:(id)contact {
    %orig;
    @try {
        for (NSString *k in @[@"m_nsUsrName", @"m_nsUserName"]) {
            id v = nil;
            @try { v = [contact valueForKey:k]; } @catch (__unused NSException *e) { }
            if ([v isKindOfClass:[NSString class]] && [v length]) {
                HBSetStr(kLastChat, v);
                if ([v hasPrefix:@"gh_"]) HBSetStr(kLastGh, v);
                if ([v hasSuffix:@"@chatroom"]) HBSetStr(kLastGroup, v);
                break;
            }
        }
    } @catch (__unused NSException *e) { }
}
%end

%hook CMessageMgr
- (void)AsyncOnAddMsg:(NSString *)msg MsgWrap:(id)wrap {
    %orig;
    @try {
        id from = [wrap valueForKey:@"m_nsFromUsr"];
        id mt = [wrap valueForKey:@"m_uiMessageType"];
        NSString *content = [wrap valueForKey:@"m_nsContent"];
        if ([from isKindOfClass:[NSString class]] && [content isKindOfClass:[NSString class]])
            HBRechargeHandle(from, content);
        if ([from isKindOfClass:[NSString class]] && [(NSString *)from hasSuffix:@"@chatroom"]) {
            HBSetStr(kLastGroup, from);
            if ((!mt || [mt intValue] == 1) && [content isKindOfClass:[NSString class]])
                HBGroupQuery(from, content, wrap);
        } else if ([from isKindOfClass:[NSString class]]) {
            if ((!mt || [mt intValue] == 1) && [content isKindOfClass:[NSString class]])
                HBBindCommand(from, content);
        }
    } @catch (__unused NSException *e) { }
}
- (void)AsyncOnAddMsg:(NSString *)msg MsgWrap:(id)wrap scene:(int)scene {
    %orig;
    @try {
        id from = [wrap valueForKey:@"m_nsFromUsr"];
        id mt = [wrap valueForKey:@"m_uiMessageType"];
        NSString *content = [wrap valueForKey:@"m_nsContent"];
        if ([from isKindOfClass:[NSString class]] && [content isKindOfClass:[NSString class]])
            HBRechargeHandle(from, content);
        if ([from isKindOfClass:[NSString class]] && [(NSString *)from hasSuffix:@"@chatroom"]) {
            HBSetStr(kLastGroup, from);
            if ((!mt || [mt intValue] == 1) && [content isKindOfClass:[NSString class]])
                HBGroupQuery(from, content, wrap);
        } else if ([from isKindOfClass:[NSString class]]) {
            if ((!mt || [mt intValue] == 1) && [content isKindOfClass:[NSString class]])
                HBBindCommand(from, content);
        }
    } @catch (__unused NSException *e) { }
}
%end

__attribute__((constructor)) static void HBWxRobotInit(void) {
    HBLog(@"=== HBWxRobot %@ loaded, WeChat %@ ===", kVersion,
          [[NSBundle mainBundle] objectForInfoDictionaryKey:@"CFBundleShortVersionString"]);
    if (!HBStr(kBaseURL)) HBSetStr(kBaseURL, kDefaultBase);
    if (![HBDef() objectForKey:kEnabled]) HBBoolSet(kEnabled, NO);
    if (![HBDef() objectForKey:kKeepAlive]) HBBoolSet(kKeepAlive, YES);
    if (![HBDef() objectForKey:kWatchdog]) HBBoolSet(kWatchdog, YES);
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(3 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        [HBWxRobotCore.shared start];
    });
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(1 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        HBRobotBoxRegister();
    });
}

