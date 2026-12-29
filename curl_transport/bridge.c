#include <curl/curl.h>
#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>

struct transfer {
    uint64_t session;
    atomic_int cancelled;
    struct transfer *next;
    unsigned char *output;
    size_t headers, body, trailers;
    int complete, require_h2;
    int client;
    const unsigned char *upload;
    size_t remaining;
    const char *request_trailers;
};

static pthread_key_t pool;
static pthread_once_t init = PTHREAD_ONCE_INIT;
static int ready;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static struct transfer *active;

static void cleanup(void *handle) {
    curl_easy_cleanup(handle);
}

static void setup(void) {
    ready = curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK &&
            pthread_key_create(&pool, cleanup) == 0;
}

int32_t bp_cancel(uint64_t id) {
    int found = 0;
    pthread_mutex_lock(&lock);
    for (struct transfer *t = active; t; t = t->next) {
        if (t->session == id) {
            atomic_store(&t->cancelled, 1);
            found = 1;
        }
    }
    pthread_mutex_unlock(&lock);
    return found;
}

static int progress(void *data, curl_off_t dt, curl_off_t dn, curl_off_t ut, curl_off_t un) {
    (void)dt; (void)dn; (void)ut; (void)un;
    struct transfer *t = data;
    if (atomic_load(&t->cancelled)) return 1;
    if (t->client < 0) return 0;
    unsigned char byte;
    ssize_t n = recv(t->client, &byte, 1, MSG_PEEK | MSG_DONTWAIT);
    return n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR);
}

static size_t send_body(char *ptr, size_t size, size_t count, void *data) {
    struct transfer *t = data;
    size_t n = size * count;
    if (n > t->remaining) n = t->remaining;
    if (n) {
        memcpy(ptr, t->upload, n);
        t->upload += n;
        t->remaining -= n;
    }
    return n;
}

static int send_trailers(struct curl_slist **list, void *data) {
    struct transfer *t = data;
    char *copy = strdup(t->request_trailers);
    if (!copy) return CURL_TRAILERFUNC_ABORT;
    char *state = NULL;
    for (char *line = strtok_r(copy, "\n", &state); line; line = strtok_r(NULL, "\n", &state)) {
        struct curl_slist *next = curl_slist_append(*list, line);
        if (!next) {
            curl_slist_free_all(*list);
            *list = NULL;
            free(copy);
            return CURL_TRAILERFUNC_ABORT;
        }
        *list = next;
    }
    free(copy);
    return CURL_TRAILERFUNC_OK;
}

static size_t receive_header(char *ptr, size_t size, size_t count, void *data) {
    struct transfer *t = data;
    size_t n = size * count;
    if (n >= 5 && !memcmp(ptr, "HTTP/", 5)) {
        if (t->require_h2 && (n < 7 || memcmp(ptr, "HTTP/2 ", 7))) return 0;
        t->headers = 0;
        t->trailers = 0;
        t->complete = 0;
    }
    if (n > 32768 - t->headers - t->trailers) return 0;
    memcpy(t->output + t->headers + t->trailers, ptr, n);
    if (t->complete) {
        t->trailers += n;
        return n;
    }
    t->headers += n;
    if (n == 2 && !memcmp(ptr, "\r\n", 2)) t->complete = 1;
    return n;
}

static size_t receive_body(char *ptr, size_t size, size_t count, void *data) {
    struct transfer *t = data;
    size_t n = size * count;
    if (n > 8388608 - t->body) return 0;
    memcpy(t->output + 32768 + t->body, ptr, n);
    t->body += n;
    return n;
}

#define SET(option, value) do { result = curl_easy_setopt(c, option, value); if (result) goto done; } while (0)

int32_t bp_fetch(const char *url, const char *method, const char *headers,
                 const char *request_trailers, int32_t client,
                 const unsigned char *body, size_t length, const char *ca,
                 uint64_t timeout, uint64_t session, int32_t env, int32_t decompress, int32_t h2_trailers,
                 unsigned char *out, size_t capacity, uint64_t *hn, uint64_t *bn, uint64_t *tn) {
    pthread_once(&init, setup);
    if (!ready || capacity < 32768 + 8388608 || timeout == 0 || timeout > 3600000) return -1;
    int dedicated = *request_trailers != 0;
    CURL *c = dedicated ? NULL : pthread_getspecific(pool);
    if (!c) {
        c = curl_easy_init();
        if (!c) return -1;
        if (!dedicated && pthread_setspecific(pool, c)) {
            curl_easy_cleanup(c);
            return -1;
        }
    }
    struct transfer t = {.session = session, .output = out, .require_h2 = h2_trailers,
                         .client = client, .upload = body, .remaining = length,
                         .request_trailers = request_trailers};
    struct curl_slist *list = NULL;
    char *copy = strdup(headers);
    if (!copy) {
        if (dedicated) curl_easy_cleanup(c);
        return -1;
    }
    CURLcode result = CURLE_OUT_OF_MEMORY;
    char *state = NULL;
    for (char *line = strtok_r(copy, "\n", &state); line; line = strtok_r(NULL, "\n", &state)) {
        struct curl_slist *next = curl_slist_append(list, line);
        if (!next) goto done;
        list = next;
    }
    SET(CURLOPT_URL, url);
    SET(CURLOPT_PROTOCOLS_STR, "http,https");
    SET(CURLOPT_DISALLOW_USERNAME_IN_URL, 1L);
    SET(CURLOPT_PATH_AS_IS, 1L);
    SET(CURLOPT_NOSIGNAL, 1L);
    SET(CURLOPT_CONNECTTIMEOUT_MS, 5000L);
    SET(CURLOPT_TIMEOUT_MS, (long)timeout);
    SET(CURLOPT_SSL_VERIFYPEER, 1L);
    SET(CURLOPT_SSL_VERIFYHOST, 2L);
    SET(CURLOPT_SUPPRESS_CONNECT_HEADERS, 1L);
    SET(CURLOPT_MAXCONNECTS, 16L);
    if (h2_trailers) {
        SET(CURLOPT_HTTP_VERSION, (long)CURL_HTTP_VERSION_2TLS);
        SET(CURLOPT_IGNORE_CONTENT_LENGTH, 1L);
    }
    if (*ca) SET(CURLOPT_CAINFO, ca);
    if (!env) SET(CURLOPT_PROXY, "");
    if (decompress) SET(CURLOPT_ACCEPT_ENCODING, "gzip, deflate");
    SET(CURLOPT_HTTPHEADER, list);
    SET(CURLOPT_CUSTOMREQUEST, method);
    if (*request_trailers) {
        SET(CURLOPT_HTTP_VERSION, (long)CURL_HTTP_VERSION_1_1);
        SET(CURLOPT_UPLOAD, 1L);
        SET(CURLOPT_READFUNCTION, send_body);
        SET(CURLOPT_READDATA, &t);
        SET(CURLOPT_TRAILERFUNCTION, send_trailers);
        SET(CURLOPT_TRAILERDATA, &t);
    } else if (!strcmp(method, "HEAD")) SET(CURLOPT_NOBODY, 1L);
    else if (length || !strcmp(method, "POST") || !strcmp(method, "PUT")) {
        SET(CURLOPT_POSTFIELDSIZE_LARGE, (curl_off_t)length);
        SET(CURLOPT_POSTFIELDS, length ? (const char *)body : "");
    }
    SET(CURLOPT_HEADERFUNCTION, receive_header);
    SET(CURLOPT_HEADERDATA, &t);
    SET(CURLOPT_WRITEFUNCTION, receive_body);
    SET(CURLOPT_WRITEDATA, &t);
    SET(CURLOPT_XFERINFOFUNCTION, progress);
    SET(CURLOPT_XFERINFODATA, &t);
    SET(CURLOPT_NOPROGRESS, 0L);
    pthread_mutex_lock(&lock);
    t.next = active;
    active = &t;
    pthread_mutex_unlock(&lock);
    result = curl_easy_perform(c);
    pthread_mutex_lock(&lock);
    struct transfer **item = &active;
    while (*item != &t) item = &(*item)->next;
    *item = t.next;
    pthread_mutex_unlock(&lock);
    *hn = t.headers;
    *bn = t.body;
    *tn = t.trailers;
done:
    if (dedicated) curl_easy_cleanup(c);
    else curl_easy_reset(c);
    curl_slist_free_all(list);
    free(copy);
    return (int32_t)result;
}
