// One signed process owns one VM. Only the trusted supervisor can execute it.
// Content travels in bounded pipes. There is no host IP or guest-initiated service.
#import <Foundation/Foundation.h>
#import <Virtualization/Virtualization.h>
#include <fcntl.h>
#include <sys/resource.h>
#include <time.h>
#include <unistd.h>

static VZVirtualMachine *vm;
static VZVirtioSocketConnection *channel;
static dispatch_source_t watchdog, cancel;
static BOOL stopping;
static unsigned attempt;
static uint64_t bootDeadline, connectTimeout;

static uint64_t now(void) { return clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW); }

static unsigned bounded(const char *text, unsigned high) {
    char *end;
    unsigned long n = strtoul(text, &end, 10);
    if (*end || n == 0 || n > high) _exit(2);
    return (unsigned)n;
}

// VM operations are confined to the main queue. A missing or late callback
// is a failed teardown and must never manufacture the success marker.
static void stop(BOOL success) {
    if (stopping) return;
    stopping = YES;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 4 * NSEC_PER_SEC),
                   dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{ _exit(2); });
    if (!vm.canStop) _exit(2);
    [vm stopWithCompletionHandler:^(NSError *error) {
        if (!success || error || vm.state != VZVirtualMachineStateStopped) _exit(2);
        channel = nil;
        vm = nil;
        _exit(write(STDOUT_FILENO, "X", 1) == 1 ? 0 : 2);
    }];
}

static BOOL transfer(int fd, unsigned char *buffer, size_t n, BOOL sending) {
    while (n) {
        ssize_t size = sending ? write(fd, buffer, n) : read(fd, buffer, n);
        if (size < 0 && errno == EINTR) continue;
        if (size <= 0) return NO;
        buffer += size;
        n -= size;
    }
    return YES;
}

static BOOL relay(int from, int to) {
    uint32_t header;
    if (!transfer(from, (unsigned char *)&header, sizeof(header), NO)) return NO;
    uint32_t n = ntohl(header);
    if (!n || n > 131072) return NO;
    unsigned char *body = malloc(n);
    if (!body) return NO;
    BOOL ok = transfer(from, body, n, NO)
        && transfer(to, (unsigned char *)&header, sizeof(header), YES)
        && transfer(to, body, n, YES);
    free(body);
    return ok;
}

static void connectBridge(void) {
    if (stopping) return;
    if (now() >= bootDeadline) { stop(NO); return; }
    VZVirtioSocketDevice *device = (VZVirtioSocketDevice *)vm.socketDevices.firstObject;
    unsigned current = ++attempt;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, connectTimeout), dispatch_get_main_queue(), ^{
        if (current == attempt) stop(NO);
    });
    [device connectToPort:5200 completionHandler:^(VZVirtioSocketConnection *connection, NSError *error) {
        if (stopping) return;
        ++attempt;
        if (!connection || error) {
            // Refused while Linux is booting. Never retry an established channel.
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 100 * NSEC_PER_MSEC),
                           dispatch_get_main_queue(), ^{ connectBridge(); });
            return;
        }
        channel = connection;
        int fd = connection.fileDescriptor;
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
            BOOL ok = fcntl(fd, F_SETFL, 0) == 0
                && relay(fd, STDOUT_FILENO)  // ready
                && relay(STDIN_FILENO, fd)   // one authorized request
                && relay(fd, STDOUT_FILENO); // one private response
            dispatch_async(dispatch_get_main_queue(), ^{ stop(ok); });
        });
    }];
}

static VZVirtualMachineConfiguration *configuration(BOOL fast, unsigned cpus, unsigned gib) {
    NSURL *root = [NSURL fileURLWithPath:@"/Library/Application Support/KidsHarness/Runtime"];
    VZLinuxBootLoader *loader = [[VZLinuxBootLoader alloc]
        initWithKernelURL:[root URLByAppendingPathComponent:@"kernel"]];
    loader.commandLine = @"root=/dev/vda ro rootfstype=squashfs rootwait init=/init quiet panic=-1";
    VZVirtualMachineConfiguration *config = [VZVirtualMachineConfiguration new];
    config.bootLoader = loader;
    config.CPUCount = cpus;
    config.memorySize = (uint64_t)gib << 30;
    config.networkDevices = @[];
    config.directorySharingDevices = @[];
    config.serialPorts = @[];
    config.memoryBalloonDevices = @[];
    config.entropyDevices = @[[[VZVirtioEntropyDeviceConfiguration alloc] init]];
    config.socketDevices = @[[[VZVirtioSocketDeviceConfiguration alloc] init]];
    NSMutableArray *disks = [NSMutableArray array];
    for (NSString *name in @[@"root.sqfs", fast ? @"fast.sqfs" : @"code.sqfs"]) {
        VZDiskImageStorageDeviceAttachment *disk = [[VZDiskImageStorageDeviceAttachment alloc]
            initWithURL:[root URLByAppendingPathComponent:name] readOnly:YES error:NULL];
        if (!disk || !disk.isReadOnly) _exit(2);
        [disks addObject:[[VZVirtioBlockDeviceConfiguration alloc] initWithAttachment:disk]];
    }
    config.storageDevices = disks;
    if (![config validateWithError:NULL]) _exit(2);
    return config;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        pid_t parent = getppid();
        struct rlimit limit = {0, 0};
        if (argc != 8 || !getuid() || parent <= 1 || nice(10) < 0
            || setrlimit(RLIMIT_CORE, &limit)) return 2;
        BOOL fast = strcmp(argv[1], "fast") == 0;
        if (!fast && strcmp(argv[1], "code")) return 2;
        unsigned cpus = bounded(argv[2], fast ? 4 : 8);
        unsigned gib = bounded(argv[3], fast ? 12 : 40);
        uint64_t start = now();
        bootDeadline = start + bounded(argv[4], 20) * NSEC_PER_SEC;
        connectTimeout = bounded(argv[5], 2) * NSEC_PER_SEC;
        uint64_t deadline = start + bounded(argv[6], fast ? 55 : 235) * NSEC_PER_SEC;
        int heartbeat = bounded(argv[7], INT_MAX);
        if (heartbeat <= 2 || fcntl(heartbeat, F_SETFL, O_NONBLOCK)) return 2;
        signal(SIGPIPE, SIG_IGN);
        signal(SIGTERM, SIG_IGN);
        dispatch_queue_t queue = dispatch_get_main_queue();
        cancel = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, queue);
        dispatch_source_set_event_handler(cancel, ^{ stop(NO); });
        dispatch_resume(cancel);
        __block uint64_t pulse = start;
        watchdog = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, queue);
        dispatch_source_set_timer(watchdog, DISPATCH_TIME_NOW, 100 * NSEC_PER_MSEC, 0);
        dispatch_source_set_event_handler(watchdog, ^{
            char buffer[64];
            ssize_t n = read(heartbeat, buffer, sizeof(buffer));
            if (n > 0) pulse = now();
            if (!n || getppid() != parent || now() - pulse >= 2 * NSEC_PER_SEC
                || now() >= deadline) stop(NO);
        });
        dispatch_resume(watchdog);
        vm = [[VZVirtualMachine alloc] initWithConfiguration:configuration(fast, cpus, gib)
                                                      queue:queue];
        [vm startWithCompletionHandler:^(NSError *error) {
            if (error) stop(NO);
            else connectBridge();
        }];
        dispatch_main();
    }
}
