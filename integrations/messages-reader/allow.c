/* allow-chats: the one way to change which chats the Messages reader may read (docs/board/MINI-SETUP.md E). The user runs it:
 *     sudo -k /Library/agent-infra-messages/allow-chats
 *
 * The hub's page only writes a WISH: ~/Library/Application Support/agent-infra/messages-wish, one chat id per line. Any program
 * of the user can write that file, so it is taken for hostile: nothing but ids, bounded, read once and with the user's rights.
 * This program shows what would be added and removed, by the names that the Messages reader gives, asks on the terminal, and
 * writes the list of locked.h in one step. WHAT IS WRITTEN IS WHAT WAS SHOWN: the wish is not looked at again, and if the list
 * changed meanwhile nothing is written.
 *
 * The names come from the reader, never from the wish. Its socket is in root's folder, so nobody can answer in its place. A
 * chat whose name it cannot give is not added. The moment from which a chat is read is set here, after the yes: messages from
 * before are never given, whatever the wish says.
 *
 * It takes no argument and nothing from the environment but SUDO_UID, which sudo sets. It starts no other program.
 * Exit: 0 done or nothing to do, 1 refused or answered with no, 2 wrong use. */

#include "locked.h"

#include <grp.h>
#include <pwd.h>
#include <signal.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <termios.h>
#include <time.h>

#define WISH "/Library/Application Support/agent-infra/messages-wish"
#define PATHS 1024
#define REPLY_MAX 8192
#define NAME_BYTES 480
#define SHOWN 60       /* characters of a name */
#define SHOWN_WHO 5    /* numbers or addresses of a chat */
#define WAIT_S 20

static struct chat_allowed now_list[ALLOW_CHATS], again[ALLOW_CHATS], wish[ALLOW_CHATS], next_list[ALLOW_CHATS];

static int refuse(const char *why) {
    fprintf(stderr, "allow-chats: %s Nothing was changed.\n", why);
    return 1;
}

/* ---- outside words on the terminal -------------------------------------------------------------- */
static unsigned code_point(const unsigned char *s, size_t len) {
    if (len == 1) return s[0];
    unsigned v = s[0] & (0xFFu >> (len + 1));
    for (size_t i = 1; i < len; i++) v = v << 6 | (s[i] & 0x3Fu);
    return v;
}

/* a character that could steer the terminal, turn the direction of a line, or not be seen */
static int hidden(unsigned c) {
    return c < 0x20 || (c >= 0x7F && c <= 0xA0) || c == 0xAD || c == 0x34F || c == 0x61C || c == 0x115F || c == 0x1160 ||
           c == 0x1680 || c == 0x17B4 || c == 0x17B5 || (c >= 0x180B && c <= 0x180F) || (c >= 0x2000 && c <= 0x200F) ||
           (c >= 0x2028 && c <= 0x202F) || (c >= 0x205F && c <= 0x206F) || c == 0x2800 || c == 0x3000 || c == 0x3164 ||
           (c >= 0xE000 && c <= 0xF8FF) || (c >= 0xFE00 && c <= 0xFE0E) || c == 0xFEFF || c == 0xFFA0 ||
           (c >= 0xFFF0 && c <= 0xFFFB) || c >= 0xE0000;
}

/* prints outside words in one short line: hidden characters as <U+202E>, broken ones as <?>, several spaces as one */
static void show(const unsigned char *s, size_t n) {
    int shown = 0, space = 0;
    for (size_t i = 0; i < n;) {
        size_t len = utf8_len(s + i, n - i);
        if (s[i] < 0x80) len = 1;
        if (shown >= SHOWN) {
            fputs("...", stdout);
            return;
        }
        unsigned c = len ? code_point(s + i, len) : 0;
        if (len == 0) {
            fputs("<?>", stdout);
            len = 1;
            shown += 3;
        } else if (hidden(c)) {
            shown += printf("<U+%04X>", c);
        } else if (!(c == ' ' && space)) {
            if (c == '"' || c == '\\' || c == '<') putchar('\\');
            fwrite(s + i, 1, len, stdout);
            shown++;
        }
        space = c == ' ';
        i += len;
    }
}

/* ---- asking the reader for one name --------------------------------------------------------------- */
static int unhex(const char **p, unsigned char *to, size_t max, size_t *n) {
    static const char digits[] = "0123456789abcdef";
    const char *s = *p;
    *n = 0;
    if (*s++ != '"') return 0;
    while (*s != '"') {
        const char *a = *s ? strchr(digits, s[0]) : NULL;
        const char *b = a && s[1] ? strchr(digits, s[1]) : NULL;
        if (b == NULL || *n >= max) return 0;
        to[(*n)++] = (unsigned char)((a - digits) << 4 | (b - digits));
        s += 2;
    }
    *p = s + 1;
    return 1;
}

static int skip(const char **p, const char *what) {
    size_t n = strlen(what);
    if (strncmp(*p, what, n) != 0) return 0;
    *p += n;
    return 1;
}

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

/* prints one chat. 1 shown, 0 there is no such chat, -1 the reader did not give its name */
static int show_chat(const char *chat, const char *mark) {
    static char reply[REPLY_MAX];
    static unsigned char name[NAME_BYTES], who[SHOWN_WHO][256], rest[256];
    size_t name_len, who_len[SHOWN_WHO], rest_len;
    if (!ask_name(chat, reply)) return -1;
    const char *p = reply;
    if (skip(&p, "{\"end\":true,")) return 0;
    if (!skip(&p, "{\"name\":") || !unhex(&p, name, sizeof name, &name_len) || !skip(&p, ",\"members\":")) return -1;
    char *stop;
    long members = strtol(p, &stop, 10);
    p = stop;
    if (members < 0 || !skip(&p, ",\"handles\":[")) return -1;
    int n = 0;
    while (*p != ']') {
        if (n > 0 && !skip(&p, ",")) return -1;
        int keep = n < SHOWN_WHO;
        if (!unhex(&p, keep ? who[n] : rest, 256, keep ? &who_len[n] : &rest_len)) return -1;
        n++;
    }
    if (!skip(&p, "]}\n{\"end\":true,")) return -1;
    if (n > SHOWN_WHO) n = SHOWN_WHO;
    printf("  %s ", mark);
    if (name_len > 0) {
        putchar('"');
        show(name, name_len);
        fputs("\", ", stdout);
    } else {
        fputs("no name, ", stdout);
    }
    printf("%ld other %s", members, members == 1 ? "person" : "people");
    for (int i = 0; i < n; i++) {
        fputs(i ? ", " : ": ", stdout);
        show(who[i], who_len[i]);
    }
    if (members > n) fputs(n ? ", ..." : "", stdout);
    putchar('\n');
    return 1;
}

/* ---- the wish ------------------------------------------------------------------------------------ */
/* the user who ran sudo; 0 when it cannot be told */
static uid_t the_user(void) {
#ifdef TEST_BASE
    return getuid();
#else
    const char *said = getenv("SUDO_UID");
    if (said == NULL || *said < '1' || *said > '9' || strlen(said) > 9 || strspn(said, "0123456789") != strlen(said)) return 0;
    return (uid_t)strtoul(said, NULL, 10);
#endif
}

/* opened with the user's own rights, so that it leads to nothing the user could not read anyway. -1: no wish as it must be */
static int read_wish(uid_t user) {
    static char buf[ALLOW_MAX + 1];
    char path[PATHS];
#ifdef TEST_BASE
    const char *home = TEST_BASE;
#else
    struct passwd *pw = getpwuid(user);
    if (pw == NULL || pw->pw_dir == NULL || pw->pw_dir[0] != '/') return -1;
    const char *home = pw->pw_dir;
    gid_t group = pw->pw_gid;
#endif
    int w = snprintf(path, sizeof path, "%s%s", home, WISH);
    if (w < 0 || (size_t)w >= sizeof path) return -1;
#ifndef TEST_BASE
    if (setgroups(1, &group) != 0 || setegid(group) != 0 || seteuid(user) != 0) return -1;
#endif
    int fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    struct stat st;
    ssize_t len = -1;
    if (fd >= 0 && fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_uid == user) len = read_whole(fd, buf, sizeof buf);
    if (fd >= 0) close(fd);
#ifndef TEST_BASE
    if (seteuid(0) != 0 || setegid(0) != 0) return -1;
#endif
    return len < 0 ? -1 : parse_list(buf, (size_t)len, 0, wish);
}

/* ---- writing the list ------------------------------------------------------------------------------ */
static int same(const struct chat_allowed *a, int n, const struct chat_allowed *b, int m) {
    if (n != m) return 0;
    for (int i = 0; i < n; i++)
        if (a[i].since_us != b[i].since_us || strcmp(a[i].id, b[i].id) != 0) return 0;
    return 1;
}

static int write_list(int dir, int n) {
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

/* only the word yes, typed on the terminal after the question */
static int says_yes(void) {
    char said[64];
    int tty = open("/dev/tty", O_RDWR | O_NOCTTY | O_CLOEXEC);
    if (tty < 0) return 0;
    fflush(stdout);
    int yes = 0;
    static const char ask[] = "\nWrite this? Type yes or no: ";
    if (tcflush(tty, TCIFLUSH) == 0 && write(tty, ask, sizeof ask - 1) == (ssize_t)(sizeof ask - 1)) {
        ssize_t n = read(tty, said, sizeof said);
        yes = n == 4 && memcmp(said, "yes\n", 4) == 0;
    }
    close(tty);
    return yes;
}

static int find(const struct chat_allowed *list, int n, const char *id) {
    for (int i = 0; i < n; i++)
        if (strcmp(list[i].id, id) == 0) return i;
    return -1;
}

int main(int argc, char **argv) {
    if (argc == 2 && strcmp(argv[1], "--version") == 0) {
        printf("%d\n", SOURCE_VERSION);
        return 0;
    }
    if (argc != 1) {
        fprintf(stderr, "usage: sudo -k %s/allow-chats\n", LOCKED_FOLDER);
        return 2;
    }
    signal(SIGPIPE, SIG_IGN);
    umask(022);
    uid_t user = the_user();
#ifdef TEST_BASE
    int fit = geteuid() == ROOT_UID;
#else
    int fit = geteuid() == 0 && user != 0;
#endif
    if (!fit) {
        fprintf(stderr, "allow-chats: run it with sudo, as yourself: sudo -k %s/allow-chats\n", LOCKED_FOLDER);
        return 2;
    }
    if (!isatty(STDOUT_FILENO)) return refuse("It has to run in a Terminal window.");
    int dir = open_locked();
    if (dir < 0) return refuse("Its folder is not root's alone, so nothing in it counts. Install the reader again.");
    int n_now = read_locked(dir, now_list), had = n_now;
    if (n_now < 0) n_now = 0;
    int n_wish = read_wish(user);
    if (n_wish < 0) return refuse("There is no choice from the Settings page to take over, or it is not as it must be. Choose the chats there again.");

    int n_next = 0, added = 0, removed = 0, kept = 0, unknown = 0;
    puts("Chats that the Messages reader may give to the hub, and so to every program that runs as you.");
    if (had < 0) puts("The list there is now is missing or not as it must be: it allows nothing and is written anew.");
    for (int i = 0; i < n_wish; i++) {
        int k = find(now_list, n_now, wish[i].id);
        if (k >= 0) {
            next_list[n_next++] = now_list[k];
            kept++;
        }
    }
    for (int i = 0; i < n_wish; i++) {
        if (find(now_list, n_now, wish[i].id) >= 0) continue;
        if (added + unknown == 0) puts("\nADDED, from now on, nothing older:");
        int got = show_chat(wish[i].id, "+");
        if (got < 0) return refuse("The Messages reader did not give the name of a chat. Is it running, with Full Disk Access?");
        if (got == 0) {
            puts("  (one that is not in Messages: left out)");
            unknown++;
            continue;
        }
        next_list[n_next] = wish[i];
        next_list[n_next++].since_us = -1;
        added++;
    }
    for (int i = 0; i < n_now; i++) {
        if (find(wish, n_wish, now_list[i].id) >= 0) continue;
        if (removed++ == 0) puts("\nREMOVED:");
        if (show_chat(now_list[i].id, "-") != 1) {
            fputs("  - its name cannot be looked up: ", stdout);
            show((const unsigned char *)now_list[i].id, strlen(now_list[i].id));
            putchar('\n');
        }
    }
    printf("\n%d added, %d removed, %d as before.\n", added, removed, kept);
    if (added == 0 && removed == 0 && had >= 0) {
        puts("There is nothing to change.");
        return 0;
    }
    if (!says_yes()) {
        puts("Nothing was changed.");
        return 1;
    }
    struct timespec t;
    if (clock_gettime(CLOCK_REALTIME, &t) != 0) return refuse("There is no time.");
    for (int i = 0; i < n_next; i++)
        if (next_list[i].since_us < 0) next_list[i].since_us = (long long)t.tv_sec * 1000000 + t.tv_nsec / 1000;
    int n_again = read_locked(dir, again);
    if ((n_again < 0) != (had < 0) || (had >= 0 && !same(now_list, n_now, again, n_again)))
        return refuse("The list changed while you were reading. Run it again.");
    if (!write_list(dir, n_next)) return refuse("The list could not be written.");
    printf("Written. %d chat%s allowed.\n", n_next, n_next == 1 ? " is" : "s are");
    return 0;
}
