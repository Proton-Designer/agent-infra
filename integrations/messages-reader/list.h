/* What allow-chats (allow.c) and chats-helper (chats.c), the two programs of root's that write the list of locked.h, share:
 * asking the reader whether a chat is there, and writing the list in one step. The reader does not include this file. */
#ifndef LIST_H
#define LIST_H

#include "locked.h"

#include <stdlib.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>

#define REPLY_MAX 8192
#define WAIT_S 20

/* the answer to NAME <chat id> in `reply`, ended by NUL. 0 when there is none */
static int ask_name(const char *chat, char *reply) {
    char line[CHAT_ID_MAX + 16];
    int n = snprintf(line, sizeof line, "NAME %s\n", chat);
    struct sockaddr_un at;
    memset(&at, 0, sizeof at);
    at.sun_family = AF_UNIX;
    if (n < 0 || (size_t)n >= sizeof line || sizeof SOCKET_PATH > sizeof at.sun_path) return 0;
    memcpy(at.sun_path, SOCKET_PATH, sizeof SOCKET_PATH);
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return 0;
    struct timeval wait = {WAIT_S, 0};
    size_t len = 0;
    int good = setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &wait, sizeof wait) == 0 &&
               connect(fd, (struct sockaddr *)&at, sizeof at) == 0 && send(fd, line, (size_t)n, 0) == n;
    while (good) {
        ssize_t got = recv(fd, reply + len, REPLY_MAX - 1 - len, 0);
        if (got < 0 && errno == EINTR) continue;
        if (got < 0) good = 0;
        if (got <= 0) break;
        len += (size_t)got;
        if (len >= REPLY_MAX - 1) good = 0;
    }
    close(fd);
    reply[len] = '\0';
    return good && strlen(reply) == len;
}

/* ---- writing the list ------------------------------------------------------------------------------ */
static int same(const struct chat_allowed *a, int n, const struct chat_allowed *b, int m) {
    if (n != m) return 0;
    for (int i = 0; i < n; i++)
        if (a[i].since_us != b[i].since_us || strcmp(a[i].id, b[i].id) != 0) return 0;
    return 1;
}

static int write_list(int dir, const struct chat_allowed *next_list, int n) {
    static char buf[ALLOW_CHATS * (CHAT_ID_MAX + 24)];
    size_t len = 0;
    for (int i = 0; i < n; i++) {
        int w = snprintf(buf + len, sizeof buf - len, "%lld %s\n", next_list[i].since_us, next_list[i].id);
        if (w < 0 || (size_t)w >= sizeof buf - len) return 0;
        len += (size_t)w;
    }
    if (len > ALLOW_MAX) return 0;
    unlinkat(dir, "allowed.new", 0); /* one left behind by a crash */
    int fd = openat(dir, "allowed.new", O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) return 0;
    size_t at = 0;
    while (at < len) {
        ssize_t put = write(fd, buf + at, len - at);
        if (put < 0 && errno == EINTR) continue;
        if (put <= 0) break;
        at += (size_t)put;
    }
    int good = at == len && fchmod(fd, 0644) == 0 && fsync(fd) == 0;
    if (close(fd) != 0) good = 0;
    if (good && renameat(dir, "allowed.new", dir, "allowed") == 0) {
        fsync(dir);
        return 1;
    }
    unlinkat(dir, "allowed.new", 0);
    return 0;
}

static int find(const struct chat_allowed *list, int n, const char *id) {
    for (int i = 0; i < n; i++)
        if (strcmp(list[i].id, id) == 0) return i;
    return -1;
}

#endif
