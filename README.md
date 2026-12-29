# blood-proxy

Experimental Blood forward proxy library, inspired by [elazarl/goproxy](https://github.com/elazarl/goproxy). Not production ready. No embedded keys or trust roots. CONNECT relays opaque bytes by default; it does not decrypt TLS.

## Run the example

Use Blood 0.0.26 and Clang 18 (tested on Linux x86-64). From this workspace:

```sh
blood check
blood test
blood lint
blood build example.main -o /tmp/blood-proxy
python3 tests/integration.py /tmp/blood-proxy
/tmp/blood-proxy
```

The example binds `127.0.0.1:8899`, adds request and response headers, synthesizes a 403 for `/blocked`, and only permits CONNECT to `127.0.0.1`. Try `curl -i -x http://127.0.0.1:8899 http://example.org/blocked` with proxy bypass disabled. Only run on a trusted machine: HTTP can access arbitrary destinations, including private networks.

## Embed

See [example/main.blood](example/main.blood) for a separate consumer. Add `proxy/` as a workspace member and use the dependency from [example/package.blood](example/package.blood). Provide a `proxy.Hooks` layer and `proxy.Direct` (or your own `proxy.Transport`). Call `proxy.handle(client, session_id)` on a borrowed connected socket, then close it. The caller owns listener, scheduling and session IDs.

* `request` edits a plain HTTP request or returns a synthetic response to skip transport. `response` can edit either type of reply, including its binary body. `Context.user_data` carries application state between callbacks.
* `connect` runs before DNS or dialing. Accept, redirect, reject, or take control via a custom transport's `hijack` (including any early bytes). Only select hijack if your transport implements it.
* `complete` sees outcome, elapsed nanoseconds and payload bytes, excluding headers. HTTP counts the request body on round-trip success and the response body delivered to the client; CONNECT counts successfully relayed bytes in each direction.

Use `on_request`, `on_response` and `on_connect` inside the respective hooks for ordered rule lists. See [executable examples](proxy/filters_tests.blood) and the [parity tracker](PARITY.md). Conditions within one rule are ANDed. Use ordinary Blood expressions for negation and OR. Stored handlers are non-capturing functions; use a layer for state or capabilities.

One transaction per connection, blocking I/O, serial example. Plain HTTP requires absolute-form `http://` URLs; use DNS names, IPv4 or bracketed IPv6. Limited header syntax and UTF-8, buffered bodies up to 8 MiB, no pipelining or upgrades. Supports `100-continue` and converts chunked bodies to Content-Length (9 MiB wire limit; trailers unsupported). CONNECT requires an explicit port and has a 60-second read-idle limit. No authentication, HTTP read/write deadlines, DNS pinning or slow-client protection. Hooks and transports are trusted code: validate rewrites and do not interpolate untrusted text into headers.
