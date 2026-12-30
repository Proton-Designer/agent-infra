/* What messages-reader (reader.c) and allow-chats (allow.c) share: where the list of allowed chats is, when it counts, and
 * how it is read. docs/board/MINI-SETUP.md E.
 *
 * THE LIST is /Library/agent-infra-messages/allowed: one line per chat, "<microseconds since 1970> <chat id>". It counts only
 * when it is a regular file, and it and every folder above it belong to root, nobody else can write them, and none of them is
 * a link. Anything else: nothing is allowed. No setting, request or environment variable names another place.
 *
 * Tests alone move it, at compile time: -DTEST_BASE="..." is then the folder that stands for "/", and -DTEST_ROOT_UID=... the
 * user id that stands for root. */
#ifndef LOCKED_H
#define LOCKED_H

#define _GNU_SOURCE 1      /* Linux: struct ucred */
#define _DARWIN_C_SOURCE 1 /* macOS: getpeereid, st_mtimespec */

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#define SOURCE_VERSION 3 /* raise it whenever a file of this folder changes: the hub says when the installed one is older */

#ifdef TEST_BASE
#define TOP TEST_BASE
#define ROOT_UID ((uid_t)(TEST_ROOT_UID))
#else
#define TOP ""
#define ROOT_UID ((uid_t)0)
#endif
#define LOCKED_FOLDER TOP "/Library/agent-infra-messages"
#define SOCKET_PATH LOCKED_FOLDER "/reader.sock"

#define ALLOW_MAX 65536
#define ALLOW_CHATS 256
#define CHAT_ID_MAX 500

struct chat_allowed {
    char id[CHAT_ID_MAX + 1];
    long long since_us;
};

/* how many bytes the UTF-8 character at s takes; 0 when it is not one */
static size_t utf8_len(const unsigned char *s, size_t n) {
    unsigned char c = s[0], lo = 0x80, hi = 0xBF;
    size_t len;
    if (c >= 0xC2 && c <= 0xDF) {
        len = 2;
    } else if (c >= 0xE0 && c <= 0xEF) {
        len = 3;
        if (c == 0xE0) lo = 0xA0;
        if (c == 0xED) hi = 0x9F;
    } else if (c >= 0xF0 && c <= 0xF4) {
        len = 4;
        if (c == 0xF0) lo = 0x90;
        if (c == 0xF4) hi = 0x8F;
    } else {
        return 0;
    }
    if (n < len || s[1] < lo || s[1] > hi) return 0;
    for (size_t i = 2; i < len; i++)
        if (s[i] < 0x80 || s[i] > 0xBF) return 0;
    return len;
}

/* root's, and nobody else can write it */
static int is_roots(const struct stat *st) { return st->st_uid == ROOT_UID && (st->st_mode & 022) == 0; }

/* the folder of the list, reached from the top one step at a time; -1 when a step is a link, not root's, or writable */
static int open_locked(void) {
    static const char *const steps[] = {"Library", "agent-infra-messages"};
    int fd = open(TOP "/", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    struct stat st;
    for (size_t i = 0; fd >= 0; i++) {
        if (fstat(fd, &st) != 0 || !S_ISDIR(st.st_mode) || !is_roots(&st)) {
            close(fd);
            return -1;
        }
        if (i == sizeof steps / sizeof steps[0]) return fd;
        int next = openat(fd, steps[i], O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        close(fd);
        fd = next;
    }
    return -1;
}

/* a whole small file into buf (`size` bytes); its length, or -1 when it does not fit or cannot be read */
static ssize_t read_whole(int fd, char *buf, size_t size) {
    size_t len = 0;
    for (;;) {
        ssize_t got = read(fd, buf + len, size - len);
        if (got < 0 && errno == EINTR) continue;
        if (got < 0) return -1;
        if (got == 0) return (ssize_t)len;
        len += (size_t)got;
        if (len >= size) return -1;
    }
}

/* the lines of a list: with `times` "<microseconds> <chat id>", else "<chat id>" alone. Their number, or -1 when a single one
 * is not as it must be, comes twice, or there are too many */
static int parse_list(const char *buf, size_t len, int times, struct chat_allowed *list) {
    int n = 0;
    size_t at = 0;
    while (at < len) {
        const char *end = memchr(buf + at, '\n', len - at);
        if (end == NULL || n >= ALLOW_CHATS) return -1;
        size_t stop = (size_t)(end - buf), i = at;
        long long since = 0;
        if (times) {
            while (i < stop && i - at < 18 && buf[i] >= '0' && buf[i] <= '9') since = since * 10 + (buf[i++] - '0');
            if (i == at || i >= stop || buf[i] != ' ') return -1;
            i++;
        }
        size_t id_len = stop - i;
        if (id_len == 0 || id_len > CHAT_ID_MAX) return -1;
        for (size_t k = i; k < stop;) {
            unsigned char c = (unsigned char)buf[k];
            size_t step = c < 0x80 ? 1 : utf8_len((const unsigned char *)buf + k, stop - k);
            if (c < 0x20 || c == 0x7F || step == 0) return -1;
            k += step;
        }
        memcpy(list[n].id, buf + i, id_len);
        list[n].id[id_len] = '\0';
        list[n].since_us = since;
        for (int k = 0; k < n; k++)
            if (strcmp(list[k].id, list[n].id) == 0) return -1;
        n++;
        at = stop + 1;
    }
    return n;
}

/* the list as it stands in the folder `dir`. How many chats it allows; -1: missing or not as it must be, so none */
static int read_locked(int dir, struct chat_allowed *list) {
    static char buf[ALLOW_MAX + 1];
    int fd = openat(dir, "allowed", O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return -1;
    struct stat st;
    ssize_t len = -1;
    if (fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && is_roots(&st) && st.st_nlink == 1) len = read_whole(fd, buf, sizeof buf);
    close(fd);
    return len < 0 ? -1 : parse_list(buf, (size_t)len, 1, list);
}

#endif
