# Optional outbound transport

`curl_transport` implements the buffered `proxy.Transport` interface with libcurl. It is separate from `proxy.Direct`; the default example does not link libcurl. Tested with Blood 0.0.26, Linux x86-64, libcurl 8.5.0 (OpenSSL and nghttp2). Use an up-to-date vendor build with HTTP/2 support and development headers (`libcurl4-openssl-dev` on Ubuntu). The binding uses libcurl 7.85+ APIs.

```sh
blood pkg fetch
blood build curl_example.main -o /tmp/proxy-curl
python3 tests/curl_transport.py /tmp/proxy-curl
```

Tests use Python, OpenSSL and Go's standard-library HTTP/2 server. Certificates are temporary. The command-line consumer makes two requests to `/probe`; it takes scheme, host, port, CA file (empty for system roots), mode (`direct`, `env`, `cancel`) and deadline in milliseconds.

## Using the adapter

Add `curl_transport` as a workspace member and declare the explicit `allow_ffi` grant shown in [curl_example/package.blood](../curl_example/package.blood). Provide `curl_transport.Native` and `curl_transport.Client(move config)` as in [the consumer](../curl_example/main.blood). Alternatively call `curl_transport.fetch(req, session, config)` directly. The adapter is for an application that explicitly selects the origin scheme and port; it does **not** decrypt CONNECT or automatically change port 80 to 443.

- `Config {}` selects HTTPS with peer and hostname verification and a 30-second deadline. `ca_file` selects a trusted PEM file. `https: false` explicitly selects HTTP. No redirects are followed. HTTP/2 is negotiated on TLS when supported by the installed libcurl.
- `environment_proxy` defaults to false. Enabling it opts into libcurl's environment semantics (`http_proxy`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` and lower-case variants; uppercase HTTP_PROXY is intentionally ignored). Only opt in when the process environment is trusted.
- Each native thread retains up to 16 connections; individual requests reset libcurl options before reuse. There is no cross-thread pooling. Use one trust policy per worker. `cancel(session)` asks active transfers with that ID to stop on the next libcurl progress callback. Allocate process-unique IDs. Cancellation is cooperative and can take roughly a second when idle. `timeout_ms` must be 1–3600000. Timeout becomes `IoKind.TimedOut`; other libcurl failures use `IoKind.Other` with the numeric CURLcode, including 42 for cancellation.
- During buffered proxy serving, `Client.round_trip_with_client` also checks the downstream socket for EOF or reset on progress callbacks without consuming data. EOF (including a write-half close) cancels with code 42. Data waiting for the next request can mask EOF. Set `req.cancel_on_eof = false` to support HTTP clients that half-close before reading; deadlines and explicit `cancel(session)` still apply. Standalone `fetch` has no client to monitor.
- Unless the request preserves Accept-Encoding, is HEAD or contains Range, libcurl negotiates and decodes gzip/deflate. Buffered output limits: 32 KiB of final headers plus trailers combined, 8 MiB decoded body. Response trailers are available as `reply.trailers`. For streaming, upgrades and CONNECT use a dedicated raw transport: the adapter refuses raw dialing when HTTPS or environment proxying is enabled to avoid silently bypassing those choices.
- Nonempty `req.trailers` selects a dedicated HTTP/1.1 chunked upload, even for an empty body. Fields are validated before connecting and limited to 32 KiB. HEAD and `h2_trailers` reject this combination. Do not pool these uploads: repeated trailer transfers on a reset libcurl 8.5 handle failed memory checks here; separate handles passed Valgrind and preserved both trailer blocks. Use the example's `upload` mode for two POSTs with trailers.
- For HTTPS origins requiring response trailers use `h2_trailers: true` (`h2-trailers` example mode). With libcurl 8.5.0 a Content-Length can otherwise end the transfer before the trailing HEADERS arrive. This mode reads through HTTP/2 stream completion, rejects HTTP/1.x responses and does not relax certificate verification. Use the default mode for HTTP/1.1 chunked trailers.
