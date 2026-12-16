import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:http";
import { EnvHttpProxyAgent, request } from "undici";

// The local source simulates the dynamic /itunnel HTTP hop. The fake relay
// records external CONNECT targets and never opens an external connection.
const local = createServer((req, res) => {
    assert.equal(req.url, "/itunnel");
    res.end("fixture-media");
});
const targets = [];
const relay = createServer();
relay.on("connect", (req, socket) => {
    targets.push(req.url);
    socket.end("HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n");
});
const dispatcher = new EnvHttpProxyAgent();
try {
    await Promise.all([
        once(local.listen(0, "127.0.0.1"), "listening"),
        once(relay.listen(9001, "127.0.0.1"), "listening"),
    ]);
    const result = await request(`http://127.0.0.1:${local.address().port}/itunnel`, {
        dispatcher,
        signal: AbortSignal.timeout(2000),
    });
    assert.equal(result.statusCode, 200);
    assert.equal(await result.body.text(), "fixture-media");
    assert.deepEqual(targets, []);
    // This reserved domain is never resolved. The relay rejects its CONNECT.
    await assert.rejects(request("https://outside.invalid/", {
        dispatcher,
        signal: AbortSignal.timeout(2000),
    }));
    assert.deepEqual(targets, ["outside.invalid:443"]);
    console.log("cobalt-loopback-and-proxy-ok");
} finally {
    await dispatcher.destroy();
    local.close();
    relay.close();
}
