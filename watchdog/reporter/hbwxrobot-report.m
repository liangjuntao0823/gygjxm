#import <Foundation/Foundation.h>
#import <sys/utsname.h>
#import <sys/stat.h>
#import <unistd.h>

// 1.8.5 看门狗事件上报器（root shell 调用）。
// 用法：hbwxrobot-report flush --pref <插件plist> --queue <待发jsonl> [--base <url>]
// 设计：
//  - shell 只负责把事件按行写进 queue（受控 ASCII 字段）；本工具负责从插件
//    二进制 plist 里用 NSDictionary 可靠读取 baseURL/token（不依赖 plutil/grep）。
//  - 发送前把 queue 原子 rename 成 .sending.<pid>，避免与 shell 追加并发写冲突；
//    成功行丢弃，可重试失败行追加回 queue，等下一轮。
//  - 401/403 或缺少配置：保留全部待发行并停止本轮（token 可能稍后恢复）；
//    4xx（非 408/429）视为毒消息丢弃，避免坏数据永久堵队列。

static NSString *WDTrim(NSString *s) {
    if (![s isKindOfClass:[NSString class]]) return @"";
    return [s stringByTrimmingCharactersInSet:
            [NSCharacterSet whitespaceAndNewlineCharacterSet]];
}

static NSString *WDMachine(void) {
    struct utsname u;
    if (uname(&u) == 0) {
        return [NSString stringWithUTF8String:u.machine] ?: @"";
    }
    return @"";
}

// 同步 POST 一行 JSON；返回 HTTP 状态码（网络错误为 -1），*ok 表示服务端接受。
static NSInteger WDPostLine(NSURL *url, NSString *token, NSString *line, BOOL *ok) {
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:url];
    req.HTTPMethod = @"POST";
    req.timeoutInterval = 8.0;
    [req setValue:@"application/json; charset=utf-8" forHTTPHeaderField:@"Content-Type"];
    if (token.length) {
        [req setValue:[NSString stringWithFormat:@"Bearer %@", token]
  forHTTPHeaderField:@"Authorization"];
    }
    req.HTTPBody = [line dataUsingEncoding:NSUTF8StringEncoding];

    __block NSInteger code = 0;
    __block NSData *data = nil;
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    NSURLSessionDataTask *task =
        [[NSURLSession sharedSession] dataTaskWithRequest:req
        completionHandler:^(NSData *d, NSURLResponse *r, NSError *e) {
            if ([r isKindOfClass:[NSHTTPURLResponse class]]) {
                code = ((NSHTTPURLResponse *)r).statusCode;
            }
            if (d) data = d;
            if (e && code == 0) code = -1;
            dispatch_semaphore_signal(sem);
        }];
    [task resume];
    dispatch_semaphore_wait(sem,
        dispatch_time(DISPATCH_TIME_NOW, (int64_t)(10 * NSEC_PER_SEC)));

    BOOL accepted = (code >= 200 && code < 300);
    if (accepted && data.length) {
        id obj = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
        if ([obj isKindOfClass:[NSDictionary class]] &&
            [[obj objectForKey:@"ok"] isEqual:@NO]) {
            accepted = NO;
        }
    }
    if (ok) *ok = accepted;
    return code;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        NSString *cmd = nil;
        NSString *pref = nil;
        NSString *queue = nil;
        NSString *baseOverride = nil;

        for (int i = 1; i < argc; i++) {
            NSString *a = [NSString stringWithUTF8String:argv[i]];
            if ([a isEqualToString:@"flush"]) {
                cmd = a;
            } else if ([a isEqualToString:@"--pref"] && i + 1 < argc) {
                pref = [NSString stringWithUTF8String:argv[++i]];
            } else if ([a isEqualToString:@"--queue"] && i + 1 < argc) {
                queue = [NSString stringWithUTF8String:argv[++i]];
            } else if ([a isEqualToString:@"--base"] && i + 1 < argc) {
                baseOverride = [NSString stringWithUTF8String:argv[++i]];
            }
        }

        if (![cmd isEqualToString:@"flush"] || queue.length == 0) {
            fprintf(stderr, "usage: hbwxrobot-report flush --pref <plist> --queue <jsonl>\n");
            return 2;
        }

        NSFileManager *fm = [NSFileManager defaultManager];
        if (![fm fileExistsAtPath:queue]) return 0;

        // 原子取走队列，避免和 shell 追加互相覆盖。
        NSString *sending = [queue stringByAppendingFormat:@".sending.%d", getpid()];
        NSError *moveErr = nil;
        if (![fm moveItemAtPath:queue toPath:sending error:&moveErr]) {
            // 已被另一个 reporter 取走，或暂时不可读；下一轮再试。
            return 0;
        }

        NSString *content =
            [NSString stringWithContentsOfFile:sending
                                      encoding:NSUTF8StringEncoding
                                         error:nil] ?: @"";
        NSMutableArray<NSString *> *lines =
            [[content componentsSeparatedByString:@"\n"] mutableCopy];

        NSString *base = WDTrim(baseOverride);
        NSString *token = @"";
        if (pref.length) {
            NSDictionary *cfg =
                [NSDictionary dictionaryWithContentsOfFile:pref];
            if ([cfg isKindOfClass:[NSDictionary class]]) {
                if (!base.length) base = WDTrim([cfg objectForKey:@"baseURL"]);
                token = WDTrim([cfg objectForKey:@"token"]);
            }
        }
        if (!base.length) {
            base = WDTrim([[NSProcessInfo processInfo].environment
                            objectForKey:@"HB_BASE_URL"]);
        }

        NSURL *url = nil;
        if (base.length) {
            if (![base hasPrefix:@"http://"] && ![base hasPrefix:@"https://"]) {
                base = [@"http://" stringByAppendingString:base];
            }
            while ([base hasSuffix:@"/"]) {
                base = [base substringToIndex:base.length - 1];
            }
            url = [NSURL URLWithString:
                [base stringByAppendingString:@"/api/robot/watchdog/event"]];
        }

        NSMutableArray<NSString *> *retry = [NSMutableArray array];
        BOOL configBlocking = (!url || !token.length);

        NSUInteger i = 0;
        for (; i < lines.count; i++) {
            NSString *line = WDTrim(lines[i]);
            if (!line.length) continue;

            if (configBlocking) {
                [retry addObject:line];
                continue;
            }

            BOOL accepted = NO;
            NSInteger code = WDPostLine(url, token, line, &accepted);
            if (accepted) continue;

            if (code == 401 || code == 403) {
                // 令牌失效/无权限：本轮剩余全部保留，等配置恢复。
                [retry addObject:line];
                i++;
                for (; i < lines.count; i++) {
                    NSString *rest = WDTrim(lines[i]);
                    if (rest.length) [retry addObject:rest];
                }
                break;
            }
            if (code >= 400 && code < 500 && code != 408 && code != 429) {
                // 400/404/413 等：消息本身有问题，丢弃以免永久堵队列。
                fprintf(stderr, "watchdog event dropped code=%ld\n", (long)code);
                continue;
            }
            // 网络错误 / 5xx / 408 / 429：保留重试。
            [retry addObject:line];
        }

        if (retry.count) {
            NSString *tail =
                [[retry componentsJoinedByString:@"\n"] stringByAppendingString:@"\n"];
            NSFileHandle *h = [NSFileHandle fileHandleForWritingAtPath:queue];
            if (h) {
                [h seekToEndOfFile];
                [h writeData:[tail dataUsingEncoding:NSUTF8StringEncoding]];
                [h closeFile];
            } else {
                [tail writeToFile:queue atomically:YES
                         encoding:NSUTF8StringEncoding error:nil];
            }
            chmod(queue.fileSystemRepresentation, 0644);
            chown(queue.fileSystemRepresentation, 501, 501);
        }

        [fm removeItemAtPath:sending error:nil];
        return retry.count ? 1 : 0;
    }
}
