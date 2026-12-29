# Compatibility target

Reference: [elazarl/goproxy at fd0c145](https://github.com/elazarl/goproxy/tree/fd0c145cdd6ef42a1a9a216e18f250ff997ab3c9), by Elazar Leibovich and contributors ([upstream license](GOPROXY-LICENSE)). Original Blood implementation. This tracks behavior, not source compatibility; Go's `net/http` types and closure-based builder do not exist in Blood. The reference tests below identify target behavior, not Go tests run against Blood.

| Upstream surface | Blood equivalent and evidence | Open differences |
|---|---|---|
| `ProxyHttpServer`, `ServeHTTP`, `ProxyCtx` | `handle`, `serve_with`, `Options`, `Hooks`, `Context`, `Event`, retained destination headers; `test_http_while_tunnel_open`, `test_local_health`, `test_forward` | Caller supplies sockets. No arbitrary user data or request cancellation. Unlike `KeepHeader`, proxy credentials are never forwarded to the origin |
| `OnRequest`, `Do`, `DoFunc`, `NewResponse`, `TextResponse` | `on_request`, `RequestRule`, `new_response`, `text_response`; `filters_tests`, `test_short_circuit`, `test_stream_upload`, `test_stream_chunked_upload` | Buffered by default; streamed uploads expose headers only and finish before the upstream response is read |
| `OnResponse`, `HandleBytes`, `Charset` | `on_response`, `ResponseRule`, mutable body and `charset`; `filters_tests`, `test_response_hook_on_transport_failure` | No Go reader/closer semantics; errors produce a mutable 502 rather than a nil response |
| `dispatcher.go` conditions | `url_is`, `url_has_prefix`, `url_matches`, `req_host_matches`, `req_host_is`, `src_ip_is`, `dst_host_is`, `is_local_host`, `content_type_is`, `status_code_is` | Normalized hosts, Blood regex syntax, source supplied by caller |
| `RoundTripper`, `ConnectDial`, `NewConnectDialToProxy` | `Transport`, `Direct`, `round_trip`, `dial`, `round_trip_via`, `connect_via`; integration `test_forward`, `test_dial_failure`, `test_parent_http`, `test_parent_connect` | No environment selection, authenticated parent, pooling or transparent decompression |
| `HandleConnect`, `AlwaysReject`, `HijackConnect` | `on_connect`, `ConnectRule`, `ConnectAction`, transport hijack callback. `test_deny`, `test_early_and_half_close`, `test_auth_challenge`, `test_hijack`, `test_redirect_tls` | 407 challenge only, no built-in authentication or retries |
| `RemoveProxyHeaders`, HTTP framing | connection-token stripping, repeated fields, length, chunked and EOF framing, pipelining and trailers; `test_forward`, `test_head`, `test_chunked_continue`, `test_reject_ambiguous_length`, `test_trailers`, `test_pipeline_after_body` | Upstream interim responses consumed, not forwarded |
| SSE, `101 Switching Protocols`, WebSocket relay | Opt-in HTTP/1.1 `stream_response`, early bytes, half-close, validation; `test_stream_headers_before_body`, `test_stream_large`, `test_upgrade`, `test_bad_upgrade` | Streaming uses `Transport.dial`, not a custom buffered round trip; header hook only |
| `AlwaysMitm`, `TLSConfigFromCA`, `CertStorage`, HTTP/2 | Not implemented. CONNECT is opaque. | Blood 0.0.26 warns its TLS stack is unaudited. Requires a vetted TLS adapter, explicit caller-managed identity and trust, verified upstream hostname, and dedicated tests. No shared CA keys. |

Scope: the root library first. Optional extensions and examples are not included in this matrix.

### Verification notes

The pinned Go implementation separately passed `TestTrailersForwarded`, `TestNoTrailersUnchanged`, `TestStreamingHeadersFlushedBeforeBody`, `TestHeadReqHasContentLength`, `TestChunkedResponse`, `TestIsLocalHost`, `TestGenericProtocolUpgrade*` and `TestWebSocketHttpEarlyClientFrame`. Blood's loopback tests exercise corresponding HTTP/1.x wire behavior, not the Go TLS subtests.

On Linux x86-64 a separate Blood 0.0.26 native FFI probe linked OpenSSL 3.0.13, verified a temporary loopback certificate and hostname, rejected the wrong hostname, negotiated `h2` with ALPN, and resolved nghttp2's client/server session constructors. That demonstrates adapter feasibility, **not** an HTTP/2 transaction or a TLS feature in this library. An optional adapter would need explicit FFI grants, client and server TLS lifetimes, buffered early-byte handling, per-stream flow control, cancellation and interoperability tests.
