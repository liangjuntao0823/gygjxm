#import <Preferences/PSListController.h>
#import <Preferences/PSSpecifier.h>
#import <Preferences/PSTableCell.h>
#import <UIKit/UIKit.h>
#import <sys/file.h>
#import <sys/stat.h>
#import <fcntl.h>
#import <errno.h>
#import <unistd.h>
#import <spawn.h>

extern char **environ;

// 1.8.2：RootHide 存在多命名空间，状态/日志/心跳可能落在不同根，统一按文件名多目录查找。
static NSString *const kDomain = @"com.hb.wxrobot.watchdog";
static NSString *const kStatusName = @"com.hb.wxrobot.watchdog.plist";
static NSString *const kCheckName = @"com.hb.wxrobot.watchdog.check.plist";
static NSString *const kHeartbeatName = @"com.hb.wxrobot.watchdogd.heartbeat";
static NSString *const kLockName = @"com.hb.wxrobot.watchdogd.lock";
static NSString *const kInstallLogName = @"com.hb.wxrobot.watchdog.install.log";
static NSString *const kWatchdogLogName = @"com.hb.wxrobot.watchdog.log";
static NSString *const kDaemonLogName = @"com.hb.wxrobot.watchdogd.log";
static NSString *const kActionsName = @"com.hb.wxrobot.watchdog.actions.jsonl";
static const NSTimeInterval kHeartbeatTTL = 90.0;

// 1.8.5：拉起/唤醒记录全文页（只读文本 + 复制）。
@interface HBWxRobotActionLogController : UIViewController
@property (nonatomic, copy) NSString *logText;
@end

@implementation HBWxRobotActionLogController

- (void)viewDidLoad {
    [super viewDidLoad];
    self.title = @"拉起/唤醒记录";
    self.view.backgroundColor = [UIColor systemGroupedBackgroundColor];

    UITextView *tv = [[UITextView alloc] initWithFrame:self.view.bounds];
    tv.autoresizingMask = UIViewAutoresizingFlexibleWidth | UIViewAutoresizingFlexibleHeight;
    tv.editable = NO;
    tv.selectable = YES;
    tv.alwaysBounceVertical = YES;
    tv.font = [UIFont systemFontOfSize:15];
    tv.textColor = [UIColor labelColor];
    tv.backgroundColor = [UIColor secondarySystemGroupedBackgroundColor];
    tv.textContainerInset = UIEdgeInsetsMake(16, 14, 24, 14);
    tv.text = self.logText.length ? self.logText : @"暂无记录";
    [self.view addSubview:tv];

    self.navigationItem.rightBarButtonItem =
        [[UIBarButtonItem alloc] initWithTitle:@"复制"
                                         style:UIBarButtonItemStylePlain
                                        target:self
                                        action:@selector(copyAll:)];
}

- (void)copyAll:(UIBarButtonItem *)item {
    [UIPasteboard generalPasteboard].string = self.logText ?: @"";
    item.title = @"已复制";
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(1.5 * NSEC_PER_SEC)),
                   dispatch_get_main_queue(), ^{
        item.title = @"复制";
    });
}

@end

@interface HBWxRobotWatchdogPrefsListController : PSListController
@property (nonatomic, strong) NSDictionary *status;
@property (nonatomic, strong) NSDictionary *check;
@end

@implementation HBWxRobotWatchdogPrefsListController

#pragma mark - 读状态

- (NSDictionary *)readDictionaryAt:(NSString *)path {
    return [NSDictionary dictionaryWithContentsOfFile:path];
}

- (NSArray<NSString *> *)prefDirCandidates {
    NSMutableArray *dirs = [NSMutableArray arrayWithArray:@[
        @"/var/mobile/Library/Preferences",
        @"/rootfs/var/mobile/Library/Preferences",
        @"/var/jb/var/mobile/Library/Preferences"
    ]];
    // jbroot 私有数据目录：launchd 语境下 /var/mobile 可能被重定向到这里。
    for (NSString *root in [self jbrootRoots]) {
        [dirs addObject:[root stringByAppendingPathComponent:@"var/mobile/Library/Preferences"]];
    }
    NSMutableArray *uniq = [NSMutableArray array];
    for (NSString *d in dirs) {
        if (![uniq containsObject:d]) [uniq addObject:d];
    }
    return uniq;
}

// 在所有候选目录里找指定文件，返回修改时间最新的那个完整路径。
- (NSString *)newestPathForFile:(NSString *)name {
    NSFileManager *fm = [NSFileManager defaultManager];
    NSString *best = nil;
    NSDate *bestMt = nil;
    for (NSString *dir in [self prefDirCandidates]) {
        NSString *p = [dir stringByAppendingPathComponent:name];
        NSDictionary *attr = [fm attributesOfItemAtPath:p error:NULL];
        NSDate *mt = attr[NSFileModificationDate];
        if (!mt) continue;
        if (!bestMt || [mt timeIntervalSinceDate:bestMt] > 0) {
            bestMt = mt;
            best = p;
        }
    }
    return best;
}

- (NSDictionary *)readStatus {
    NSString *p = [self newestPathForFile:kStatusName];
    NSDictionary *d = p ? [self readDictionaryAt:p] : nil;
    if (d) return d;

    // 直接读文件被沙盒挡住时，走全局 preferences 域兜底。
    NSUserDefaults *u = [[NSUserDefaults alloc] initWithSuiteName:kDomain];
    [u synchronize];
    NSMutableDictionary *m = [NSMutableDictionary dictionary];
    for (NSString *key in @[@"State", @"Detail", @"Bundle", @"PID",
                            @"HeartbeatAge", @"LastRun", @"LastRunEpoch", @"Build"]) {
        id v = [u objectForKey:key];
        if (v) m[key] = v;
    }
    return m.count ? m : nil;
}

- (NSDictionary *)readCheck {
    NSString *p = [self newestPathForFile:kCheckName];
    return p ? [self readDictionaryAt:p] : nil;
}

- (BOOL)heartbeatFresh {
    NSString *p = [self newestPathForFile:kHeartbeatName];
    if (!p) return NO;
    NSDictionary *attr = [[NSFileManager defaultManager] attributesOfItemAtPath:p error:NULL];
    NSDate *mt = attr[NSFileModificationDate];
    if (!mt) return NO;
    return [[NSDate date] timeIntervalSinceDate:mt] <= kHeartbeatTTL;
}

- (NSString *)tailNamedLog:(NSString *)name max:(NSInteger)max {
    NSString *p = [self newestPathForFile:name];
    if (!p) return @"无";
    return [self tailOfFile:p max:max];
}

- (void)loadStatus {
    self.status = [self readStatus];
}

- (void)loadCheck {
    self.check = [self readCheck];
}

#pragma mark - 单元格显示

- (NSString *)checkSummary:(PSSpecifier *)spec {
    NSString *v = self.check[@"Summary"];
    return [v isKindOfClass:[NSString class]] && v.length ? v : @"未检测";
}

- (NSString *)checkTime:(PSSpecifier *)spec {
    NSString *v = self.check[@"Timestamp"];
    return [v isKindOfClass:[NSString class]] && v.length ? v : @"—";
}

- (NSString *)checkDetails:(PSSpecifier *)spec {
    NSString *v = self.check[@"Details"];
    return [v isKindOfClass:[NSString class]] && v.length ? v : @"—";
}

#pragma mark - 1.8.5 拉起/唤醒记录

- (NSArray<NSDictionary *> *)readActions {
    NSString *p = [self newestPathForFile:kActionsName];
    if (!p) return @[];
    NSString *text = [NSString stringWithContentsOfFile:p
                                               encoding:NSUTF8StringEncoding
                                                  error:NULL];
    if (!text.length) return @[];
    NSMutableArray<NSDictionary *> *out = [NSMutableArray array];
    for (NSString *line in [text componentsSeparatedByCharactersInSet:
                            [NSCharacterSet newlineCharacterSet]]) {
        if (!line.length) continue;
        id obj = [NSJSONSerialization JSONObjectWithData:[line dataUsingEncoding:NSUTF8StringEncoding]
                                                 options:0
                                                   error:NULL];
        if ([obj isKindOfClass:[NSDictionary class]]) [out addObject:obj];
    }
    return out;
}

- (NSString *)shortTime:(NSString *)ts length:(NSUInteger)len {
    // 输入 yyyy-MM-dd HH:mm:ss；去掉年份更紧凑。
    if ([ts isKindOfClass:[NSString class]] && ts.length >= 16) {
        NSRange r = NSMakeRange(5, MIN(len, ts.length - 5));
        if (r.length >= 11) return [ts substringWithRange:r];
    }
    return [ts isKindOfClass:[NSString class]] ? ts : @"";
}

- (NSString *)actionTitle:(NSString *)action fail:(BOOL)fail {
    if (fail) {
        if ([action isEqualToString:@"restart"]) return @"重启微信失败";
        if ([action isEqualToString:@"sigcont"]) return @"唤醒微信失败";
        if ([action isEqualToString:@"launch_multi"]) return @"拉起微信失败（多开）";
        return @"拉起微信失败";
    }
    if ([action isEqualToString:@"skip"]) return @"锁屏中，暂不拉起";
    if ([action isEqualToString:@"restart"]) return @"已重启微信";
    if ([action isEqualToString:@"sigcont"]) return @"唤醒成功，心跳恢复";
    if ([action isEqualToString:@"launch_multi"]) return @"已尝试拉起（多开未强杀）";
    return @"已拉起微信";
}

- (NSString *)reasonCN:(NSString *)reason {
    if (![reason isKindOfClass:[NSString class]] || !reason.length) return @"未知原因";
    static NSDictionary *map;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        map = @{
            @"launcher_failed": @"系统打开接口和内置拉起器都没能拉起微信（可能未安装/签名异常）",
            @"sigcont_no_recover": @"唤醒后心跳仍未恢复",
            @"kill_launch_failed": @"结束旧进程后重新拉起失败",
            @"screen_off_skip": @"手机锁屏或灭屏，本轮不自动拉起；解锁亮屏后下一轮自动恢复",
        };
    });
    NSString *m = map[reason];
    return m.length ? m : [NSString stringWithFormat:@"%@", reason];
}

- (NSString *)formatActionShort:(NSDictionary *)e {
    BOOL fail = [[e objectForKey:@"result"] isEqualToString:@"fail"];
    BOOL skipped = [[e objectForKey:@"action"] isEqualToString:@"skip"]
                || [[e objectForKey:@"result"] isEqualToString:@"skipped"];
    NSString *icon = fail ? @"❌" : (skipped ? @"🌙" : @"✅");
    NSString *t = [self shortTime:[e objectForKey:@"ts"] length:11];
    return [NSString stringWithFormat:@"%@  %@ %@", t, icon,
            [self actionTitle:[e objectForKey:@"action"] fail:fail]];
}

- (NSString *)formatActionFull:(NSDictionary *)e {
    BOOL fail = [[e objectForKey:@"result"] isEqualToString:@"fail"];
    BOOL skipped = [[e objectForKey:@"action"] isEqualToString:@"skip"]
                || [[e objectForKey:@"result"] isEqualToString:@"skipped"];
    NSString *icon = fail ? @"❌" : (skipped ? @"🌙" : @"✅");
    NSString *t = [self shortTime:[e objectForKey:@"ts"] length:13];
    NSMutableString *s = [NSMutableString stringWithFormat:@"%@  %@ %@",
                          t, icon,
                          [self actionTitle:[e objectForKey:@"action"] fail:fail]];
    NSMutableArray<NSString *> *sub = [NSMutableArray array];
    NSString *reason = [e objectForKey:@"reason"];
    if (fail) {
        [sub addObject:[NSString stringWithFormat:@"失败原因：%@", [self reasonCN:reason]]];
    } else if (skipped) {
        [sub addObject:[self reasonCN:reason]];
    } else if ([[e objectForKey:@"action"] isEqualToString:@"launch_multi"]) {
        [sub addObject:@"多开且进程不精确，只拉起、未强杀"];
    }
    NSInteger age = [[e objectForKey:@"age"] integerValue];
    if (age >= 0) [sub addObject:[NSString stringWithFormat:@"心跳中断约 %ld 秒", (long)age]];
    NSInteger pid = [[e objectForKey:@"pid"] integerValue];
    if (pid > 0) [sub addObject:[NSString stringWithFormat:@"PID %ld", (long)pid]];
    if (sub.count) [s appendFormat:@"\n　%@", [sub componentsJoinedByString:@"；"]];
    return s;
}

- (NSString *)lastActionText:(PSSpecifier *)spec {
    NSArray *actions = [self readActions];
    if (!actions.count) return @"暂无拉起/唤醒记录";
    return [self formatActionShort:actions.lastObject];
}

- (void)openActionsLog:(PSSpecifier *)spec {
    NSArray *actions = [[self readActions] reverseObjectEnumerator].allObjects;
    NSString *text;
    if (!actions.count) {
        text = @"暂无拉起/唤醒记录。\n\n微信心跳超时后，看门狗实际执行唤醒/拉起/重启，或在锁屏期间跳过处置时才会记录；心跳正常不会产生记录。记录只保存在本机。";
    } else {
        NSMutableArray<NSString *> *lines = [NSMutableArray array];
        for (NSDictionary *e in actions) [lines addObject:[self formatActionFull:e]];
        text = [lines componentsJoinedByString:@"\n\n"];
    }
    HBWxRobotActionLogController *vc = [[HBWxRobotActionLogController alloc] init];
    vc.logText = text;
    [self.navigationController pushViewController:vc animated:YES];
}

// 1.8.5：同一分身可能经 AppGroup/多个数据容器被枚举成重复行，按条目去重展示。
- (NSString *)dedupInstances:(NSString *)raw {
    if (![raw isKindOfClass:[NSString class]] || !raw.length ||
        [raw isEqualToString:@"未知"]) {
        return raw.length ? raw : @"未知";
    }
    NSMutableArray<NSString *> *out = [NSMutableArray array];
    NSCharacterSet *sep = [NSCharacterSet characterSetWithCharactersInString:@";\n"];
    for (NSString *piece in [raw componentsSeparatedByCharactersInSet:sep]) {
        NSString *p = [piece stringByTrimmingCharactersInSet:
                       [NSCharacterSet whitespaceAndNewlineCharacterSet]];
        if (!p.length) continue;
        if (![out containsObject:p]) [out addObject:p];
    }
    return out.count ? [out componentsJoinedByString:@"；"] : raw;
}

- (NSString *)statusText:(PSSpecifier *)spec {
    BOOL running = [self daemonRunningWithLock];
    if (!self.status) {
        return running ? @"✅ 守护进程运行中（等待首次状态）" : @"❌ 未运行（没有状态文件）";
    }

    double last = [self.status[@"LastRunEpoch"] doubleValue];
    double age = [[NSDate date] timeIntervalSince1970] - last;

    // 关键：状态文件新鲜只代表有人写过状态，不代表守护进程还在。
    if (!running) {
        if (last > 0 && age <= 180) {
            return @"⚠️ 未运行（状态文件新鲜，但守护进程没启动）";
        }
        return (last > 0) ? [NSString stringWithFormat:@"❌ 未运行（状态已 %.0f 秒没更新）", age]
                           : @"❌ 未运行（没有状态文件）";
    }

    if (last <= 0) return @"✅ 守护进程运行中（状态文件异常）";
    NSString *state = [self.status[@"State"] isKindOfClass:[NSString class]] ? self.status[@"State"] : @"";
    if ([state isEqualToString:@"disabled"]) return @"⚪️ 插件已关闭";
    if ([state isEqualToString:@"locked"]) return @"🌙 锁屏中，解锁后自动恢复";
    if ([state isEqualToString:@"notoken"]) return @"⚠️ 插件未配置令牌";
    if ([state isEqualToString:@"notfound"]) return @"⚠️ 未找到插件配置";
    if ([state isEqualToString:@"restarted"]) return @"✅ 运行中（刚重启微信）";
    if ([state isEqualToString:@"recovered"]) return @"✅ 运行中（刚恢复）";
    if ([state isEqualToString:@"error"]) return @"⚠️ 运行中，最近一次出错";
    if (age > 180) return @"⚠️ 守护进程在跑，但状态超过 180 秒没更新";
    return @"✅ 运行中";
}

- (NSString *)daemonText:(PSSpecifier *)spec {
    if ([self heartbeatFresh]) return @"✅ 运行中（心跳正常）";
    return [self daemonRunningWithLock] ? @"✅ 运行中（旧守护锁占用）" : @"❌ 未运行（无心跳）";
}

- (NSString *)detailText:(PSSpecifier *)spec {
    return self.status[@"Detail"] ?: @"—";
}

- (NSString *)buildText:(PSSpecifier *)spec {
    // 版本号以实际安装的设置包为准；状态里的 Build 只用于一键检测详情，避免旧守护进程把版本显示带偏。
    NSString *v = [[NSBundle bundleForClass:[self class]] objectForInfoDictionaryKey:@"CFBundleShortVersionString"];
    if (![v isKindOfClass:[NSString class]] || v.length == 0) {
        v = self.status[@"Build"];
    }
    return v.length ? v : @"—";
}

- (NSString *)lastRunText:(PSSpecifier *)spec {
    return self.status[@"LastRun"] ?: @"—";
}

- (NSString *)heartbeatText:(PSSpecifier *)spec {
    id v = self.status[@"HeartbeatAge"];
    if (!v) return @"—";
    return [NSString stringWithFormat:@"%@ 秒前", v];
}

- (NSString *)bundleText:(PSSpecifier *)spec {
    return self.status[@"Bundle"] ?: @"—";
}

- (NSString *)pidText:(PSSpecifier *)spec {
    id v = self.status[@"PID"];
    if (!v || [v description].length == 0) return @"—";
    return [v description];
}

- (PSSpecifier *)textCell:(NSString *)label get:(SEL)get {
    return [PSSpecifier preferenceSpecifierNamed:label
                                           target:self
                                              set:nil
                                              get:get
                                           detail:nil
                                             cell:PSStaticTextCell
                                             edit:nil];
}

#pragma mark - 本地检测

- (NSString *)executableAt:(NSArray<NSString *> *)paths {
    NSFileManager *fm = [NSFileManager defaultManager];
    for (NSString *p in paths) {
        if ([fm isExecutableFileAtPath:p]) return p;
        if (access(p.fileSystemRepresentation, X_OK) == 0) return p;
    }
    return nil;
}

- (NSArray<NSString *> *)jbrootRoots {
    NSMutableArray *roots = [NSMutableArray array];
    NSFileManager *fm = [NSFileManager defaultManager];
    for (NSString *base in @[@"/var/containers/Bundle/Application",
                             @"/rootfs/var/containers/Bundle/Application"]) {
        for (NSString *name in [fm contentsOfDirectoryAtPath:base error:NULL]) {
            if (![name hasPrefix:@".jbroot-"]) continue;
            NSString *p = [base stringByAppendingPathComponent:name];
            [roots addObject:p];
        }
    }
    if ([fm fileExistsAtPath:@"/var/jb"]) [roots addObject:@"/var/jb"];
    return roots;
}

- (NSString *)scriptPathForBuild:(NSString *)build {
    NSMutableArray<NSString *> *paths = [NSMutableArray array];
    for (NSString *root in [self jbrootRoots]) {
        [paths addObject:[root stringByAppendingPathComponent:@"usr/bin/hbwxrobot-watchdog"]];
    }
    [paths addObject:@"/usr/bin/hbwxrobot-watchdog"];
    [paths addObject:@"/rootfs/usr/bin/hbwxrobot-watchdog"];
    for (NSString *p in paths) {
        NSString *text = [NSString stringWithContentsOfFile:p encoding:NSUTF8StringEncoding error:NULL];
        if (!text.length) continue;
        if ([text rangeOfString:[NSString stringWithFormat:@"BUILD=\"%@\"", build]].location != NSNotFound) {
            return p;
        }
    }
    return nil;
}

- (NSString *)anyScriptPath {
    NSMutableArray<NSString *> *paths = [NSMutableArray array];
    for (NSString *root in [self jbrootRoots]) {
        [paths addObject:[root stringByAppendingPathComponent:@"usr/bin/hbwxrobot-watchdog"]];
    }
    [paths addObject:@"/usr/bin/hbwxrobot-watchdog"];
    [paths addObject:@"/rootfs/usr/bin/hbwxrobot-watchdog"];
    for (NSString *p in paths) {
        if (access(p.fileSystemRepresentation, X_OK) == 0) return p;
    }
    return nil;
}

// 1.8.2：一键启动直接用 /bin/sh 跑纯 shell 常驻 loop（mobile 身份），
// 不再 posix_spawn C watchdogd（后者在隐根下会因命名空间/双 fork 假死）。
- (BOOL)spawnShellLoop:(NSString *)loopPath error:(NSString **)error {
    if (!loopPath.length) {
        if (error) *error = @"守护脚本缺失";
        return NO;
    }
    const char *sh = "/bin/sh";
    const char *argv[] = {sh, loopPath.UTF8String, NULL};
    pid_t pid = 0;
    int r = posix_spawn(&pid, sh, NULL, NULL, (char * const *)argv, environ);
    if (r != 0) {
        if (error) *error = [NSString stringWithFormat:@"启动失败 errno=%d", r];
        return NO;
    }
    return YES;
}

- (NSString *)loopPathForBuild:(NSString *)build {
    NSMutableArray<NSString *> *paths = [NSMutableArray array];
    for (NSString *root in [self jbrootRoots]) {
        [paths addObject:[root stringByAppendingPathComponent:@"usr/bin/hbwxrobot-watchdog-loop"]];
    }
    [paths addObject:@"/usr/bin/hbwxrobot-watchdog-loop"];
    [paths addObject:@"/rootfs/usr/bin/hbwxrobot-watchdog-loop"];
    for (NSString *p in paths) {
        NSString *text = [NSString stringWithContentsOfFile:p encoding:NSUTF8StringEncoding error:NULL];
        if (!text.length) continue;
        if ([text rangeOfString:[NSString stringWithFormat:@"BUILD=\"%@\"", build]].location != NSNotFound) {
            return p;
        }
    }
    return nil;
}

- (NSString *)anyLoopPath {
    NSMutableArray<NSString *> *paths = [NSMutableArray array];
    for (NSString *root in [self jbrootRoots]) {
        [paths addObject:[root stringByAppendingPathComponent:@"usr/bin/hbwxrobot-watchdog-loop"]];
    }
    [paths addObject:@"/usr/bin/hbwxrobot-watchdog-loop"];
    [paths addObject:@"/rootfs/usr/bin/hbwxrobot-watchdog-loop"];
    for (NSString *p in paths) {
        if (access(p.fileSystemRepresentation, X_OK) == 0) return p;
    }
    return nil;
}

- (BOOL)daemonRunningWithLock {
    // 主判据：loop 每 10 秒刷新的心跳文件。
    if ([self heartbeatFresh]) return YES;

    // 兜底：旧 C daemon 可能仍持有排他锁（遍历所有命名空间目录）。
    for (NSString *dir in [self prefDirCandidates]) {
        NSString *p = [dir stringByAppendingPathComponent:kLockName];
        int fd = open(p.fileSystemRepresentation, O_RDONLY);
        if (fd < 0) continue;
        int r = flock(fd, LOCK_SH | LOCK_NB);
        if (r == 0) {
            flock(fd, LOCK_UN);
            close(fd);
            continue;
        }
        if (errno == EWOULDBLOCK || errno == EAGAIN) {
            close(fd);
            return YES;
        }
        close(fd);
    }
    return NO;
}

- (NSString *)uikittoolsStatus {
    NSArray<NSString *> *statusPaths = @[
        @"/var/lib/dpkg/status",
        @"/var/jb/var/lib/dpkg/status",
        @"/rootfs/var/lib/dpkg/status",
        @"/var/jb/Library/dpkg/status"
    ];
    for (NSString *p in statusPaths) {
        NSString *text = [NSString stringWithContentsOfFile:p encoding:NSUTF8StringEncoding error:NULL];
        if (!text.length) continue;
        NSRange pkg = [text rangeOfString:@"Package: uikittools"];
        if (pkg.location == NSNotFound) continue;
        NSRange tail = NSMakeRange(pkg.location, text.length - pkg.location);
        NSRange end = [text rangeOfString:@"\n\n" options:0 range:tail];
        NSString *block = end.location == NSNotFound ? [text substringFromIndex:pkg.location]
                                                     : [text substringWithRange:NSMakeRange(pkg.location, end.location - pkg.location)];
        if ([block rangeOfString:@"Status: install ok installed"].location != NSNotFound) {
            return @"已安装";
        }
        return @"未安装";
    }
    return @"未知";
}

- (BOOL)launchDaemonInstalled {
    NSFileManager *fm = [NSFileManager defaultManager];
    NSMutableArray<NSString *> *paths = [NSMutableArray arrayWithArray:@[
        @"/var/jb/Library/LaunchDaemons/com.hb.wxrobot.watchdog5.plist",
        @"/Library/LaunchDaemons/com.hb.wxrobot.watchdog5.plist",
        @"/rootfs/Library/LaunchDaemons/com.hb.wxrobot.watchdog5.plist"
    ]];
    // RootHide 的真实 jbroot 有时在 /var/containers/Bundle/Application/.jbroot-*。
    NSString *apps = @"/var/containers/Bundle/Application";
    for (NSString *name in [fm contentsOfDirectoryAtPath:apps error:NULL]) {
        if (![name hasPrefix:@".jbroot-"]) continue;
        [paths addObject:[[apps stringByAppendingPathComponent:name]
            stringByAppendingPathComponent:@"Library/LaunchDaemons/com.hb.wxrobot.watchdog5.plist"]];
    }
    for (NSString *p in paths) {
        if ([fm fileExistsAtPath:p]) return YES;
    }
    return NO;
}

- (NSString *)stringValue:(NSDictionary *)dict key:(NSString *)key fallback:(NSString *)fallback {
    if (!dict) return fallback;
    id v = dict[key];
    if ([v isKindOfClass:[NSString class]] && [v length]) return v;
    if ([v respondsToSelector:@selector(stringValue)]) {
        NSString *s = [v stringValue];
        if (s.length) return s;
    }
    return fallback;
}

- (void)writeCheck:(NSDictionary *)check {
    for (NSString *dir in [self prefDirCandidates]) {
        [[NSFileManager defaultManager] createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:nil error:NULL];
        NSString *p = [dir stringByAppendingPathComponent:kCheckName];
        if ([check writeToFile:p atomically:YES]) {
            chown(p.fileSystemRepresentation, 501, 501);
            chmod(p.fileSystemRepresentation, 0644);
        }
    }
}

- (NSString *)tailOfFile:(NSString *)path max:(NSInteger)max {
    NSString *text = [NSString stringWithContentsOfFile:path encoding:NSUTF8StringEncoding error:NULL];
    if (!text.length) return @"无";
    NSArray<NSString *> *lines = [text componentsSeparatedByCharactersInSet:[NSCharacterSet newlineCharacterSet]];
    NSMutableArray<NSString *> *keep = [NSMutableArray array];
    NSInteger chars = 0;
    for (NSString *line in [lines reverseObjectEnumerator]) {
        if (!line.length) continue;
        if (chars + line.length + 1 > max) break;
        [keep insertObject:line atIndex:0];
        chars += line.length + 1;
    }
    return keep.count ? [keep componentsJoinedByString:@"\n"] : @"无";
}

- (void)runCheck:(PSSpecifier *)spec {
    NSDictionary *st = [self readStatus];
    // 1.8.5：uiopen/open/uikittools 只是可选系统工具，包内自带的 hbwxrobot-open
    // 已能拉起微信，不再把“未安装 uiopen/open/uikittools”当成问题刷给用户；
    // 只在自带拉起器丢失（包损坏/被删）时提示重装。
    NSMutableArray<NSString *> *launcherPaths = [NSMutableArray arrayWithArray:@[
        @"/var/jb/usr/bin/hbwxrobot-open",
        @"/usr/bin/hbwxrobot-open",
        @"/rootfs/usr/bin/hbwxrobot-open"
    ]];
    NSString *apps = @"/var/containers/Bundle/Application";
    for (NSString *name in [[NSFileManager defaultManager] contentsOfDirectoryAtPath:apps error:NULL]) {
        if (![name hasPrefix:@".jbroot-"]) continue;
        [launcherPaths addObject:[[apps stringByAppendingPathComponent:name]
            stringByAppendingPathComponent:@"usr/bin/hbwxrobot-open"]];
    }
    NSString *launcher = [self executableAt:launcherPaths];
    BOOL daemon = [self daemonRunningWithLock];
    BOOL launchd = [self launchDaemonInstalled];
    BOOL autoStarted = NO;
    NSString *startError = nil;

    // 一键检测：发现守护没跑就用 /bin/sh 当场拉起纯 shell loop（mobile 身份）。
    if (!daemon) {
        NSString *loop = [self loopPathForBuild:@"1.8.7"];
        if (!loop.length) loop = [self anyLoopPath];
        if (loop.length) {
            autoStarted = [self spawnShellLoop:loop error:&startError];
            if (autoStarted) usleep(3000000); // loop 启动立即写心跳，首轮检测通常 1~2 秒完成
        } else {
            startError = @"没找到可执行的守护循环脚本";
        }
        // 启动后重新读状态与心跳。
        st = [self readStatus];
        daemon = [self daemonRunningWithLock];
    }

    NSString *build = [self stringValue:st key:@"Build" fallback:@"无"];
    NSString *lastRun = [self stringValue:st key:@"LastRun" fallback:@"无"];
    NSString *bundle = [self stringValue:st key:@"Bundle" fallback:@"未识别"];
    NSString *wechatPid = [self stringValue:st key:@"PID" fallback:@"-"];
    NSString *pollBasis = [self stringValue:st key:@"PollBasis" fallback:@"旧版状态(按配置文件时间)"];
    NSString *instances = [self dedupInstances:
        [self stringValue:st key:@"Instances" fallback:@"未知"]];
    NSNumber *hbNum = st[@"HeartbeatAge"];
    NSNumber *lastEpoch = st[@"LastRunEpoch"];
    double now = [[NSDate date] timeIntervalSince1970];
    double statusAge = lastEpoch ? now - [lastEpoch doubleValue] : -1;
    NSInteger hb = hbNum ? [hbNum integerValue] : -1;

    // 弹窗不堆原始日志，只给结论 + 最近一次实际处置；
    // 锁屏等待期间以状态文件里的锁屏说明为准（跳过动作有 30 分钟节流，不一定是最后一条记录）。
    NSArray<NSDictionary *> *actions = [self readActions];
    NSString *currentState = [st[@"State"] isKindOfClass:[NSString class]] ? st[@"State"] : @"";
    NSString *lastAction;
    if ([currentState isEqualToString:@"locked"]) {
        NSString *detail = [self stringValue:st key:@"Detail" fallback:@"锁屏/灭屏中，暂不自动拉起，解锁亮屏后自动恢复"];
        lastAction = [NSString stringWithFormat:@"🌙 %@", detail];
    } else if (actions.count) {
        lastAction = [self formatActionFull:actions.lastObject];
    } else {
        lastAction = @"暂无（本轮未触发拉起）";
    }

    NSMutableArray<NSString *> *problems = [NSMutableArray array];
    if (!launcher) [problems addObject:@"内置拉起器缺失，建议重新安装看门狗插件包"];
    if (!daemon) {
        if (autoStarted) [problems addObject:@"已尝试当场启动守护，暂未收到心跳，请几秒后重新检测"];
        else [problems addObject:@"守护进程未运行"];
        if (startError.length) [problems addObject:startError];
    }
    if (!st) [problems addObject:@"还没有状态文件"];
    if (statusAge > 180) [problems addObject:[NSString stringWithFormat:@"状态已 %.0f 秒未更新", statusAge]];
    if (hb > 120) [problems addObject:[NSString stringWithFormat:@"微信心跳已 %ld 秒未更新；亮屏时自动唤醒/重启，锁屏时等解锁后恢复", (long)hb]];
    if (!launchd) [problems addObject:@"开机自启守护未安装，重启手机后可能不会自动运行"];

    NSString *summary = problems.count
        ? [NSString stringWithFormat:@"⚠️ %@", [problems componentsJoinedByString:@"；"]]
        : @"✅ 运行正常";

    NSString *daemonLine = daemon
        ? (self.heartbeatFresh ? @"运行中，心跳正常" : @"运行中（旧锁占用）")
        : @"未运行";
    NSString *hbLine = hb >= 0
        ? [NSString stringWithFormat:@"%ld 秒前（依据 %@）", (long)hb, pollBasis]
        : @"暂无数据";
    NSString *pidSuffix = (wechatPid.length && ![wechatPid isEqualToString:@"-"])
        ? [NSString stringWithFormat:@"（PID %@）", wechatPid] : @"";
    NSString *details = [NSString stringWithFormat:
        @"守护进程：%@\n"
         "微信心跳：%@\n"
         "目标分身：%@%@\n"
         "插件实例：%@\n"
         "最近检查：%@\n"
         "最近处置：\n%@",
        daemonLine, hbLine, bundle, pidSuffix, instances, lastRun, lastAction];

    NSDateFormatter *fmt = [[NSDateFormatter alloc] init];
    fmt.dateFormat = @"yyyy-MM-dd HH:mm:ss";
    NSString *stamp = [fmt stringFromDate:[NSDate date]];
    NSString *bundleVersion = [[NSBundle bundleForClass:[self class]] objectForInfoDictionaryKey:@"CFBundleShortVersionString"] ?: @"1.8.7";

    NSDictionary *check = @{
        @"Timestamp": stamp,
        @"TimestampEpoch": @((long long)now),
        @"Build": bundleVersion,
        @"Launcher": launcher ? @"已安装" : @"缺失",
        @"LauncherPath": launcher ?: @"",
        @"Daemon": daemon ? @"运行中" : @"未运行",
        @"LaunchDaemon": launchd ? @"已安装" : @"未安装",
        @"StatusBuild": build,
        @"LastRun": lastRun,
        @"StatusAge": @((long)statusAge),
        @"HeartbeatAge": @((long)hb),
        @"Bundle": bundle,
        @"PID": wechatPid,
        @"PollBasis": pollBasis,
        @"Instances": instances,
        @"Overall": problems.count ? @"warn" : @"ok",
        @"Summary": summary,
        @"Details": details
    };
    [self writeCheck:check];
    self.check = check;
    [self loadStatus];
    [self reload];

    UIAlertController *alert = [UIAlertController alertControllerWithTitle:@"检测完成"
                                                                   message:[NSString stringWithFormat:@"%@\n\n%@", summary, details]
                                                            preferredStyle:UIAlertControllerStyleAlert];
    [alert addAction:[UIAlertAction actionWithTitle:@"知道了" style:UIAlertActionStyleDefault handler:nil]];
    [self presentViewController:alert animated:YES completion:nil];
}

#pragma mark - 列表

- (NSArray *)specifiers {
    if (!_specifiers) {
        [self loadStatus];
        NSMutableArray *s = [NSMutableArray array];

        [s addObject:[PSSpecifier groupSpecifierWithName:@"看门狗状态"]];
        [s addObject:[self textCell:@"看门狗版本" get:@selector(buildText:)]];
        [s addObject:[self textCell:@"运行状态" get:@selector(statusText:)]];
        [s addObject:[self textCell:@"守护进程" get:@selector(daemonText:)]];
        [s addObject:[self textCell:@"最近检查" get:@selector(lastRunText:)]];
        [s addObject:[self textCell:@"微信心跳" get:@selector(heartbeatText:)]];
        [s addObject:[self textCell:@"最近动作" get:@selector(detailText:)]];

        [s addObject:[PSSpecifier groupSpecifierWithName:@"微信"]];
        [s addObject:[self textCell:@"目标 Bundle" get:@selector(bundleText:)]];
        [s addObject:[self textCell:@"进程 PID" get:@selector(pidText:)]];

        [s addObject:[PSSpecifier groupSpecifierWithName:@"拉起/唤醒记录"]];
        [s addObject:[self textCell:@"最近一次" get:@selector(lastActionText:)]];
        PSSpecifier *logButton = [PSSpecifier preferenceSpecifierNamed:@"查看全部记录"
                                                                target:self
                                                                   set:nil
                                                                   get:nil
                                                                detail:nil
                                                                  cell:PSButtonCell
                                                                  edit:nil];
        logButton->action = @selector(openActionsLog:);
        [s addObject:logButton];

        PSSpecifier *button = [PSSpecifier preferenceSpecifierNamed:@"刷新状态"
                                                              target:self
                                                                 set:nil
                                                                 get:nil
                                                              detail:nil
                                                                cell:PSButtonCell
                                                                edit:nil];
        button->action = @selector(refreshStatus:);
        [s addObject:button];

        PSSpecifier *checkButton = [PSSpecifier preferenceSpecifierNamed:@"一键检测"
                                                                 target:self
                                                                    set:nil
                                                                    get:nil
                                                                 detail:nil
                                                                   cell:PSButtonCell
                                                                   edit:nil];
        checkButton->action = @selector(runCheck:);
        [s addObject:[PSSpecifier groupSpecifierWithName:@"检测工具"]];
        [s addObject:checkButton];
        [s addObject:[self textCell:@"检测结果" get:@selector(checkSummary:)]];
        [s addObject:[self textCell:@"检测时间" get:@selector(checkTime:)]];
        [s addObject:[self textCell:@"诊断说明" get:@selector(checkDetails:)]];

        PSSpecifier *footer = [PSSpecifier groupSpecifierWithName:@""];
        [footer setProperty:@"1.8.12 默认监控微信分身 com.tencent.qy.xin，按容器精确识别 Bundle、列出插件实例；分身未配置时只提示、不误重启。只有在亮屏、且确认微信进程确实不在时才自动拉起；锁屏或灭屏期间一律不操作，解锁亮屏后的下一轮自动恢复；进程还在、只是心跳变慢时不杀也不抢前台。所有检查与动作都记成中文说明，本机存一份，同时静默上传服务端日志便于排查，不推送、不打扰；微信掉线与恢复提醒仍由机器人原有通知发送。守护每 10 秒写心跳、每 60 秒检测一轮；心跳正常时不探测进程，正常时每 30 分钟留一条在岗记录。若换用官方微信，把 com.hb.wxrobot.watchdog.conf 的 TARGET_BUNDLE 改为 com.tencent.xin（或 auto）。"forKey:PSFooterTextGroupKey];
        [s addObject:footer];

        _specifiers = s;
    }
    return _specifiers;
}

- (void)refreshStatus:(PSSpecifier *)spec {
    [self loadStatus];
    [self loadCheck];
    [self reload];
}

- (void)viewWillAppear:(BOOL)animated {
    [super viewWillAppear:animated];
    [self loadStatus];
    [self reload];
}

@end
