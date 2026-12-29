# Inbound HTTP/2 adapter

This optional Linux adapter accepts **explicit connections to the proxy itself**. The application provides a certificate and private key for its own endpoint. OpenSSL negotiates TLS 1.2+ and ALPN `h2`; nghttp2 handles framing, HPACK, stream lifecycle and flow control; libevent drives sockets. There is no certificate generation, client trust installation, or TLS termination inside CONNECT.

`proxy_h2.serve(client, config)` borrows one accepted TCP socket, changes it to nonblocking mode, and runs until disconnect or timeout. Close the socket afterwards. See [the example](../h2_example/main.blood) and [its explicit FFI grant](../h2_example/package.blood). The example listens only on loopback, prints its selected port, and serves one client connection at a time. One connection supports up to 32 concurrent streams.

Each stream connects to an **application-selected loopback Blood HTTP proxy**. It never dials the client-selected origin directly. Plain `:scheme http` requests run through the normal request and response hooks. Standard CONNECT is authorized by the backend before dialing. Its bidirectional DATA stream remains opaque. `RST_STREAM` closes that stream's backend connection without closing the other streams.

### Peer identity and filtering

`proxy_h2.serve` checks `Config.admit` once on the accepted TCP socket, **before TLS, HTTP/2 or any backend connection**. It uses `getpeername`, not request headers. The default accepts only `127.0.0.1` and `::1`; a supplied predicate replaces that default. For example, `admit: .Some({ peer => peer == "127.0.0.1" })`. IPv4-mapped IPv6 peers become dotted IPv4. IPv6 addresses include the numeric scope ID when present. A denied or unknown peer fails with `std.sys.IoError` of kind `.Denied`. Close that socket and continue accepting, as in the example. Call `proxy_h2.peer_ip(client)` directly if the embedding application needs to inspect the kernel peer.

**Never use a backend loopback match as proof that the original client is local.** `ctx.source_ip` and `src_ip_is` see the adapter’s loopback socket, not the HTTP/2 peer. Keep a dedicated restricted backend with the same destination policy for all admitted clients. The adapter strips `Forwarded`, `X-Forwarded-For` and `X-Real-IP` from headers and trailers and does not inject a replacement. If another proxy connects to the adapter, only its socket address is visible; this is not end-user authentication. All streams on one accepted socket share the admission decision.

### Framing

Plain requests use one HTTP/1.1 backend transaction per stream. The adapter buffers ordinary uploads (8 MiB combined queue cap), converts trailing request HEADERS to chunked request trailers, and translates chunked responses to DATA and trailing HEADERS, including late fields. The backend must use the Blood proxy’s framing; this is not a general-purpose HTTP/1 parser. CONNECT uses a separate opaque path. Only standard CONNECT and TLS with ALPN `h2` are accepted, not extended CONNECT or h2c. There is a 60-second idle timeout. This is not a hardened public gateway.

## Try it

Blood 0.0.26, Clang, OpenSSL, libevent and nghttp2 development headers are required. On Ubuntu install `libssl-dev libevent-dev libnghttp2-dev python3-h2`. From the workspace root:

```sh
blood pkg fetch
blood build example.main -o /tmp/blood-proxy
blood build h2_example.main -o /tmp/blood-h2
/usr/bin/python3 tests/inbound_h2.py /tmp/blood-proxy /tmp/blood-h2
```

The suite creates a temporary certificate and trusts it only in the local test client. To use your own proxy certificate, run the Blood example on port 8899 and, in a second terminal, `/tmp/blood-h2 /path/to/chain.pem /path/to/key.pem 8899`. Configure the client to verify that endpoint's hostname and certificate.
