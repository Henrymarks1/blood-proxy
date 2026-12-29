# Inbound HTTP/2 adapter

This optional Linux adapter accepts **explicit connections to the proxy itself**. The application provides a certificate and private key for its own endpoint. OpenSSL negotiates TLS 1.2+ and ALPN `h2`; nghttp2 handles framing, HPACK, stream lifecycle and flow control; libevent drives sockets. There is no certificate generation, client trust installation, or TLS termination inside CONNECT.

`proxy_h2.serve(client, config)` borrows one accepted TCP socket, changes it to nonblocking mode, and runs until disconnect or timeout. Close the socket afterwards. See [the example](../h2_example/main.blood) and [its explicit FFI grant](../h2_example/package.blood). The example listens only on loopback, prints its selected port, and serves one client connection at a time. One connection supports up to 32 concurrent streams.

Each stream connects to an **application-selected loopback Blood HTTP proxy**. It never dials the client-selected origin directly. Plain `:scheme http` requests run through the normal request and response hooks. Standard CONNECT is authorized by the backend before dialing. Its bidirectional DATA stream remains opaque. `RST_STREAM` closes that stream's backend connection without closing the other streams.

### Peer identity and filtering

**Never use a backend loopback match as proof that the original client is local.** `ctx.source_ip` and `src_ip_is` see the adapter’s loopback socket, not the HTTP/2 peer. Apply network access checks on the accepted client socket **before** `proxy_h2.serve`, and keep a dedicated restricted backend with the same destination policy for all adapter clients. Neither `Forwarded` nor `X-Forwarded-For` is an authenticated identity. The adapter does not inject an original-IP header. The demo's `/health` callback is for direct origin-form requests, not a client authentication example.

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
