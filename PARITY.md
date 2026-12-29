# Compatibility target

Reference: [elazarl/goproxy at fd0c145](https://github.com/elazarl/goproxy/tree/fd0c145cdd6ef42a1a9a216e18f250ff997ab3c9), by Elazar Leibovich and contributors ([upstream license](GOPROXY-LICENSE)). Original Blood implementation. This tracks behavior, not source compatibility; Go's `net/http` types and closure-based builder do not exist in Blood. The reference tests below identify target behavior, not Go tests run against Blood.

| Upstream surface | Blood equivalent and evidence | Open differences |
|---|---|---|
| `ProxyHttpServer`, `ServeHTTP`, `ProxyCtx` | `handle`, `serve_with`, `Options`, `Hooks`, `Context`, `Event`, retained destination headers, case preservation, structured metadata, CONNECT headers and error handler; `test_http_while_tunnel_open`, `test_local_health`, `test_forward`, `test_dial_failure` | Caller supplies sockets. Metadata is JSON, not arbitrary Go objects. Unlike `KeepHeader`, proxy credentials are never forwarded to the origin |
| `OnRequest`, `Do`, `DoFunc`, `NewResponse`, `TextResponse` | `on_request`, `RequestRule`, `new_response`, `text_response`; `filters_tests`, `test_short_circuit`, `test_stream_upload`, `test_stream_chunked_upload`, `test_duplex`, `test_early_upload_rejection` | Buffered by default; duplex HTTP/1.1 streaming exposes headers only, closes on early replies and uses a scoped task |
| `OnResponse`, `HandleBytes`, `Charset` | `on_response`, `ResponseRule`, mutable body and `charset`; `filters_tests`, `test_response_hook_on_transport_failure` | No Go reader/closer semantics; errors produce a mutable 502 rather than a nil response |
| `dispatcher.go` conditions | `url_is`, `url_has_prefix`, `url_matches`, `req_host_matches`, `req_host_is`, `src_ip_is`, `dst_host_is`, `is_local_host`, `content_type_is`, `status_code_is` | Normalized hosts, Blood regex syntax, source supplied by caller |
| `RoundTripper`, `ConnectDial`, `NewConnectDialToProxy` | `Transport`, `Direct`, `round_trip`, `dial`, `round_trip_via`, `connect_via`; integration `test_forward`, `test_dial_failure`, `test_parent_http`, `test_parent_connect` | Default transport uses fresh connections and explicit parents |
| Pooling, cancellation, environment and decoding | [Opt-in libcurl](curl_transport/README.md); `test_reuse_and_decompress`, `test_cancel`, `test_deadline`, `test_environment_opt_in`, `test_tls_verification`, `test_http2` | Buffered transfers only, per-thread pool, explicit session cancellation rather than automatic disconnect cancellation, libcurl environment semantics |
| `HandleConnect`, `AlwaysReject`, `HijackConnect` | `on_connect`, `ConnectRule`, `ConnectAction`, transport hijack callback. `test_deny`, `test_early_and_half_close`, `test_auth_challenge`, `test_hijack`, `test_redirect_tls` | 407 challenge only, no built-in authentication or retries |
| `RemoveProxyHeaders`, HTTP framing | connection-token stripping, repeated fields, length, chunked and EOF framing, pipelining and trailers; `test_forward`, `test_head`, `test_chunked_continue`, `test_reject_ambiguous_length`, `test_trailers`, `test_pipeline_after_body` | Upstream interim responses consumed, not forwarded |
| SSE, `101 Switching Protocols`, WebSocket relay | Opt-in HTTP/1.1 `stream_response`, early bytes, half-close, validation; `test_stream_headers_before_body`, `test_stream_large`, `test_upgrade`, `test_bad_upgrade` | Streaming uses `Transport.dial`, not a custom buffered round trip; header hook only |
| HTTP/2 proxy, `TestConnectAcceptProxyOverHTTP2`, `TestHTTP2ConnectFailure` | [Inbound adapter](h2/README.md) with caller-managed proxy TLS, multiplexed CONNECT, POST, policy failure, stream reset, request/response trailers and streaming late fields. Verified outbound HTTPS and HTTP/2 through libcurl. | Requires a dedicated loopback HTTP/1.x backend. Filters see the adapter peer, not the original client. Ordinary HTTP/2 uploads are buffered. |
| `AlwaysMitm`, `TLSConfigFromCA`, `CertStorage` | CONNECT is opaque. | No interception, certificate issuance or shared CA keys |

Scope: the root library first. Optional extensions and examples are not included in this matrix.

### Verification notes

The pinned Go implementation separately passed `TestTrailersForwarded`, `TestNoTrailersUnchanged`, `TestStreamingHeadersFlushedBeforeBody`, `TestHeadReqHasContentLength`, `TestChunkedResponse`, `TestIsLocalHost`, `TestGenericProtocolUpgrade*` and `TestWebSocketHttpEarlyClientFrame`. Blood's loopback tests exercise corresponding HTTP/1.x wire behavior, not the Go TLS subtests.

On Linux x86-64 the optional native binding checked a loopback certificate and hostname, rejected untrusted and mismatched certificates, and exchanged two requests with a Go TLS origin that reported `HTTP/2.0` for each request.
