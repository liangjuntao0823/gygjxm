#include <unistd.h>
#include <signal.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <sys/file.h>
#include <sys/wait.h>
#include <sys/types.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <time.h>
#include <errno.h>
#include <limits.h>

static char kLog[PATH_MAX];
static char kLock[PATH_MAX];
static char kRequest[PATH_MAX];

static void init_paths(void) {
    const char *base = "/var/mobile/Library/Preferences";
    if (access("/rootfs/var/mobile/Library/Preferences", F_OK) == 0)
        base = "/rootfs/var/mobile/Library/Preferences";
    snprintf(kLog, sizeof(kLog), "%s/com.hb.wxrobot.watchdogd.log", base);
    snprintf(kLock, sizeof(kLock), "%s/com.hb.wxrobot.watchdogd.lock", base);
    snprintf(kRequest, sizeof(kRequest), "%s/com.hb.wxrobot.watchdog.check.request", base);
}

static void run_script(const char *path) {
    fprintf(stderr, "[watchdogd] run_script %s\n", path ? path : "(null)");
    pid_t c = fork();
    if (c == 0) {
        setenv("HB_WATCHDOG_CHILD", "1", 1);
        execl("/bin/sh", "sh", "-c", path, (char *)NULL);
        _exit(127);
    }
    if (c > 0) {
        int st = 0;
        waitpid(c, &st, 0);
    }
}

static int acquire_lock(void) {
    fprintf(stderr, "[watchdogd] acquire lock pid=%d\n", getpid());
    int fd = open(kLock, O_CREAT | O_RDWR, 0644);
    if (fd < 0) {
        fprintf(stderr, "[watchdogd] open lock failed errno=%d\n", errno);
        return -1;
    }
    fchmod(fd, 0644);   /* 设置页以 mobile 探测锁，不能被 umask 收成 600 */
    if (flock(fd, LOCK_EX | LOCK_NB) != 0) {
        fprintf(stderr, "[watchdogd] lock busy errno=%d, exit\n", errno);
        close(fd);
        return -1;
    }
    fprintf(stderr, "[watchdogd] lock acquired\n");
    return fd;
}

int main(int argc, char **argv) {
    init_paths();
    const char *script = (argc > 1 && argv[1][0]) ? argv[1] : "/usr/bin/hbwxrobot-watchdog";
    const char *check = (argc > 2 && argv[2][0]) ? argv[2] : "/usr/bin/hbwxrobot-watchdog-check";

    pid_t p = fork();
    if (p < 0) return 1;
    if (p > 0) return 0;          /* postinst/launchd parent returns immediately */
    setsid();

    p = fork();                    /* second fork: not a session leader, cannot acquire controlling tty */
    if (p < 0) return 1;
    if (p > 0) return 0;
    setsid();

    int lfd = open(kLog, O_WRONLY | O_CREAT | O_APPEND, 0644);
    if (lfd >= 0) {
        dup2(lfd, 2);
        close(lfd);
    }
    fprintf(stderr, "[watchdogd] start pid=%d script=%s check=%s\n", getpid(), script, check);

    signal(SIGHUP, SIG_IGN);
    signal(SIGTERM, SIG_IGN);
    signal(SIGINT, SIG_IGN);

    int lockfd = acquire_lock();   /* only one loop instance */
    if (lockfd < 0) return 0;

    time_t last_main = 0;
    for (;;) {
        time_t now = time(NULL);
        if (last_main == 0 || now - last_main >= 60) {
            run_script(script);
            last_main = now;
        }
        if (access(kRequest, F_OK) == 0) {
            run_script(check);
            unlink(kRequest);
        }
        sleep(5);
    }
    return 0;
}
