#include <arpa/inet.h>
#include <ctype.h>
#include <event2/buffer.h>
#include <event2/bufferevent.h>
#include <event2/bufferevent_ssl.h>
#include <event2/event.h>
#include <event2/util.h>
#include <nghttp2/nghttp2.h>
#include <openssl/ssl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

enum { MAX_STREAMS = 32, HEAD_LIMIT = 32768, BODY_LIMIT = 8388608 };
static const struct timeval idle = {60, 0};

int32_t bp_h2_peer(int32_t fd, unsigned char *out, size_t capacity) {
    struct sockaddr_storage peer = {0};
    socklen_t len = sizeof(peer);
    if (getpeername(fd, (struct sockaddr *)&peer, &len)) return -1;
    char text[INET6_ADDRSTRLEN];
    uint32_t scope = 0;
    if (peer.ss_family == AF_INET && len >= sizeof(struct sockaddr_in)) {
        const struct sockaddr_in *v4 = (const struct sockaddr_in *)&peer;
        if (!inet_ntop(AF_INET, &v4->sin_addr, text, sizeof(text))) return -1;
    } else if (peer.ss_family == AF_INET6 && len >= sizeof(struct sockaddr_in6)) {
        const struct sockaddr_in6 *v6 = (const struct sockaddr_in6 *)&peer;
        if (IN6_IS_ADDR_V4MAPPED(&v6->sin6_addr)) {
            if (!inet_ntop(AF_INET, v6->sin6_addr.s6_addr + 12, text, sizeof(text))) return -1;
        } else {
            if (!inet_ntop(AF_INET6, &v6->sin6_addr, text, sizeof(text))) return -1;
            scope = v6->sin6_scope_id;
        }
    } else return -1;
    int n = scope ? snprintf((char *)out, capacity, "%s%%%u", text, scope)
                  : snprintf((char *)out, capacity, "%s", text);
    return n > 0 && (size_t)n < capacity ? n : -1;
}

struct connection {
    struct event_base *base;
    struct bufferevent *client;
    nghttp2_session *session;
    uint16_t port;
    struct stream *first;
    size_t buffered;
    unsigned count;
    int negotiated;
};

struct stream {
    struct connection *conn;
    struct stream *next;
    int32_t id;
    struct bufferevent *backend;
    struct evbuffer *headers, *body, *trailers;
    char *method, *authority, *path;
    size_t header_bytes, credit, queued;
    int http, tunnel, ended, responded, eof;
    uint64_t remaining;
    enum { RAW, SIZE, PAYLOAD, TERMINATOR, TRAILERS } framing;
};

static void pump(struct connection *c) {
    if (nghttp2_session_send(c->session) < 0)
        event_base_loopbreak(c->base);
}

static ssize_t send_frame(nghttp2_session *session, const uint8_t *data,
                          size_t n, int flags, void *arg) {
    (void)session; (void)flags;
    struct connection *c = arg;
    if (evbuffer_get_length(bufferevent_get_output(c->client)) >= 262144)
        return NGHTTP2_ERR_WOULDBLOCK;
    return bufferevent_write(c->client, data, n) ? NGHTTP2_ERR_CALLBACK_FAILURE : (ssize_t)n;
}

static void release_stream(struct stream *s) {
    struct connection *c = s->conn;
    struct stream **link = &c->first;
    while (*link != s) link = &(*link)->next;
    *link = s->next;
    c->count--;
    c->buffered -= s->queued;
    if (s->backend) bufferevent_free(s->backend);
    if (s->headers) evbuffer_free(s->headers);
    if (s->trailers) evbuffer_free(s->trailers);
    if (s->body) {
        c->buffered -= evbuffer_get_length(s->body);
        evbuffer_free(s->body);
    }
    free(s->method);
    free(s->authority);
    free(s->path);
    free(s);
}

static int stream_closed(nghttp2_session *session, int32_t id, uint32_t error, void *arg) {
    (void)error; (void)arg;
    struct stream *s = nghttp2_session_get_stream_user_data(session, id);
    if (s) release_stream(s);
    return 0;
}

static int begin(nghttp2_session *session, const nghttp2_frame *frame, void *arg) {
    struct connection *c = arg;
    if (frame->headers.cat == NGHTTP2_HCAT_HEADERS) {
        struct stream *s = nghttp2_session_get_stream_user_data(session, frame->hd.stream_id);
        if (!s || s->tunnel || s->trailers || !(frame->hd.flags & NGHTTP2_FLAG_END_STREAM))
            return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE;
        s->trailers = evbuffer_new();
        return s->trailers ? 0 : NGHTTP2_ERR_CALLBACK_FAILURE;
    }
    if (frame->headers.cat != NGHTTP2_HCAT_REQUEST || c->count >= MAX_STREAMS)
        return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE;
    struct stream *s = calloc(1, sizeof(*s));
    if (!s) return NGHTTP2_ERR_CALLBACK_FAILURE;
    s->id = frame->hd.stream_id;
    s->conn = c;
    s->next = c->first;
    c->first = s;
    c->count++;
    s->headers = evbuffer_new();
    s->body = evbuffer_new();
    if (!s->headers || !s->body || nghttp2_session_set_stream_user_data(session, s->id, s))
        return NGHTTP2_ERR_CALLBACK_FAILURE;
    return 0;
}

static int forbidden_trailer(const char *key) {
    static const char *names[] = {"host", "content-length", "transfer-encoding", "connection",
        "keep-alive", "te", "trailer", "upgrade", "proxy-connection", "proxy-authorization",
        "proxy-authenticate", "authorization", "expect"};
    for (size_t i = 0; i < sizeof(names) / sizeof(names[0]); i++)
        if (!strcasecmp(key, names[i])) return 1;
    return *key == ':';
}

static int header(nghttp2_session *session, const nghttp2_frame *frame,
                  const uint8_t *key, size_t kn, const uint8_t *value,
                  size_t vn, uint8_t flags, void *arg) {
    (void)flags; (void)arg;
    struct stream *s = nghttp2_session_get_stream_user_data(session, frame->hd.stream_id);
    if (!s || kn + vn + 4 > HEAD_LIMIT - s->header_bytes)
        return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE;
    s->header_bytes += kn + vn + 4;
    const char *name = (const char *)key, *v = (const char *)value;
    if (memchr(v, 0, vn) || memchr(v, '\r', vn) || memchr(v, '\n', vn))
        return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE;
    if (!strcmp(name, "forwarded") || !strcmp(name, "x-forwarded-for") || !strcmp(name, "x-real-ip"))
        return 0;
    if (s->trailers) {
        if (forbidden_trailer(name)) return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE;
        return evbuffer_add_printf(s->trailers, "%s: %s\r\n", name, v) < 0 ? NGHTTP2_ERR_CALLBACK_FAILURE : 0;
    }
    char **field = NULL;
    if (!strcmp(name, ":method")) field = &s->method;
    else if (!strcmp(name, ":authority")) field = &s->authority;
    else if (!strcmp(name, ":path")) field = &s->path;
    else if (!strcmp(name, ":scheme")) s->http = !strcmp(v, "http");
    else if (name[0] != ':' && strcmp(name, "host") && strcmp(name, "content-length") &&
             strcmp(name, "expect") && strcmp(name, "te") && strcmp(name, "trailer")) {
        if (evbuffer_add_printf(s->headers, "%s: %s\r\n", name, v) < 0)
            return NGHTTP2_ERR_CALLBACK_FAILURE;
    }
    if (field) {
        if (*field || !vn || strpbrk(v, " \t")) return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE;
        *field = strndup(v, vn);
        if (!*field) return NGHTTP2_ERR_CALLBACK_FAILURE;
    }
    return 0;
}

static nghttp2_nv field(char *name, char *value) {
    return (nghttp2_nv){(uint8_t *)name, (uint8_t *)value, strlen(name), strlen(value), NGHTTP2_NV_FLAG_NONE};
}

static int reject(struct stream *s, char *status) {
    s->responded = 1;
    nghttp2_nv nv = field(":status", status);
    return nghttp2_submit_response(s->conn->session, s->id, &nv, 1, NULL);
}

static ssize_t chunk_body(struct stream *s, struct evbuffer *input, uint8_t *out, size_t n, uint32_t *flags) {
    const int invalid = NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE;
    for (;;) {
        size_t available = evbuffer_get_length(input);
        if (s->framing == PAYLOAD) {
            if (!available) break;
            size_t take = s->remaining < n ? (size_t)s->remaining : n;
            int copied = evbuffer_remove(input, out, take);
            if (copied <= 0) return invalid;
            s->remaining -= (size_t)copied;
            if (!s->remaining) s->framing = TERMINATOR;
            return copied;
        }
        if (s->framing == TERMINATOR) {
            if (available < 2) break;
            unsigned char end[2];
            if (evbuffer_remove(input, end, 2) != 2 || memcmp(end, "\r\n", 2)) return invalid;
            s->framing = SIZE;
            continue;
        }
        if (s->framing == SIZE) {
            struct evbuffer_ptr pos = evbuffer_search(input, "\r\n", 2, NULL);
            if (pos.pos < 0 && available <= 17) break;
            if (pos.pos <= 0 || pos.pos > 16) return invalid;
            char size[17];
            if (evbuffer_remove(input, size, (size_t)pos.pos) != pos.pos) return invalid;
            size[pos.pos] = 0;
            for (int i = 0; i < pos.pos; i++)
                if (!isxdigit((unsigned char)size[i])) return invalid;
            evbuffer_drain(input, 2);
            s->remaining = strtoull(size, NULL, 16);
            s->framing = s->remaining ? PAYLOAD : TRAILERS;
            continue;
        }
        if (available < 2) break;
        unsigned char prefix[2];
        if (evbuffer_copyout(input, prefix, 2) != 2) return invalid;
        if (!memcmp(prefix, "\r\n", 2)) {
            evbuffer_drain(input, 2);
            *flags |= NGHTTP2_DATA_FLAG_EOF;
            return 0;
        }
        struct evbuffer_ptr end = evbuffer_search(input, "\r\n\r\n", 4, NULL);
        if (end.pos < 0 && available < HEAD_LIMIT) break;
        if (end.pos < 0 || end.pos > HEAD_LIMIT) return invalid;
        char text[HEAD_LIMIT + 1];
        if (evbuffer_remove(input, text, (size_t)end.pos) != end.pos) return invalid;
        text[end.pos] = 0;
        evbuffer_drain(input, 4);
        nghttp2_nv nv[128];
        size_t used = 0;
        char *state = NULL;
        for (char *line = strtok_r(text, "\r\n", &state); line; line = strtok_r(NULL, "\r\n", &state)) {
            char *sep = strchr(line, ':');
            if (!sep || sep == line || used == 128) return invalid;
            *sep++ = 0;
            while (*sep == ' ' || *sep == '\t') sep++;
            for (char *p = line; *p; p++) *p = (char)tolower((unsigned char)*p);
            if (forbidden_trailer(line)) return invalid;
            nv[used++] = field(line, sep);
        }
        if (nghttp2_submit_trailer(s->conn->session, s->id, nv, used)) return invalid;
        *flags |= NGHTTP2_DATA_FLAG_EOF | NGHTTP2_DATA_FLAG_NO_END_STREAM;
        return 0;
    }
    return s->eof ? invalid : NGHTTP2_ERR_DEFERRED;
}

static ssize_t read_body(nghttp2_session *session, int32_t id, uint8_t *out,
                         size_t n, uint32_t *flags, nghttp2_data_source *source, void *arg) {
    (void)session; (void)id; (void)arg;
    struct stream *s = source->ptr;
    struct evbuffer *input = bufferevent_get_input(s->backend);
    if (s->framing != RAW) return chunk_body(s, input, out, n, flags);
    int len = evbuffer_remove(input, out, n);
    if (len < 0) return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE;
    if (s->eof && !evbuffer_get_length(input)) *flags |= NGHTTP2_DATA_FLAG_EOF;
    else if (!len) return NGHTTP2_ERR_DEFERRED;
    return len;
}

static int response(struct stream *s, char *text) {
    char *state = NULL;
    char *line = strtok_r(text, "\r\n", &state);
    if (!line || strlen(line) < 12 || strncmp(line, "HTTP/1.", 7) ||
        line[8] != ' ' || !isdigit((unsigned char)line[9]) ||
        !isdigit((unsigned char)line[10]) || !isdigit((unsigned char)line[11]))
        return -1;
    line[12] = 0;
    nghttp2_nv nv[128];
    size_t used = 0;
    nv[used++] = field(":status", line + 9);
    while ((line = strtok_r(NULL, "\r\n", &state))) {
        char *sep = strchr(line, ':');
        if (!sep || sep == line || used == 128) return -1;
        *sep++ = 0;
        while (*sep == ' ' || *sep == '\t') sep++;
        for (char *p = line; *p; p++) *p = (char)tolower((unsigned char)*p);
        if (!strcmp(line, "connection") || !strcmp(line, "keep-alive") ||
            !strcmp(line, "proxy-connection") || !strcmp(line, "upgrade")) continue;
        if (!strcmp(line, "transfer-encoding")) {
            if (strcasecmp(sep, "chunked") || s->tunnel) return -1;
            s->framing = SIZE;
            continue;
        }
        if (!strcmp(line, "trailer")) continue;
        nv[used++] = field(line, sep);
    }
    nghttp2_data_provider provider = {.source.ptr = s, .read_callback = read_body};
    if (nghttp2_submit_response(s->conn->session, s->id, nv, used, &provider)) return -1;
    s->responded = 1;
    return 0;
}

static void backend_read(struct bufferevent *bev, void *arg) {
    struct stream *s = arg;
    struct connection *c = s->conn;
    struct evbuffer *input = bufferevent_get_input(bev);
    if (!s->responded) {
        struct evbuffer_ptr split = evbuffer_search(input, "\r\n\r\n", 4, NULL);
        if (split.pos < 0 && evbuffer_get_length(input) < HEAD_LIMIT && !s->eof) return;
        char head[HEAD_LIMIT + 1];
        if (split.pos < 0 || split.pos > HEAD_LIMIT) {
            reject(s, "502");
        } else {
            evbuffer_remove(input, head, (size_t)split.pos);
            head[split.pos] = 0;
            evbuffer_drain(input, 4);
            if (response(s, head)) reject(s, "502");
        }
    } else {
        nghttp2_session_resume_data(c->session, s->id);
    }
    pump(c);
}

static void backend_write(struct bufferevent *bev, void *arg) {
    struct stream *s = arg;
    if (evbuffer_get_length(bufferevent_get_output(bev))) return;
    s->conn->buffered -= s->queued;
    s->queued = 0;
    if (s->ended && s->tunnel) shutdown(bufferevent_getfd(bev), SHUT_WR);
    if (s->credit) {
        nghttp2_session_consume_stream(s->conn->session, s->id, s->credit);
        s->credit = 0;
        pump(s->conn);
    }
}

static void backend_event(struct bufferevent *bev, short events, void *arg) {
    struct stream *s = arg;
    if (events & (BEV_EVENT_EOF | BEV_EVENT_ERROR | BEV_EVENT_TIMEOUT)) {
        s->eof = 1;
        backend_read(bev, s);
    }
}

static int dispatch(struct stream *s) {
    struct connection *c = s->conn;
    s->backend = bufferevent_socket_new(c->base, -1, BEV_OPT_CLOSE_ON_FREE | BEV_OPT_DEFER_CALLBACKS);
    if (!s->backend) return NGHTTP2_ERR_CALLBACK_FAILURE;
    struct bufferevent *bev = s->backend;
    bufferevent_setcb(bev, backend_read, backend_write, backend_event, s);
    bufferevent_setwatermark(bev, EV_READ, 0, 65536);
    bufferevent_set_timeouts(bev, &idle, &idle);
    struct sockaddr_in addr = {.sin_family = AF_INET, .sin_port = htons(c->port),
                               .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
    if (bufferevent_socket_connect(bev, (struct sockaddr *)&addr, sizeof(addr)) < 0)
        return reject(s, "502");
    struct evbuffer *out = bufferevent_get_output(bev);
    if (s->tunnel) {
        if (evbuffer_add_printf(out, "CONNECT %s HTTP/1.0\r\n", s->authority) < 0)
            return NGHTTP2_ERR_CALLBACK_FAILURE;
    } else {
        if (evbuffer_add_printf(out, "%s http://%s%s HTTP/1.1\r\n",
                                s->method, s->authority, s->path) < 0)
            return NGHTTP2_ERR_CALLBACK_FAILURE;
        if (s->trailers) {
            if (evbuffer_add_printf(out, "Transfer-Encoding: chunked\r\n") < 0)
                return NGHTTP2_ERR_CALLBACK_FAILURE;
        } else if (evbuffer_add_printf(out, "Content-Length: %zu\r\n", evbuffer_get_length(s->body)) < 0)
            return NGHTTP2_ERR_CALLBACK_FAILURE;
    }
    if (evbuffer_add_printf(out, "Host: %s\r\nConnection: close\r\n", s->authority) < 0 ||
        evbuffer_add_buffer(out, s->headers) || evbuffer_add(out, "\r\n", 2)) return NGHTTP2_ERR_CALLBACK_FAILURE;
    size_t queued = evbuffer_get_length(s->body);
    if (s->trailers && queued && evbuffer_add_printf(out, "%zx\r\n", queued) < 0)
        return NGHTTP2_ERR_CALLBACK_FAILURE;
    if (evbuffer_add_buffer(out, s->body)) return NGHTTP2_ERR_CALLBACK_FAILURE;
    s->queued = queued;
    if (s->trailers) {
        if ((queued && evbuffer_add(out, "\r\n", 2)) || evbuffer_add(out, "0\r\n", 3) ||
            evbuffer_add_buffer(out, s->trailers) || evbuffer_add(out, "\r\n", 2))
            return NGHTTP2_ERR_CALLBACK_FAILURE;
    }
    bufferevent_enable(bev, EV_READ | EV_WRITE);
    return 0;
}

static int received(nghttp2_session *session, const nghttp2_frame *frame, void *arg) {
    (void)arg;
    if (frame->hd.type != NGHTTP2_HEADERS && frame->hd.type != NGHTTP2_DATA) return 0;
    struct stream *s = nghttp2_session_get_stream_user_data(session, frame->hd.stream_id);
    if (!s) return 0;
    s->ended = (frame->hd.flags & NGHTTP2_FLAG_END_STREAM) != 0;
    if (frame->hd.type == NGHTTP2_HEADERS && frame->headers.cat == NGHTTP2_HCAT_REQUEST) {
        if (!s->method || !s->authority || strpbrk(s->authority, "/?#@")) return reject(s, "400");
        s->tunnel = !strcmp(s->method, "CONNECT");
        if (!s->tunnel && (!s->http || !s->path || *s->path != '/')) return reject(s, "400");
        if (s->tunnel) return dispatch(s);
    }
    if (s->ended && !s->responded && !s->backend) return dispatch(s);
    if (s->ended && s->tunnel && s->backend &&
        !evbuffer_get_length(bufferevent_get_output(s->backend))) {
        shutdown(bufferevent_getfd(s->backend), SHUT_WR);
    }
    return 0;
}

static int data_chunk(nghttp2_session *session, uint8_t flags, int32_t id,
                      const uint8_t *data, size_t n, void *arg) {
    (void)flags;
    struct connection *c = arg;
    struct stream *s = nghttp2_session_get_stream_user_data(session, id);
    if (!s || (s->responded && !s->tunnel)) return nghttp2_session_consume(session, id, n);
    if (s->tunnel && s->backend) {
        if (bufferevent_write(s->backend, data, n)) return NGHTTP2_ERR_CALLBACK_FAILURE;
        s->credit += n;
        return nghttp2_session_consume_connection(session, n);
    }
    if (n > BODY_LIMIT - c->buffered) {
        nghttp2_session_consume(session, id, n);
        return reject(s, "413");
    }
    if (evbuffer_add(s->body, data, n)) return NGHTTP2_ERR_CALLBACK_FAILURE;
    c->buffered += n;
    return nghttp2_session_consume(session, id, n);
}

static void client_read(struct bufferevent *bev, void *arg) {
    struct connection *c = arg;
    if (!c->negotiated) {
        event_base_loopbreak(c->base);
        return;
    }
    struct evbuffer *input = bufferevent_get_input(bev);
    unsigned char bytes[16384];
    int n;
    while ((n = evbuffer_remove(input, bytes, sizeof(bytes))) > 0) {
        if (nghttp2_session_mem_recv(c->session, bytes, (size_t)n) != n) {
            event_base_loopbreak(c->base);
            return;
        }
    }
    pump(c);
}

static void client_write(struct bufferevent *bev, void *arg) {
    (void)bev;
    pump(arg);
}

static void client_event(struct bufferevent *bev, short events, void *arg) {
    struct connection *c = arg;
    if (events & BEV_EVENT_CONNECTED) {
        const unsigned char *protocol = NULL;
        unsigned len;
        SSL_get0_alpn_selected(bufferevent_openssl_get_ssl(bev), &protocol, &len);
        if (len == 2 && !memcmp(protocol, "h2", 2)) {
            c->negotiated = 1;
            pump(c);
            return;
        }
    }
    event_base_loopbreak(c->base);
}

static int alpn(SSL *ssl, const unsigned char **out, unsigned char *len,
                const unsigned char *in, unsigned size, void *arg) {
    (void)ssl; (void)arg;
    if (nghttp2_select_next_protocol((unsigned char **)out, len, in, size) != 1)
        return SSL_TLSEXT_ERR_ALERT_FATAL;
    return SSL_TLSEXT_ERR_OK;
}

int32_t bp_h2_serve(int32_t socket_fd, uint16_t port, const char *cert, const char *key) {
    struct connection c = {.port = port};
    nghttp2_session_callbacks *cb = NULL;
    nghttp2_option *options = NULL;
    SSL_CTX *ctx = SSL_CTX_new(TLS_server_method());
    SSL *ssl = NULL;
    int rc = -1;
    if (!ctx || !SSL_CTX_set_min_proto_version(ctx, TLS1_2_VERSION) ||
        !SSL_CTX_use_certificate_chain_file(ctx, cert) ||
        !SSL_CTX_use_PrivateKey_file(ctx, key, SSL_FILETYPE_PEM) || !SSL_CTX_check_private_key(ctx)) goto done;
    SSL_CTX_set_alpn_select_cb(ctx, alpn, NULL);
    ssl = SSL_new(ctx);
    c.base = event_base_new();
    if (!ssl || !c.base || nghttp2_session_callbacks_new(&cb) || nghttp2_option_new(&options)) goto done;
    nghttp2_session_callbacks_set_send_callback(cb, send_frame);
    nghttp2_session_callbacks_set_on_begin_headers_callback(cb, begin);
    nghttp2_session_callbacks_set_on_header_callback(cb, header);
    nghttp2_session_callbacks_set_on_data_chunk_recv_callback(cb, data_chunk);
    nghttp2_session_callbacks_set_on_frame_recv_callback(cb, received);
    nghttp2_session_callbacks_set_on_stream_close_callback(cb, stream_closed);
    nghttp2_option_set_no_auto_window_update(options, 1);
    if (nghttp2_session_server_new2(&c.session, cb, &c, options)) goto done;
    nghttp2_settings_entry settings[] = {{NGHTTP2_SETTINGS_MAX_CONCURRENT_STREAMS, MAX_STREAMS},
                                         {NGHTTP2_SETTINGS_MAX_HEADER_LIST_SIZE, HEAD_LIMIT}};
    if (nghttp2_submit_settings(c.session, NGHTTP2_FLAG_NONE, settings, 2)) goto done;
    if (evutil_make_socket_nonblocking(socket_fd)) goto done;
    c.client = bufferevent_openssl_socket_new(c.base, socket_fd, ssl, BUFFEREVENT_SSL_ACCEPTING, 0);
    if (!c.client) goto done;
    bufferevent_setcb(c.client, client_read, client_write, client_event, &c);
    bufferevent_set_timeouts(c.client, &idle, &idle);
    bufferevent_enable(c.client, EV_READ | EV_WRITE);
    rc = event_base_dispatch(c.base) < 0 ? -1 : 0;
done:
    while (c.first) release_stream(c.first);
    if (c.client) bufferevent_free(c.client);
    if (c.base) event_base_free(c.base);
    nghttp2_session_del(c.session);
    nghttp2_session_callbacks_del(cb);
    nghttp2_option_del(options);
    SSL_free(ssl);
    SSL_CTX_free(ctx);
    return rc;
}
