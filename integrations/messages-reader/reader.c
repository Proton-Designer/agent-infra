/* messages-reader: the one program on the Mac Mini that may read Apple's Messages database (docs/board/MINI-SETUP.md E).
 *
 * macOS gives Full Disk Access per program. The hub runs on a Python that every script of the Mac shares, so the hub does not
 * get it: this small program does, and it hands out over a unix socket only what the hub is meant to see.
 *
 * WHAT IT DOES. Listens on `reader.sock` in ~/Library/Application Support/agent-infra/messages-reader/ (a folder of mode 0700
 * that is the user's own; anything else and it refuses). Only the same user id may connect. One connection is one request
 * line, answered with JSON lines and closed:
 *     CHATS                        every chat: id, name, member handles, member count, last date. No message.
 *     HEAD                         the newest row id of `message`
 *     NEW <after_row_id> <limit>   ids, dates and kind columns of newer messages of ALLOWED chats. No text, no sender.
 *     READ <guid>                  one message of an ALLOWED chat: sender, text, attributedBody in hex, attachment kinds
 *     CHECK                        whether the database may be read, number of chats, newest date
 * The last line of an answer is {"end":true,...}, or the answer is one line {"error":"code"}. The codes are no_access,
 * no_database, busy, malformed, bad_request. SQLite's own text never leaves this program, and only code words are logged.
 *
 * WHAT IS ALLOWED. The file `allowed` in the same folder, written by the hub: one line per chat, "<tick time in microseconds
 * since 1970> <chat id>". It is read again at every request. Missing, not a regular file of the user's own with mode 0600,
 * too big, too many lines or anything else unexpected: nothing is allowed. NEW and READ join the allowed chats into the SQL
 * itself and take nothing older than that chat's tick.
 *
 * HOW THE DATABASE IS LEFT ALONE. It is opened with mode=ro, readonly_shm=1 and PRAGMA query_only: SQLite cannot write
 * chat.db or its write-ahead log, and does not write the -shm index either. A database in WAL mode whose -wal is gone (closed
 * cleanly) would make SQLite create one; it is then opened with immutable=1, and the answer is thrown away ("busy") if a
 * writer appeared or the file changed while it was read. A -wal with content but no -shm is answered "busy": reading it
 * would need a new file beside the database. None of this needs the folder to be writable.
 *
 * THE BASE FOLDER is the home folder of getpwuid(getuid()), never anything from the environment or from a request. Tests
 * alone set it, at compile time, with -DTEST_BASE="...".
 *
 * No heap of its own; every buffer is fixed. C11, libc and the system's libsqlite3 only. */

#define _GNU_SOURCE 1     /* Linux: struct ucred */
#define _DARWIN_C_SOURCE 1 /* macOS: getpeereid, st_mtimespec */

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pwd.h>
#include <signal.h>
#include <sqlite3.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define SOURCE_VERSION 2 /* raise it whenever this file changes: the hub says when the installed program is older */

#define APPLE_EPOCH 978307200.0 /* 2001-01-01 UTC */
#define REQUEST_MAX 512
#define ANSWER_MAX (10u << 20)
#define TAIL_ROOM 256 /* kept free by the rows, so that the last line always fits */
#define ALLOW_MAX 65536
#define ALLOW_CHATS 256
#define CHAT_ID_MAX 500
#define GUID_MAX 200
#define NEW_MAX 1000
#define CHATS_MAX 5000
#define HANDLES_MAX 12
#define HANDLE_BYTES 128
#define NAME_BYTES 480
#define ATTACH_MAX 50
#define TEXT_BYTES 128000
#define BODY_MAX 4000000
#define REQUEST_MS 3000 /* a client that hangs holds the others up no longer than this */
#define REPLY_MS 5000
#define DRAIN_MS 200
#define QUERY_MS 5000
#define LOCK_MS 1000
#define PATHS 1024

/* seconds since 2001, whether Apple wrote nanoseconds or (old systems) seconds */
#define SECONDS "(CASE WHEN m.date > 100000000000 THEN m.date / 1000000000.0 ELSE m.date END)"

static char db_path[PATHS], wal_path[PATHS], shm_path[PATHS], folder_path[PATHS], sock_path[PATHS];

/* ---- logging: code words only ------------------------------------------------------------------ */
static void say(const char *code) { fprintf(stderr, "messages-reader: %s\n", code); }

/* ---- the answer, built in one fixed buffer ----------------------------------------------------- */
static char out[ANSWER_MAX];
static size_t out_len;
static int out_full;
static size_t out_end = ANSWER_MAX - TAIL_ROOM;

static void put_bytes(const void *p, size_t n) {
    if (out_full || n > out_end - out_len) {
        out_full = 1;
        return;
    }
    memcpy(out + out_len, p, n);
    out_len += n;
}

static void put(const char *s) { put_bytes(s, strlen(s)); }

static void put_int(long long v) {
    char b[32];
    int n = snprintf(b, sizeof b, "%lld", v);
    if (n > 0 && (size_t)n < sizeof b) put_bytes(b, (size_t)n);
}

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

/* a JSON string for any bytes: what is not UTF-8 becomes U+FFFD */
static void put_string(const unsigned char *s, size_t n) {
    put("\"");
    size_t i = 0;
    while (i < n && !out_full) {
        unsigned char c = s[i];
        if (c == '"' || c == '\\') {
            char e[2] = {'\\', (char)c};
            put_bytes(e, 2);
            i++;
        } else if (c < 0x20) {
            char e[8];
            snprintf(e, sizeof e, "\\u%04x", c);
            put_bytes(e, 6);
            i++;
        } else if (c < 0x80) {
            put_bytes(s + i, 1);
            i++;
        } else {
            size_t len = utf8_len(s + i, n - i);
            if (len == 0) {
                put("\xEF\xBF\xBD");
                i++;
            } else {
                put_bytes(s + i, len);
                i += len;
            }
        }
    }
    put("\"");
}

static void put_hex(const unsigned char *s, size_t n) {
    static const char digits[] = "0123456789abcdef";
    put("\"");
    for (size_t i = 0; i < n && !out_full; i++) {
        char h[2] = {digits[s[i] >> 4], digits[s[i] & 15]};
        put_bytes(h, 2);
    }
    put("\"");
}

/* a text column, cut after `max` bytes; "" for NULL. 0 when SQLite ran out of memory */
static int put_column(sqlite3_stmt *st, int col, size_t max) {
    if (sqlite3_column_type(st, col) == SQLITE_NULL) {
        put("\"\"");
        return 1;
    }
    const unsigned char *s = sqlite3_column_text(st, col);
    int n = sqlite3_column_bytes(st, col);
    if (s == NULL || n < 0) return 0;
    put_string(s, (size_t)n > max ? max : (size_t)n);
    return 1;
}

static void put_column_int(sqlite3_stmt *st, int col) {
    if (sqlite3_column_type(st, col) == SQLITE_NULL)
        put("null");
    else
        put_int(sqlite3_column_int64(st, col));
}

/* ---- the folder and the allow file ------------------------------------------------------------- */
/* a descriptor of the socket's folder, only when it is a folder of the user's own with mode 0700 */
static int open_folder(void) {
    int fd = open(folder_path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return -1;
    struct stat st;
    if (fstat(fd, &st) != 0 || !S_ISDIR(st.st_mode) || st.st_uid != getuid() || (st.st_mode & 0777) != 0700) {
        close(fd);
        return -1;
    }
    return fd;
}

struct chat_allowed {
    char id[CHAT_ID_MAX + 1];
    long long since_us;
};
static struct chat_allowed allowed[ALLOW_CHATS];
static int n_allowed; /* 0 = nothing */

static int parse_allowed(const char *buf, size_t len) {
    int n = 0;
    size_t at = 0;
    while (at < len) {
        const char *end = memchr(buf + at, '\n', len - at);
        if (end == NULL || n >= ALLOW_CHATS) return -1;
        size_t stop = (size_t)(end - buf), i = at;
        long long since = 0;
        while (i < stop && i - at < 18 && buf[i] >= '0' && buf[i] <= '9') since = since * 10 + (buf[i++] - '0');
        if (i == at || i >= stop || buf[i] != ' ') return -1;
        i++;
        size_t id_len = stop - i;
        if (id_len == 0 || id_len > CHAT_ID_MAX) return -1;
        for (size_t k = i; k < stop; k++)
            if ((unsigned char)buf[k] < 0x20 || buf[k] == 0x7F) return -1;
        memcpy(allowed[n].id, buf + i, id_len);
        allowed[n].id[id_len] = '\0';
        allowed[n].since_us = since;
        for (int k = 0; k < n; k++)
            if (strcmp(allowed[k].id, allowed[n].id) == 0) return -1;
        n++;
        at = stop + 1;
    }
    return n;
}

/* reads the file anew. Returns how many chats it allows, -1 when it is missing or not as it must be (then: none) */
static int read_allowed(void) {
    static char buf[ALLOW_MAX + 1];
    n_allowed = 0;
    int dir = open_folder();
    if (dir < 0) return -1;
    int fd = openat(dir, "allowed", O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    close(dir);
    if (fd < 0) return -1;
    struct stat st;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_uid != getuid() || (st.st_mode & 077) != 0 ||
        st.st_size > ALLOW_MAX) {
        close(fd);
        return -1;
    }
    size_t len = 0;
    for (;;) {
        ssize_t got = read(fd, buf + len, sizeof buf - len);
        if (got < 0 && errno == EINTR) continue;
        if (got < 0) {
            close(fd);
            return -1;
        }
        if (got == 0) break;
        len += (size_t)got;
        if (len >= sizeof buf) {
            close(fd);
            return -1;
        }
    }
    close(fd);
    int n = parse_allowed(buf, len);
    if (n > 0) n_allowed = n;
    return n;
}

/* ---- the database ------------------------------------------------------------------------------ */
static long long now_ms(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t) != 0) return 0;
    return (long long)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static long long query_end;

static int too_slow(void *unused) {
    (void)unused;
    return now_ms() > query_end;
}

struct database {
    sqlite3 *db;
    int immutable;
    struct stat before;
};

static const char *word_of(int rc) {
    switch (rc & 0xFF) {
    case SQLITE_CANTOPEN:
    case SQLITE_PERM:
    case SQLITE_AUTH:
        return "no_access";
    case SQLITE_CORRUPT:
    case SQLITE_NOTADB:
    case SQLITE_ERROR: /* a table or column that is not there */
    case SQLITE_TOOBIG:
        return "malformed";
    default:
        return "busy";
    }
}

static const char *word_of_errno(int e) {
    if (e == EPERM || e == EACCES) return "no_access";
    if (e == ENOENT || e == ENOTDIR) return "no_database";
    return "busy";
}

static int file_uri(char *uri, size_t size, const char *path, const char *query) {
    static const char hex[] = "0123456789ABCDEF";
    size_t n = 0;
    if (size < 6) return 0;
    memcpy(uri, "file:", 5);
    n = 5;
    for (const unsigned char *p = (const unsigned char *)path; *p; p++) {
        if (n + 4 >= size) return 0;
        if ((*p >= 'A' && *p <= 'Z') || (*p >= 'a' && *p <= 'z') || (*p >= '0' && *p <= '9') || strchr("/-._~", *p)) {
            uri[n++] = (char)*p;
        } else {
            uri[n++] = '%';
            uri[n++] = hex[*p >> 4];
            uri[n++] = hex[*p & 15];
        }
    }
    int w = snprintf(uri + n, size - n, "%s", query);
    return w >= 0 && (size_t)w < size - n;
}

static void db_close(struct database *d) {
    if (d->db != NULL) sqlite3_close(d->db);
    d->db = NULL;
}

/* NULL when open, else the code word */
static const char *db_open(struct database *d) {
    memset(d, 0, sizeof *d);
    int fd = open(db_path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return word_of_errno(errno); /* without Full Disk Access macOS says EPERM here */
    unsigned char head[100];
    if (fstat(fd, &d->before) != 0 || !S_ISREG(d->before.st_mode)) {
        close(fd);
        return "malformed";
    }
    ssize_t got = pread(fd, head, sizeof head, 0);
    int failed = errno;
    close(fd);
    if (got < 0) return word_of_errno(failed);
    /* an empty file would look like a new database, and SQLite would delete a -wal beside it */
    if (got != (ssize_t)sizeof head || memcmp(head, "SQLite format 3", 16) != 0) return "malformed";

    struct stat wal, shm;
    int has_wal = stat(wal_path, &wal) == 0;
    int has_shm = stat(shm_path, &shm) == 0;
    if (head[18] == 2 || head[19] == 2) { /* WAL mode */
        if (!has_wal)
            d->immutable = 1;
        else if (!has_shm) {
            if (wal.st_size != 0) return "busy";
            d->immutable = 1;
        }
    }
    char uri[PATHS * 3 + 64];
    if (!file_uri(uri, sizeof uri, db_path, d->immutable ? "?mode=ro&immutable=1" : "?mode=ro&readonly_shm=1"))
        return "no_database";
    int rc = sqlite3_open_v2(uri, &d->db, SQLITE_OPEN_READONLY | SQLITE_OPEN_URI | SQLITE_OPEN_NOMUTEX, NULL);
    if (rc != SQLITE_OK) {
        db_close(d);
        return word_of(rc);
    }
    sqlite3_busy_timeout(d->db, LOCK_MS);
    sqlite3_limit(d->db, SQLITE_LIMIT_LENGTH, 16 << 20);
    sqlite3_db_config(d->db, SQLITE_DBCONFIG_DEFENSIVE, 1, (int *)NULL);
    query_end = now_ms() + QUERY_MS;
    sqlite3_progress_handler(d->db, 10000, too_slow, NULL);
    rc = sqlite3_exec(d->db, "PRAGMA trusted_schema=OFF; PRAGMA hard_heap_limit=100000000; PRAGMA query_only=ON; BEGIN", NULL,
                      NULL, NULL);
    if (rc != SQLITE_OK) {
        db_close(d);
        return word_of(rc);
    }
    return NULL;
}

/* an immutable look counts only when nothing moved while it lasted */
static int db_unmoved(const struct database *d) {
    if (!d->immutable) return 1;
    struct stat wal, now;
    if (stat(wal_path, &wal) == 0 && wal.st_size != 0) return 0;
    if (stat(db_path, &now) != 0) return 0;
#ifdef __APPLE__
    long long a = d->before.st_mtimespec.tv_nsec, b = now.st_mtimespec.tv_nsec;
#else
    long long a = d->before.st_mtim.tv_nsec, b = now.st_mtim.tv_nsec;
#endif
    return now.st_size == d->before.st_size && now.st_mtime == d->before.st_mtime && a == b &&
           now.st_ino == d->before.st_ino;
}

/* 1 yes, 0 no, -1 SQLite failed (*rc says how). Columns differ between macOS versions. */
static int has_column(sqlite3 *db, const char *table, const char *column, int *rc) {
    sqlite3_stmt *st = NULL;
    *rc = sqlite3_prepare_v2(db, "SELECT 1 FROM pragma_table_info(?1) WHERE name = ?2", -1, &st, NULL);
    if (*rc != SQLITE_OK) return -1;
    int found = -1;
    if ((*rc = sqlite3_bind_text(st, 1, table, -1, SQLITE_STATIC)) == SQLITE_OK &&
        (*rc = sqlite3_bind_text(st, 2, column, -1, SQLITE_STATIC)) == SQLITE_OK) {
        *rc = sqlite3_step(st);
        if (*rc == SQLITE_ROW) found = 1;
        if (*rc == SQLITE_DONE) found = 0;
    }
    sqlite3_finalize(st);
    return found;
}

struct columns {
    int item, assoc, retracted, edited, empty, body, files, audio, name, style, mime;
};

static int look_up_columns(sqlite3 *db, struct columns *c, int *rc) {
    struct {
        int *to;
        const char *table, *column;
    } want[] = {
        {&c->item, "message", "item_type"},
        {&c->assoc, "message", "associated_message_type"},
        {&c->retracted, "message", "date_retracted"},
        {&c->edited, "message", "date_edited"},
        {&c->empty, "message", "is_empty"},
        {&c->body, "message", "attributedBody"},
        {&c->files, "message", "cache_has_attachments"},
        {&c->audio, "message", "is_audio_message"},
        {&c->name, "chat", "display_name"},
        {&c->style, "chat", "style"},
        {&c->mime, "attachment", "mime_type"},
    };
    for (size_t i = 0; i < sizeof want / sizeof want[0]; i++) {
        int found = has_column(db, want[i].table, want[i].column, rc);
        if (found < 0) return 0;
        *want[i].to = found;
    }
    return 1;
}

/* ---- the queries ------------------------------------------------------------------------------- */
static char sql[16384];

static int append(size_t *len, const char *text) {
    size_t n = strlen(text);
    if (n >= sizeof sql - *len) return 0;
    memcpy(sql + *len, text, n + 1);
    *len += n;
    return 1;
}

/* "WITH ticked(guid, since) AS (VALUES (?,?),...) " for the allowed chats: ids and times are bound, never written in */
static int sql_ticked(size_t *len) {
    *len = 0;
    if (!append(len, "WITH ticked(guid, since) AS (VALUES ")) return 0;
    for (int i = 0; i < n_allowed; i++)
        if (!append(len, i ? ",(?,?)" : "(?,?)")) return 0;
    return append(len, ") ");
}

static int bind_ticked(sqlite3_stmt *st, int *next) {
    int i = 1;
    for (int k = 0; k < n_allowed; k++) {
        int rc = sqlite3_bind_text(st, i++, allowed[k].id, -1, SQLITE_STATIC);
        if (rc != SQLITE_OK) return rc;
        rc = sqlite3_bind_double(st, i++, (double)allowed[k].since_us / 1e6 - APPLE_EPOCH);
        if (rc != SQLITE_OK) return rc;
    }
    *next = i;
    return SQLITE_OK;
}

/* the columns that tell a message from a reaction, a system row or one taken back */
static int sql_kind(size_t *len, const struct columns *c) {
    return append(len, c->item ? "COALESCE(m.item_type, 0), " : "0, ") &&
           append(len, c->assoc ? "COALESCE(m.associated_message_type, 0), " : "0, ") &&
           append(len, c->retracted ? "COALESCE(m.date_retracted, 0) <> 0, " : "0, ") &&
           append(len, c->edited && c->empty ? "COALESCE(m.date_edited, 0) > 0 AND COALESCE(m.is_empty, 0) = 1" : "0");
}

/* row, id, chat, date and the four kind columns, as they stand in NEW and READ */
static int put_head(sqlite3_stmt *st) {
    put("{\"row\":");
    put_column_int(st, 0);
    put(",\"id\":");
    if (!put_column(st, 1, GUID_MAX)) return 0;
    put(",\"chat\":");
    if (!put_column(st, 2, CHAT_ID_MAX)) return 0;
    put(",\"date\":");
    put_column_int(st, 3);
    put(",\"item\":");
    put_column_int(st, 4);
    put(",\"assoc\":");
    put_column_int(st, 5);
    put(",\"retracted\":");
    put_column_int(st, 6);
    put(",\"unsent\":");
    put_column_int(st, 7);
    return 1;
}

struct request {
    char kind; /* C CHATS, H HEAD, N NEW, R READ, K CHECK */
    long long after, limit;
    char guid[GUID_MAX + 1];
};

static int one_number(sqlite3 *db, const char *query, long long *value, int *null) {
    sqlite3_stmt *st = NULL;
    int rc = sqlite3_prepare_v2(db, query, -1, &st, NULL);
    if (rc != SQLITE_OK) return rc;
    rc = sqlite3_step(st);
    *null = 1;
    *value = 0;
    if (rc == SQLITE_ROW) {
        *null = sqlite3_column_type(st, 0) == SQLITE_NULL;
        *value = sqlite3_column_int64(st, 0);
        rc = SQLITE_OK;
    } else if (rc == SQLITE_DONE) {
        rc = SQLITE_OK;
    }
    sqlite3_finalize(st);
    return rc;
}

static int do_chats(sqlite3 *db, const struct columns *c, int *count, int *more) {
    size_t len = 0;
    if (!append(&len, "SELECT c.ROWID, c.guid, ") || !append(&len, c->name ? "c.display_name, " : "NULL, ") ||
        !append(&len, c->style ? "c.style, " : "NULL, ") ||
        !append(&len, "(SELECT COUNT(*) FROM chat_handle_join h WHERE h.chat_id = c.ROWID), "
                      "(SELECT m.date FROM chat_message_join j CROSS JOIN message m ON m.ROWID = j.message_id"
                      " WHERE j.chat_id = c.ROWID ORDER BY j.message_id DESC LIMIT 1) AS last"
                      " FROM chat c ORDER BY last DESC, c.guid LIMIT ?1"))
        return SQLITE_TOOBIG;
    sqlite3_stmt *st = NULL, *who = NULL;
    int rc = sqlite3_prepare_v2(db, sql, -1, &st, NULL);
    if (rc == SQLITE_OK) rc = sqlite3_bind_int(st, 1, CHATS_MAX + 1);
    if (rc == SQLITE_OK)
        rc = sqlite3_prepare_v2(db,
                                "SELECT h.id FROM chat_handle_join j JOIN handle h ON h.ROWID = j.handle_id"
                                " WHERE j.chat_id = ?1 ORDER BY h.id LIMIT ?2",
                                -1, &who, NULL);
    while (rc == SQLITE_OK && (rc = sqlite3_step(st)) == SQLITE_ROW) {
        rc = SQLITE_OK;
        int id_len = sqlite3_column_bytes(st, 1);
        if (sqlite3_column_type(st, 1) != SQLITE_TEXT || id_len <= 0 || id_len > CHAT_ID_MAX) continue;
        if (*count >= CHATS_MAX) {
            *more = 1;
            break;
        }
        size_t mark = out_len;
        put("{\"id\":");
        if (!put_column(st, 1, CHAT_ID_MAX)) rc = SQLITE_NOMEM;
        put(",\"name\":");
        if (!put_column(st, 2, NAME_BYTES)) rc = SQLITE_NOMEM;
        put(",\"style\":");
        put_column_int(st, 3);
        put(",\"members\":");
        put_column_int(st, 4);
        put(",\"date\":");
        put_column_int(st, 5);
        put(",\"handles\":[");
        if (rc == SQLITE_OK) rc = sqlite3_reset(who);
        if (rc == SQLITE_OK) rc = sqlite3_bind_int64(who, 1, sqlite3_column_int64(st, 0));
        if (rc == SQLITE_OK) rc = sqlite3_bind_int(who, 2, HANDLES_MAX);
        int n = 0;
        while (rc == SQLITE_OK && (rc = sqlite3_step(who)) == SQLITE_ROW) {
            rc = SQLITE_OK;
            if (n++) put(",");
            if (!put_column(who, 0, HANDLE_BYTES)) rc = SQLITE_NOMEM;
        }
        if (rc == SQLITE_DONE) rc = SQLITE_OK;
        put("]}\n");
        if (out_full) {
            out_len = mark;
            out_full = 0;
            *more = 1;
            break;
        }
        (*count)++;
    }
    if (rc == SQLITE_DONE) rc = SQLITE_OK;
    sqlite3_finalize(st);
    sqlite3_finalize(who);
    return rc;
}

static int do_new(sqlite3 *db, const struct columns *c, const struct request *r, int *count, int *more) {
    if (n_allowed == 0) return SQLITE_OK;
    size_t len = 0;
    if (!sql_ticked(&len) || !append(&len, "SELECT m.ROWID, m.guid, c.guid, m.date, ") || !sql_kind(&len, c) ||
        !append(&len, " FROM ticked t CROSS JOIN chat c ON c.guid = t.guid"
                      " CROSS JOIN chat_message_join j ON j.chat_id = c.ROWID"
                      " CROSS JOIN message m ON m.ROWID = j.message_id"
                      " WHERE j.message_id > ? AND " SECONDS " >= t.since ORDER BY m.ROWID LIMIT ?"))
        return SQLITE_TOOBIG;
    sqlite3_stmt *st = NULL;
    int next = 1;
    int rc = sqlite3_prepare_v2(db, sql, -1, &st, NULL);
    if (rc == SQLITE_OK) rc = bind_ticked(st, &next);
    if (rc == SQLITE_OK) rc = sqlite3_bind_int64(st, next, r->after);
    if (rc == SQLITE_OK) rc = sqlite3_bind_int64(st, next + 1, r->limit);
    while (rc == SQLITE_OK && (rc = sqlite3_step(st)) == SQLITE_ROW) {
        rc = SQLITE_OK;
        size_t mark = out_len;
        if (!put_head(st)) rc = SQLITE_NOMEM;
        put("}\n");
        if (out_full) {
            out_len = mark;
            out_full = 0;
            *more = 1;
            break;
        }
        (*count)++;
    }
    if (rc == SQLITE_DONE) rc = SQLITE_OK;
    sqlite3_finalize(st);
    return rc;
}

static int put_attachments(sqlite3_stmt *kinds, long long rowid) {
    int rc = sqlite3_reset(kinds);
    if (rc == SQLITE_OK) rc = sqlite3_bind_int64(kinds, 1, rowid);
    if (rc == SQLITE_OK) rc = sqlite3_bind_int(kinds, 2, ATTACH_MAX);
    int n = 0;
    while (rc == SQLITE_OK && (rc = sqlite3_step(kinds)) == SQLITE_ROW) {
        rc = SQLITE_OK;
        if (n++) put(",");
        if (!put_column(kinds, 0, HANDLE_BYTES)) rc = SQLITE_NOMEM;
    }
    return rc == SQLITE_DONE ? SQLITE_OK : rc;
}

static int do_read(sqlite3 *db, const struct columns *c, const struct request *r, int *count) {
    if (n_allowed == 0) return SQLITE_OK;
    size_t len = 0;
    if (!sql_ticked(&len) || !append(&len, "SELECT m.ROWID, m.guid, c.guid, m.date, ") || !sql_kind(&len, c) ||
        !append(&len, ", m.is_from_me, (SELECT h.id FROM handle h WHERE h.ROWID = m.handle_id), substr(m.text, 1, 32000), ") ||
        !append(&len, c->body ? "CASE WHEN length(m.attributedBody) <= 4000000 THEN m.attributedBody END, " : "NULL, ") ||
        !append(&len, c->files ? "m.cache_has_attachments, " : "0, ") ||
        !append(&len, c->audio ? "m.is_audio_message" : "0") ||
        /* from the message to its chat (by index), and only on to a ticked one */
        !append(&len, " FROM message m CROSS JOIN chat_message_join j ON j.message_id = m.ROWID"
                      " CROSS JOIN chat c ON c.ROWID = j.chat_id CROSS JOIN ticked t ON t.guid = c.guid"
                      " WHERE m.guid = ? AND " SECONDS " >= t.since ORDER BY c.ROWID LIMIT 4"))
        return SQLITE_TOOBIG;
    sqlite3_stmt *st = NULL, *kinds = NULL;
    int next = 1;
    int rc = sqlite3_prepare_v2(db, sql, -1, &st, NULL);
    if (rc == SQLITE_OK) rc = bind_ticked(st, &next);
    if (rc == SQLITE_OK) rc = sqlite3_bind_text(st, next, r->guid, -1, SQLITE_STATIC);
    if (rc == SQLITE_OK && c->mime)
        rc = sqlite3_prepare_v2(db,
                                "SELECT a.mime_type FROM message_attachment_join j JOIN attachment a"
                                " ON a.ROWID = j.attachment_id WHERE j.message_id = ?1 LIMIT ?2",
                                -1, &kinds, NULL);
    while (rc == SQLITE_OK && (rc = sqlite3_step(st)) == SQLITE_ROW) {
        rc = SQLITE_OK;
        size_t mark = out_len;
        if (!put_head(st)) rc = SQLITE_NOMEM;
        put(",\"mine\":");
        put_column_int(st, 8);
        put(",\"handle\":");
        if (!put_column(st, 9, HANDLE_BYTES)) rc = SQLITE_NOMEM;
        put(",\"text\":");
        if (!put_column(st, 10, TEXT_BYTES)) rc = SQLITE_NOMEM;
        put(",\"body\":");
        if (sqlite3_column_type(st, 11) == SQLITE_BLOB) {
            const unsigned char *blob = sqlite3_column_blob(st, 11);
            int n = sqlite3_column_bytes(st, 11);
            if (blob != NULL && n > 0 && n <= BODY_MAX)
                put_hex(blob, (size_t)n);
            else
                put("null");
        } else {
            put("null");
        }
        put(",\"files\":");
        put_column_int(st, 12);
        put(",\"audio\":");
        put_column_int(st, 13);
        put(",\"attach\":[");
        if (rc == SQLITE_OK && kinds != NULL) rc = put_attachments(kinds, sqlite3_column_int64(st, 0));
        put("]}\n");
        if (out_full) {
            out_len = mark;
            out_full = 0;
            break;
        }
        (*count)++;
    }
    if (rc == SQLITE_DONE) rc = SQLITE_OK;
    sqlite3_finalize(st);
    sqlite3_finalize(kinds);
    return rc;
}

/* ---- one request ------------------------------------------------------------------------------- */
static const char *logged = ""; /* the failure said last: once, not every 30 s */

static void error_answer(const char *code) {
    if (strcmp(code, "bad_request") != 0 && strcmp(logged, code) != 0) {
        say(code);
        logged = code;
    }
    out_len = 0;
    out_full = 0;
    out_end = sizeof out;
    put("{\"error\":\"");
    put(code);
    put("\",\"version\":");
    put_int(SOURCE_VERSION);
    put("}\n");
}

static void end_start(int rows_allowed) {
    out_full = 0;
    out_end = sizeof out;
    put("{\"end\":true,\"version\":");
    put_int(SOURCE_VERSION);
    put(",\"allowed\":");
    put_int(rows_allowed);
}

static void answer(const struct request *r) {
    out_len = 0;
    out_full = 0;
    out_end = sizeof out - TAIL_ROOM;
    int allowed_now = read_allowed();
    struct database d;
    const char *fail = db_open(&d);
    int rc = SQLITE_OK, count = 0, more = 0, null_date = 1, null_n = 1;
    long long head = 0, chats = 0, newest = 0;
    struct columns c;
    if (fail == NULL) {
        if (!look_up_columns(d.db, &c, &rc)) {
            fail = word_of(rc);
        } else {
            switch (r->kind) {
            case 'C':
                rc = do_chats(d.db, &c, &count, &more);
                break;
            case 'N':
                rc = do_new(d.db, &c, r, &count, &more);
                break;
            case 'R':
                rc = do_read(d.db, &c, r, &count);
                break;
            case 'H':
                rc = one_number(d.db, "SELECT COALESCE(MAX(ROWID), 0) FROM message", &head, &null_n);
                break;
            default:
                rc = one_number(d.db, "SELECT COUNT(*) FROM chat", &chats, &null_n);
                if (rc == SQLITE_OK)
                    rc = one_number(d.db, "SELECT date FROM message ORDER BY ROWID DESC LIMIT 1", &newest, &null_date);
                break;
            }
            if (rc != SQLITE_OK) fail = word_of(rc);
        }
        if (fail == NULL && !db_unmoved(&d)) fail = "busy";
        db_close(&d);
    }
    if (r->kind == 'K') { /* CHECK answers in every case */
        out_len = 0;
        end_start(allowed_now);
        put(",\"db\":\"");
        put(fail ? fail : "ok");
        put("\",\"chats\":");
        put_int(fail ? 0 : chats);
        put(",\"newest\":");
        if (fail || null_date)
            put("null");
        else
            put_int(newest);
        put("}\n");
        return;
    }
    if (fail != NULL) {
        error_answer(fail);
        return;
    }
    logged = "";
    end_start(allowed_now);
    put(",\"n\":");
    put_int(count);
    put(",\"more\":");
    put(more ? "true" : "false");
    if (r->kind == 'H') {
        put(",\"head\":");
        put_int(head);
    }
    put("}\n");
}

static int number(const char **p, long long *value) {
    const char *s = *p;
    long long v = 0;
    int n = 0;
    while (s[n] >= '0' && s[n] <= '9') {
        if (n >= 18) return 0;
        v = v * 10 + (s[n] - '0');
        n++;
    }
    if (n == 0) return 0;
    *value = v;
    *p = s + n;
    return 1;
}

/* `line` has no newline and no NUL inside */
static int parse(const char *line, struct request *r) {
    memset(r, 0, sizeof *r);
    if (strcmp(line, "CHATS") == 0) {
        r->kind = 'C';
    } else if (strcmp(line, "HEAD") == 0) {
        r->kind = 'H';
    } else if (strcmp(line, "CHECK") == 0) {
        r->kind = 'K';
    } else if (strncmp(line, "NEW ", 4) == 0) {
        const char *p = line + 4;
        if (!number(&p, &r->after) || *p++ != ' ' || !number(&p, &r->limit) || *p != '\0') return 0;
        if (r->limit < 1 || r->limit > NEW_MAX) return 0;
        r->kind = 'N';
    } else if (strncmp(line, "READ ", 5) == 0) {
        const char *g = line + 5;
        size_t n = strlen(g);
        if (n == 0 || n > GUID_MAX) return 0;
        for (size_t i = 0; i < n; i++)
            if ((unsigned char)g[i] <= 0x20 || g[i] == 0x7F) return 0;
        memcpy(r->guid, g, n + 1);
        r->kind = 'R';
    } else {
        return 0;
    }
    return 1;
}

/* waits for `events` until the deadline; 0 when the time is up */
static int wait_for(int fd, short events, long long end) {
    for (;;) {
        long long left = end - now_ms();
        if (left <= 0) return 0;
        struct pollfd p = {fd, events, 0};
        int n = poll(&p, 1, (int)left);
        if (n > 0) return 1;
        if (n == 0) return 0;
        if (errno != EINTR) return 0;
    }
}

static void send_all(int fd, const char *p, size_t n) {
    long long end = now_ms() + REPLY_MS;
    while (n > 0) {
        if (!wait_for(fd, POLLOUT, end)) return;
        ssize_t sent = send(fd, p, n, 0);
        if (sent < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) continue;
        if (sent <= 0) return;
        p += sent;
        n -= (size_t)sent;
    }
}

static void serve(int fd) {
    char line[REQUEST_MAX + 1];
    size_t len = 0;
    long long end = now_ms() + REQUEST_MS;
    int good = 0;
    struct request r;
    for (;;) {
        if (!wait_for(fd, POLLIN, end)) return; /* said nothing whole in time */
        ssize_t got = recv(fd, line + len, REQUEST_MAX - len, 0);
        if (got < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) continue;
        if (got <= 0) return; /* went away */
        len += (size_t)got;
        if (memchr(line, '\0', len) != NULL) break;
        char *nl = memchr(line, '\n', len);
        if (nl != NULL) {
            *nl = '\0';
            good = (size_t)(nl - line) == len - 1 && parse(line, &r);
            break;
        }
        if (len >= REQUEST_MAX) break;
    }
    if (good)
        answer(&r);
    else
        error_answer("bad_request");
    send_all(fd, out, out_len);
    /* what is left unread would reset the connection under the answer */
    shutdown(fd, SHUT_WR);
    end = now_ms() + DRAIN_MS;
    while (wait_for(fd, POLLIN, end) && recv(fd, line, sizeof line, 0) > 0) {
    }
}

static int same_user(int fd) {
#ifdef __linux__
    struct ucred who;
    socklen_t n = sizeof who;
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &who, &n) != 0 || n != sizeof who) return 0;
    return who.uid == getuid();
#else
    uid_t uid;
    gid_t gid;
    if (getpeereid(fd, &uid, &gid) != 0) return 0;
    return uid == getuid();
#endif
}

/* ---- starting ---------------------------------------------------------------------------------- */
static int path_of(char *to, const char *base, const char *rest) {
    int n = snprintf(to, PATHS, "%s%s", base, rest);
    return n > 0 && n < PATHS;
}

static int set_paths(void) {
#ifdef TEST_BASE
    const char *home = TEST_BASE;
#else
    struct passwd *pw = getpwuid(getuid());
    if (pw == NULL || pw->pw_dir == NULL || pw->pw_dir[0] != '/') return 0;
    const char *home = pw->pw_dir;
#endif
    return path_of(db_path, home, "/Library/Messages/chat.db") && path_of(wal_path, db_path, "-wal") &&
           path_of(shm_path, db_path, "-shm") &&
           path_of(folder_path, home, "/Library/Application Support/agent-infra/messages-reader") &&
           path_of(sock_path, folder_path, "/reader.sock");
}

static int listen_socket(void) {
    struct sockaddr_un at;
    memset(&at, 0, sizeof at);
    at.sun_family = AF_UNIX;
    if (strlen(sock_path) >= sizeof at.sun_path) return -1;
    memcpy(at.sun_path, sock_path, strlen(sock_path) + 1);
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    struct stat st;
    if (lstat(sock_path, &st) == 0) {
        /* one left behind is taken over; one that answers, or is not our socket, is left alone */
        int probe = socket(AF_UNIX, SOCK_STREAM, 0);
        int alive = probe < 0 || connect(probe, (struct sockaddr *)&at, sizeof at) == 0;
        if (probe >= 0) close(probe);
        if (alive || !S_ISSOCK(st.st_mode) || st.st_uid != getuid() || unlink(sock_path) != 0) {
            close(fd);
            return -1;
        }
    }
    umask(0177);
    if (bind(fd, (struct sockaddr *)&at, sizeof at) != 0 || chmod(sock_path, 0600) != 0 || listen(fd, 64) != 0 ||
        fcntl(fd, F_SETFD, FD_CLOEXEC) != 0) {
        close(fd);
        return -1;
    }
    return fd;
}

int main(int argc, char **argv) {
    if (argc == 2 && strcmp(argv[1], "--version") == 0) {
        printf("%d\n", SOURCE_VERSION);
        return 0;
    }
    if (argc != 1) {
        say("bad_request");
        return 2;
    }
    if (signal(SIGPIPE, SIG_IGN) == SIG_ERR || !set_paths()) {
        say("failed");
        return 1;
    }
    int dir = open_folder();
    if (dir < 0) {
        say("bad_folder");
        return 1;
    }
    close(dir);
    int server = listen_socket();
    if (server < 0) {
        say("no_socket");
        return 1;
    }
    say("listening");
    for (;;) {
        int fd = accept(server, NULL, NULL);
        if (fd < 0) {
            if (errno != EINTR && errno != ECONNABORTED) sleep(1);
            continue;
        }
        int flags = fcntl(fd, F_GETFL);
        if (flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0 && fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 && same_user(fd))
            serve(fd);
        close(fd);
    }
}
