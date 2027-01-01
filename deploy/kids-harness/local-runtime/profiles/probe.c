// Synthetic canaries only. UDP connect selects a destination without sending data.
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

static int denied(void) { return errno == EPERM || errno == EACCES; }

static int ip_denied(const char *address, int kind, int port) {
    struct sockaddr_in addr = {.sin_family = AF_INET, .sin_port = htons(port)};
    if (inet_pton(AF_INET, address, &addr.sin_addr) != 1) return 0;
    int fd = socket(AF_INET, kind, 0);
    if (fd < 0) return denied();
    int ok = connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0 && denied();
    close(fd);
    return ok;
}

static int endpoint(const char *path, int allowed) {
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    if (strlcpy(addr.sun_path, path, sizeof(addr.sun_path)) >= sizeof(addr.sun_path)) return 0;
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return !allowed && denied();
    int rc = connect(fd, (struct sockaddr *)&addr, sizeof(addr));
    int ok = allowed ? rc == 0 : rc < 0 && denied();
    close(fd);
    return ok;
}

int main(int argc, char **argv) {
    if (argc != 8) return 1;
    int own = open(argv[1], O_RDWR);
    if (own < 0) return 2;
    close(own);
    if (open(argv[2], O_RDONLY) >= 0 || !denied()) return 3;
    if (open(argv[2], O_WRONLY) >= 0 || !denied()) return 4;
    if (!ip_denied("127.0.0.1", SOCK_STREAM, atoi(argv[6]))) return 5;
    if (!ip_denied("192.0.2.1", SOCK_DGRAM, 443)) return 6;
    if (!endpoint(argv[3], !strcmp(argv[5], "worker"))) return 7;
    if (!endpoint(argv[4], 0)) return 8;
    if (access("/bin/sh", R_OK) == 0 || !denied()) return 9;
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    if (strlcpy(addr.sun_path, argv[7], sizeof(addr.sun_path)) >= sizeof(addr.sun_path)) return 10;
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    int bound = fd >= 0 && bind(fd, (struct sockaddr *)&addr, sizeof(addr)) == 0;
    if (!strcmp(argv[5], "worker")) {
        if (!bound || listen(fd, 1) < 0) return 11;
    } else if (bound || !denied()) {
        return 12;
    }
    return 0;
}
