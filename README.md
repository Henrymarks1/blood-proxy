# blood-proxy

Experimental Blood forward proxy library, inspired by [elazarl/goproxy](https://github.com/elazarl/goproxy). Not production ready. No embedded keys or trust roots. CONNECT relays opaque bytes by default; it does not decrypt TLS. An [optional native transport](curl_transport/README.md) supports pooled outbound HTTP, verified HTTPS, HTTP/2 negotiation, cancellation and decompression.

For explicit HTTP/2 clients, the [optional inbound adapter](h2/README.md) accepts TLS for the proxy's own hostname and routes multiplexed streams through your loopback Blood proxy. It leaves CONNECT payloads opaque. Use [`Config.admit`](h2/README.md#peer-identity-and-filtering) for client-IP checks before TLS; backend hooks see the adapter’s loopback IP.

## Run the example

Use Blood 0.0.26 and Clang 18 (tested on Linux x86-64). The integration suite also requires Python 3.10+ and OpenSSL 3 for an ephemeral loopback TLS origin. From this workspace:

```sh
blood pkg fetch
blood check
blood test
blood lint
blood build example.main -o /tmp/blood-proxy
python3 tests/integration.py /tmp/blood-proxy
/tmp/blood-proxy
```

The example binds `127.0.0.1:8899`, adds request and response headers, synthesizes a 403 for `/blocked`, and permits CONNECT to `127.0.0.1`. It also demonstrates three test names: `alias.invalid` redirects to loopback, `echo.invalid` echoes early bytes and `challenge.invalid` sends a 407 challenge. Try `curl -i -x http://127.0.0.1:8899 http://example.org/blocked` with proxy bypass disabled. Only run on a trusted machine: HTTP can access arbitrary destinations, including private networks.

An optional argument specifies a loopback HTTP parent proxy port. For instance, `/tmp/blood-proxy 9000` routes both HTTP and CONNECT through `127.0.0.1:9000`. The example `Routes` layer shows how to select `round_trip_via` and `connect_via` instead of direct connections. Never point the parent back at this proxy.

## Embed

See [example/main.blood](example/main.blood) for a separate consumer. Add `proxy/` as a workspace member and use the dependency from [example/package.blood](example/package.blood). Provide a `proxy.Hooks` layer and `proxy.Direct` (or your own `proxy.Transport`). Call `proxy.handle(client, session_id)` for one transaction or `proxy.serve_connection(client, ids)` for persistent HTTP/1.x with a shared `std.sync.Atomic<u64>` session counter. Both borrow the socket; the caller closes it and owns scheduling.

* `request` edits a plain HTTP request or returns a synthetic response to skip transport. Set `req.keep_accept_encoding = true` to forward Accept-Encoding. `response` can edit either type of reply, including its binary body. A transport failure supplies a 502 response and `ctx.transport_error` for the handler to inspect or replace. `Context.user_data` carries application state between callbacks.
* `connect` runs before DNS or dialing. Accept, redirect, reject, or take control via a custom transport's `hijack` (including any early bytes). Only select hijack if your transport implements it. `ProxyAuthHijack` sends the 407 status line first; the handler writes the remaining headers and body. Read `ctx.proxy_authorization` only in `request` or `connect`; the library clears it before transport and completion. Do not log it.
* `complete` sees outcome, elapsed nanoseconds and payload bytes, excluding headers. HTTP counts the request body on round-trip success and the response body delivered to the client; CONNECT counts successfully relayed bytes in each direction.

`ctx.metadata` carries a structured `std.json.Value` across hooks alongside the simple `user_data` string. CONNECT hooks can inspect `ctx.connect_headers` and `ctx.connect_target`. Set `ctx.reject_response` before returning `.Reject` for a custom 4xx/5xx. `Options.connection_error` can return a custom 4xx/5xx reply for a failed CONNECT dial; the I/O error kind is available on `ctx.transport_error`. `Options.preserve_header_case` preserves HTTP/1.x field spelling for ordinary request and response fields on the Blood transport. Hop-by-hop removal and lookups remain case-insensitive.

Use `on_request`, `on_response` and `on_connect` inside the respective hooks for ordered rule lists. See [executable examples](proxy/filters_tests.blood) and the [parity tracker](PARITY.md). Conditions within one rule are ANDed. Use ordinary Blood expressions for negation and OR. Stored handlers are non-capturing functions; use a layer for state or capabilities.

* `ResponseRule.request_conditions` accepts the same predicates as `RequestRule.conditions` and runs them before the response predicates. `accepted_text(text)` returns 202 with `text/plain`, like Go's `TextResponse`; `text_response(status, text)` remains the UTF-8 helper.
* `req_host_is`, `req_host_matches` and URL predicates now use `request_authority(req)`: the original spelling, including case and explicit `:80`, while it still identifies the current destination. **For normalized hostname policy use `dst_host_is(req.destination, ...)` instead.** The wire path is `/` for an empty URL path, but path filters see `""` until rewritten. Clear `req.original_path_empty` to explicitly rewrite that path to `/`.
* `req.dial_target` sets a per-request socket destination without changing the URL or Host. Both `Direct` and streaming (including Upgrade) honor it. Check policy for **both** destinations. Custom buffered transports should use `dial_destination(req)` or reject unsupported overrides; `round_trip_via` and `curl_transport.fetch` reject them rather than silently dialing the original destination.
* A failed stream dial or read before final headers runs the response hook with a buffered 502 and `ctx.transport_error`, then closes the connection. A failure after the response starts closes it without calling the hook twice or appending a second reply.
* `Transport.dial_with(target, ctx)` receives request state for streams, Upgrade and authorized CONNECT. It defaults to `dial(target)`. `Transport.round_trip_with_client(req, mut ctx, client)` defaults to `round_trip`; override it to use the same routing callback and `exchange_with_client(req, upstream, client)` for buffered HTTP. Both descriptors are borrowed. The example routes `dial.invalid` to loopback based on hook state.
* `Direct` and `round_trip_via_with_client` monitor downstream EOF during buffered TCP connect and exchange. Streaming HTTP and pending Upgrade handshakes run `Transport.dial_with` in a cancellable scope. Blood socket waits cooperate automatically; custom code can check `std.tasks.scope_cancelled()` between operations. Blocking system DNS and foreign calls must return on their own. Response reads are monitored once the upload reader releases the socket. Provide `std.sys.Poll` and `std.tasks.PoolTasks` as in the example. `curl_transport.Client` checks EOF on progress callbacks. Standalone calls without a client socket have no EOF monitor.
* A TCP write-half close also looks like EOF. As in Go, HTTP requests default to cancellation on EOF until an upgrade succeeds. Queued socket bytes can mask EOF; bytes already buffered with the headers cannot. If clients deliberately send FIN before reading the reply or 101, set `req.cancel_on_eof = false` in the request hook, as for `/half-close` in the example. This also disables automatic cancellation on a full disconnect for that request. CONNECT and established upgrades retain independent half-close semantics regardless of this setting.

`proxy.pattern` compiles a search expression with Blood's pinned first-party `regex` package for `url_matches` and `req_host_matches`. URL predicates use the decoded path without the query; forwarding preserves the original path. `serve_with` accepts `Options` for a request limit, Accept-Encoding behavior, a non-proxy callback and a source address. `destination_headers` prepends application response fields without discarding repeated origin fields. Set `source_ip` from the accepted socket, never from a client-supplied header. The example uses `std.os.peer_addr` on its IPv4 listener and serves `/health` locally. Only the example needs libc access; the library itself does not require FFI.

### Streaming and upgrades

Set `req.stream_response = true` in `request` to send HTTP/1.1 via `Transport.dial_with` instead of the buffered `Transport.round_trip_with_client`. Apply any routing policy to both operations. The example opts in on `/stream`, `Accept: text/event-stream` and Upgrade handshakes. `response` sees `res.streaming = true` before the proxy flushes headers. Edit headers there, not the body; the relay copies fixed-length, chunked or EOF-delimited data incrementally. This mode does not impose the buffered 8 MiB response cap. For an accepted 101 the proxy validates both Connection and Upgrade, then relays opaque bytes including early data in both directions. It does not parse WebSocket frames.

For uploads set `Options.stream_upload` to a predicate, as for `/upload` in the example. Matching HTTP/1.1 uploads use the same streaming transport in both directions. The request hook runs before sending `100 Continue` or reading the body. It can short-circuit or edit headers, but when `req.streaming_upload` is true, leave body and trailers empty. Supply `std.tasks.PoolTasks` at the server root: a scoped task streams length-framed or chunked uploads while the caller relays the response. If an origin responds before the upload completes, the connection is not reused. An unfinished upload is cancelled when the response finishes. Upgrades finish any request body before switching protocols.

Blocking I/O, four workers in the example. Client connections can pipeline requests; origin connections are not pooled by `Direct`. Plain HTTP requires absolute-form `http://` URLs; use DNS names, IPv4 or bracketed IPv6. Limited header syntax and UTF-8, buffered bodies up to 8 MiB. Supports `100-continue` and converts chunked bodies to Content-Length (9 MiB wire limit) unless `trailers` require chunked framing. CONNECT has a 60-second read-idle limit. It requires an explicit port unless `Options.allow_implicit_connect_port` is enabled, as in the example, to default to port 80 before policy evaluation. No authentication, HTTP read/write deadlines, DNS pinning or slow-client protection in `Direct`. Hooks and transports are trusted code: validate rewrites and do not interpolate untrusted text into headers.
