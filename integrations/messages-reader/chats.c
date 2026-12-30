/* chats-helper: lets the console change which chats the Messages reader may read (docs/board/MINI-SETUP.md E). It runs as
 * root, started by launchd when somebody connects to chats.sock in root's folder. The hub decides nothing: it passes on the
 * wanted list and the password that was typed, and this program checks the password itself.
 *
 * ONE connection, one request, ended by the client closing its side:
 *     PING                                      is it there
 *     SET <n>\n<password>\n<chat id>\n x n      the whole wanted list. The password may be empty when nothing is added
 *     PASS\n<old password>\n<new password>      change the password
 * The answer is "OK", for SET followed by "+<id>" (added), "-<id>" (removed) and "?<id>" (not in Messages, left out) lines,
 * and "END". Or it is one line "ERR <code>[ <seconds to wait>]".
 *
 * THE PASSWORD is kept as a salted PBKDF2 hash in a file only root can read. It is never written anywhere else, never logged
 * and never an argument. Wrong ones are counted in root's folder: from the third one on the next try has to wait, twice as
 * long each time, and a restart changes nothing about that.
 *
 *     chats-helper set-password    as root, on a terminal: install.sh runs it
 *
 * Only code words are logged. It starts no other program and reads nothing from the environment. */

#include "list.h"

#include <poll.h>
#include <signal.h>
#include <sys/stat.h>
#include <termios.h>
#include <time.h>
#ifdef __APPLE__
#include <CommonCrypto/CommonKeyDerivation.h>
#else
#include <openssl/evp.h>
#endif
#if defined(__APPLE__) && !defined(TEST_BASE)
#include <launch.h>
#endif

#define CHATS_SOCKET LOCKED_FOLDER "/chats.sock"
#define ROUNDS 600000
#define SALT_BYTES 16
#define HASH_BYTES 32
#define PASSWORD_MIN 8
#define PASSWORD_MAX 128
#define REQUEST_MAX (ALLOW_CHATS * (CHAT_ID_MAX + 2) + 2 * PASSWORD_MAX + 64)
#define ANSWER_MAX (3 * ALLOW_CHATS * (CHAT_ID_MAX + 2) + 64)
#define REQUEST_MS 3000
#define REPLY_MS 5000
#define FREE_TRIES 2 /* this many wrong ones cost nothing */
#define WAIT_FIRST 30
#define WAIT_MOST 900

static struct chat_allowed now_list[ALLOW_CHATS], again[ALLOW_CHATS], wish[ALLOW_CHATS], next_list[ALLOW_CHATS];
static char request[REQUEST_MAX + 1], out[ANSWER_MAX];
static size_t out_len;

static void say(const char *code) { fprintf(stderr, "chats-helper: %s\n", code); }

static void wipe(void *p, size_t n) {
    volatile unsigned char *b = p;
    while (n--) *b++ = 0;
}

/* ---- the answer --------------------------------------------------------------------------------- */
static void put(const char *s) {
    size_t n = strlen(s);
    if (n <= sizeof out - out_len) {
        memcpy(out + out_len, s, n);
        out_len += n;
    }
}

static void error_answer(const char *code, long long wait) {
    char line[64];
    out_len = 0;
    if (wait > 0)
        snprintf(line, sizeof line, "ERR %s %lld\n", code, wait);
    else
        snprintf(line, sizeof line, "ERR %s\n", code);
    put(line);
    say(code);
}

static void put_id(char mark, const char *id) {
    char line[CHAT_ID_MAX + 4];
    snprintf(line, sizeof line, "%c%s\n", mark, id);
    put(line);
}

/* ---- small files of root's ---------------------------------------------------------------------- */
/* the length of a file that is root's alone and nobody else can read; -1: there is none; -2: it is not as it must be */
static ssize_t read_secret(int dir, const char *name, char *buf, size_t size) {
    int fd = openat(dir, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return errno == ENOENT ? -1 : -2;
    struct stat st;
    ssize_t len = -1;
    if (fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_uid == ROOT_UID && (st.st_mode & 077) == 0 && st.st_nlink == 1)
        len = read_whole(fd, buf, size - 1);
    close(fd);
    if (len < 0) return -2;
    buf[len] = '\0';
    return len;
}

static int write_secret(int dir, const char *name, const char *text) {
    char tmp[32];
    snprintf(tmp, sizeof tmp, "%s.new", name);
    unlinkat(dir, tmp, 0);
    int fd = openat(dir, tmp, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) return 0;
    size_t len = strlen(text);
    int good = write(fd, text, len) == (ssize_t)len && fchmod(fd, 0600) == 0 && fsync(fd) == 0;
    if (close(fd) != 0) good = 0;
    if (good && renameat(dir, tmp, dir, name) == 0) {
        fsync(dir);
        return 1;
    }
    unlinkat(dir, tmp, 0);
    return 0;
}

/* ---- the password ------------------------------------------------------------------------------- */
static int derive(const char *password, const unsigned char *salt, unsigned rounds, unsigned char *hash) {
#ifdef __APPLE__
    return CCKeyDerivationPBKDF(kCCPBKDF2, password, strlen(password), salt, SALT_BYTES, kCCPRFHmacAlgSHA256, rounds, hash,
                                HASH_BYTES) == 0;
#else
    return PKCS5_PBKDF2_HMAC(password, (int)strlen(password), salt, SALT_BYTES, (int)rounds, EVP_sha256(), HASH_BYTES, hash) == 1;
#endif
}

static int random_bytes(unsigned char *to, size_t n) {
    int fd = open("/dev/urandom", O_RDONLY | O_CLOEXEC);
    if (fd < 0) return 0;
    int good = read(fd, to, n) == (ssize_t)n;
    close(fd);
    return good;
}

static void to_hex(char *to, const unsigned char *from, size_t n) {
    for (size_t i = 0; i < n; i++) snprintf(to + 2 * i, 3, "%02x", from[i]);
}

static int from_hex(unsigned char *to, const char *from, size_t n) {
    static const char digits[] = "0123456789abcdef";
    for (size_t i = 0; i < n; i++) {
        const char *a = from[2 * i] ? strchr(digits, from[2 * i]) : NULL;
        const char *b = a && from[2 * i + 1] ? strchr(digits, from[2 * i + 1]) : NULL;
        if (b == NULL) return 0;
        to[i] = (unsigned char)((a - digits) << 4 | (b - digits));
    }
    return 1;
}

/* long enough, not too long, and no control character */
static int fit_password(const char *p) {
    size_t n = strlen(p);
    if (n < PASSWORD_MIN || n > PASSWORD_MAX) return 0;
    for (size_t i = 0; i < n; i++)
        if ((unsigned char)p[i] < 0x20 || p[i] == 0x7F) return 0;
    return 1;
}

static int keep_password(int dir, const char *password) {
    unsigned char salt[SALT_BYTES], hash[HASH_BYTES];
    char salt_hex[2 * SALT_BYTES + 1], hash_hex[2 * HASH_BYTES + 1], line[160];
    if (!random_bytes(salt, sizeof salt) || !derive(password, salt, ROUNDS, hash)) return 0;
    to_hex(salt_hex, salt, sizeof salt);
    to_hex(hash_hex, hash, sizeof hash);
    snprintf(line, sizeof line, "%d %s %s\n", ROUNDS, salt_hex, hash_hex);
    return write_secret(dir, "password", line);
}

/* 1 right, 0 wrong, -1 there is no password that counts */
static int right_password(int dir, const char *password) {
    char line[160], salt_hex[2 * SALT_BYTES + 1], hash_hex[2 * HASH_BYTES + 1];
    unsigned char salt[SALT_BYTES], kept[HASH_BYTES], got[HASH_BYTES];
    unsigned rounds = 0;
    if (read_secret(dir, "password", line, sizeof line) <= 0) return -1;
    if (sscanf(line, "%u %32s %64s", &rounds, salt_hex, hash_hex) != 3 || rounds < 1000 || rounds > 10000000 ||
        !from_hex(salt, salt_hex, sizeof salt) || !from_hex(kept, hash_hex, sizeof kept))
        return -1;
    if (strlen(password) > PASSWORD_MAX || !derive(password, salt, rounds, got)) return 0;
    unsigned differ = 0;
    for (size_t i = 0; i < sizeof got; i++) differ |= (unsigned)(got[i] ^ kept[i]);
    return differ == 0;
}

/* seconds that have to pass after `wrong` wrong ones */
static long long wait_after(int wrong) {
    if (wrong <= FREE_TRIES) return 0;
    long long wait = WAIT_FIRST;
    for (int i = FREE_TRIES + 1; i < wrong && wait < WAIT_MOST; i++) wait *= 2;
    return wait < WAIT_MOST ? wait : WAIT_MOST;
}

/* 1 when the password is right. Else the error answer is written. A try is counted BEFORE it is looked at, so that ending
 * the program in between buys nothing. */
static int let_in(int dir, const char *password) {
    char line[64];
    int wrong = 0;
    long long at = 0, now = (long long)time(NULL);
    ssize_t len = read_secret(dir, "tries", line, sizeof line);
    if (len == -2 || (len >= 0 && (sscanf(line, "%d %lld", &wrong, &at) != 2 || wrong < 0 || wrong > 1000000))) {
        error_answer("list", 0);
        return 0;
    }
    long long wait = wait_after(wrong);
    if (wait > 0 && now < at + wait) {
        error_answer("wait", now < at ? wait : at + wait - now);
        return 0;
    }
    if (*password == '\0') {
        error_answer("password", 0);
        return 0;
    }
    snprintf(line, sizeof line, "%d %lld\n", wrong + 1, now);
    if (!write_secret(dir, "tries", line)) {
        error_answer("write", 0);
        return 0;
    }
    int right = right_password(dir, password);
    if (right == 1) {
        unlinkat(dir, "tries", 0);
        return 1;
    }
    if (right < 0) {
        unlinkat(dir, "tries", 0);
        error_answer("unset", 0);
    } else {
        error_answer("wrong", wait_after(wrong + 1));
    }
    return 0;
}

/* ---- the requests ------------------------------------------------------------------------------- */
/* the next line of the request, ended by NUL; NULL when there is none */
static char *next_line(char **p) {
    char *end = strchr(*p, '\n');
    if (end == NULL) return NULL;
    char *line = *p;
    *end = '\0';
    *p = end + 1;
    return line;
}

/* 1 there, 0 no such chat, -1 the reader does not say */
static int there(const char *chat) {
    static char reply[REPLY_MAX];
    if (!ask_name(chat, reply)) return -1;
    if (strncmp(reply, "{\"end\":true,", 12) == 0) return 0;
    return strncmp(reply, "{\"name\":", 8) == 0 ? 1 : -1;
}

static void do_set(int dir, const char *password, char *ids, size_t ids_len, long long count) {
    int n_wish = parse_list(ids, ids_len, 0, wish);
    if (n_wish < 0 || n_wish != count) {
        error_answer("bad", 0);
        return;
    }
    int n_now = read_locked(dir, now_list), had = n_now;
    if (n_now < 0) n_now = 0;
    int adds = 0;
    for (int i = 0; i < n_wish; i++) adds += find(now_list, n_now, wish[i].id) < 0;
    /* fewer chats than before is no harm: anything more needs the password */
    if (adds > 0 && !let_in(dir, password)) return;

    static char unknown[ALLOW_CHATS];
    memset(unknown, 0, sizeof unknown);
    struct timespec t;
    if (clock_gettime(CLOCK_REALTIME, &t) != 0) {
        error_answer("write", 0);
        return;
    }
    int n_next = 0;
    for (int i = 0; i < n_wish; i++) {
        int k = find(now_list, n_now, wish[i].id);
        if (k >= 0) {
            next_list[n_next++] = now_list[k];
            continue;
        }
        int got = there(wish[i].id);
        if (got < 0) {
            error_answer("reader", 0);
            return;
        }
        if (got == 0) {
            unknown[i] = 1;
            continue;
        }
        next_list[n_next] = wish[i];
        next_list[n_next++].since_us = (long long)t.tv_sec * 1000000 + t.tv_nsec / 1000;
    }
    int n_again = read_locked(dir, again); /* allow-chats may have run meanwhile */
    if ((n_again < 0) != (had < 0) || (had >= 0 && !same(now_list, n_now, again, n_again))) {
        error_answer("changed", 0);
        return;
    }
    if (!write_list(dir, next_list, n_next)) {
        error_answer("write", 0);
        return;
    }
    put("OK\n");
    for (int i = 0; i < n_next; i++)
        if (find(now_list, n_now, next_list[i].id) < 0) put_id('+', next_list[i].id);
    for (int i = 0; i < n_now; i++)
        if (find(next_list, n_next, now_list[i].id) < 0) put_id('-', now_list[i].id);
    for (int i = 0; i < n_wish; i++)
        if (unknown[i]) put_id('?', wish[i].id);
    put("END\n");
    say("written");
}

static void answer(int dir, char *p, size_t len) {
    char *end = p + len, *verb = next_line(&p);
    if (verb == NULL) {
        error_answer("bad", 0);
    } else if (strcmp(verb, "PING") == 0 && p == end) {
        put("OK\nEND\n");
    } else if (strncmp(verb, "SET ", 4) == 0) {
        char *stop;
        long long count = strtoll(verb + 4, &stop, 10);
        char *password = next_line(&p);
        if (password == NULL || stop == verb + 4 || *stop != '\0' || count < 0 || count > ALLOW_CHATS)
            error_answer("bad", 0);
        else
            do_set(dir, password, p, (size_t)(end - p), count);
    } else if (strcmp(verb, "PASS") == 0) {
        char *old = next_line(&p), *new = old ? next_line(&p) : NULL;
        if (new == NULL || p != end)
            error_answer("bad", 0);
        else if (!fit_password(new))
            error_answer("short", 0);
        else if (let_in(dir, old)) {
            if (keep_password(dir, new)) {
                put("OK\nEND\n");
                say("password_changed");
            } else {
                error_answer("write", 0);
            }
        }
    } else {
        error_answer("bad", 0);
    }
}

/* ---- one connection ----------------------------------------------------------------------------- */
static long long now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (long long)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static int wait_for(int fd, short events, long long end) {
    for (;;) {
        long long left = end - now_ms();
        if (left <= 0) return 0;
        struct pollfd p = {fd, events, 0};
        int got = poll(&p, 1, (int)left);
        if (got > 0) return 1;
        if (got < 0 && errno != EINTR) return 0;
    }
}

static void serve(int fd) {
    size_t len = 0;
    long long end = now_ms() + REQUEST_MS;
    int whole = 0;
    while (len < REQUEST_MAX && wait_for(fd, POLLIN, end)) {
        ssize_t got = recv(fd, request + len, REQUEST_MAX - len, 0);
        if (got < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) continue;
        if (got == 0) whole = 1; /* the client closed its side: that is all of it */
        if (got <= 0) break;
        len += (size_t)got;
    }
    request[len] = '\0';
    out_len = 0;
    int dir = open_locked();
    if (!whole || len == 0 || request[len - 1] != '\n' || strlen(request) != len)
        error_answer("bad", 0); /* half a request changes nothing */
    else if (dir < 0)
        error_answer("list", 0);
    else
        answer(dir, request, len);
    if (dir >= 0) close(dir);
    wipe(request, sizeof request);
    end = now_ms() + REPLY_MS;
    const char *p = out;
    size_t left = out_len;
    while (left > 0 && wait_for(fd, POLLOUT, end)) {
        ssize_t sent = send(fd, p, left, 0);
        if (sent < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) continue;
        if (sent <= 0) break;
        p += sent;
        left -= (size_t)sent;
    }
}

/* the user the socket was made for, or root */
static int may_ask(int fd, uid_t user) {
    uid_t uid;
#ifdef __linux__
    struct ucred who;
    socklen_t n = sizeof who;
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &who, &n) != 0 || n != sizeof who) return 0;
    uid = who.uid;
#else
    gid_t gid;
    if (getpeereid(fd, &uid, &gid) != 0) return 0;
#endif
    return uid == user || uid == 0;
}

#if defined(__APPLE__) && !defined(TEST_BASE)
/* launchd made it, as root, in root's folder: "Chats" under Sockets in the plist */
static int listen_socket(void) {
    int *fds = NULL;
    size_t n = 0;
    if (launch_activate_socket("Chats", &fds, &n) != 0) return -1;
    int fd = n == 1 ? fds[0] : -1;
    free(fds);
    if (fd >= 0 && fcntl(fd, F_SETFD, FD_CLOEXEC) != 0) return -1;
    return fd;
}
#else
/* where there is no launchd: tests */
static int listen_socket(void) {
    struct sockaddr_un at;
    memset(&at, 0, sizeof at);
    at.sun_family = AF_UNIX;
    if (sizeof CHATS_SOCKET > sizeof at.sun_path) return -1;
    memcpy(at.sun_path, CHATS_SOCKET, sizeof CHATS_SOCKET);
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    unlink(CHATS_SOCKET);
    umask(0177);
    int bound = bind(fd, (struct sockaddr *)&at, sizeof at) == 0;
    umask(022);
    if (!bound || listen(fd, 16) != 0 || fcntl(fd, F_SETFD, FD_CLOEXEC) != 0) {
        close(fd);
        return -1;
    }
    return fd;
}
#endif

/* ---- choosing the password on the terminal ------------------------------------------------------ */
static struct termios before;
static int tty = -1;

static void give_back(int sig) {
    tcsetattr(tty, TCSAFLUSH, &before);
    _exit(128 + sig);
}

/* one line typed without echo; 0 when there is none */
static int ask_hidden(const char *what, char *to, size_t size) {
    struct termios quiet = before;
    quiet.c_lflag &= ~(tcflag_t)ECHO;
    if (tcsetattr(tty, TCSAFLUSH, &quiet) != 0) return 0;
    int good = write(tty, what, strlen(what)) == (ssize_t)strlen(what);
    ssize_t n = good ? read(tty, to, size - 1) : -1;
    tcsetattr(tty, TCSAFLUSH, &before);
    if (write(tty, "\n", 1) != 1 || n <= 0 || to[n - 1] != '\n') return 0;
    to[n - 1] = '\0';
    return 1;
}

static int set_password(void) {
    int dir = open_locked();
    if (geteuid() != ROOT_UID || dir < 0) {
        fputs("chats-helper: run by install.sh, as root\n", stderr);
        return 2;
    }
    tty = open("/dev/tty", O_RDWR | O_NOCTTY | O_CLOEXEC);
    if (tty < 0 || tcgetattr(tty, &before) != 0) {
        fputs("chats-helper: the password is chosen in a Terminal window\n", stderr);
        return 1;
    }
    signal(SIGINT, give_back);
    signal(SIGTERM, give_back);
    signal(SIGHUP, give_back);
    char one[PASSWORD_MAX + 3], two[PASSWORD_MAX + 3];
    int done = 0;
    printf("\nChoose the Messages password. The console asks for it before a chat is added. At least %d characters.\n",
           PASSWORD_MIN);
    fflush(stdout);
    for (int i = 0; i < 3 && !done; i++) {
        if (!ask_hidden("Messages password: ", one, sizeof one) || !ask_hidden("The same again: ", two, sizeof two)) break;
        if (strcmp(one, two) != 0)
            puts("They are not the same.");
        else if (!fit_password(one))
            printf("It needs %d to %d characters.\n", PASSWORD_MIN, PASSWORD_MAX);
        else
            done = keep_password(dir, one);
        fflush(stdout);
    }
    wipe(one, sizeof one);
    wipe(two, sizeof two);
    if (done) unlinkat(dir, "tries", 0);
    puts(done ? "The password is set." : "No password was set.");
    close(dir);
    return done ? 0 : 1;
}

int main(int argc, char **argv) {
    if (argc == 2 && strcmp(argv[1], "set-password") == 0) return set_password();
    if (argc != 1) {
        say("bad");
        return 2;
    }
    umask(022);
#ifdef TEST_BASE
    int fit = geteuid() == ROOT_UID;
#else
    int fit = geteuid() == 0;
#endif
    if (!fit || signal(SIGPIPE, SIG_IGN) == SIG_ERR) {
        say("not_root");
        return 1;
    }
    int server = listen_socket();
    struct stat st;
    if (server < 0 || lstat(CHATS_SOCKET, &st) != 0) {
        say("no_socket");
        return 1;
    }
    say("listening");
    for (;;) { /* one at a time: no two passwords are looked at side by side */
        int fd = accept(server, NULL, NULL);
        if (fd < 0) {
            if (errno != EINTR && errno != ECONNABORTED) sleep(1);
            continue;
        }
        int flags = fcntl(fd, F_GETFL);
        if (flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0 && fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 &&
            may_ask(fd, st.st_uid))
            serve(fd);
        close(fd);
    }
}
