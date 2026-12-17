import assert from "node:assert/strict";

const { guardInstagramFetch, resolveInstagramShare } = await import(process.argv[2] ?? "./src/processing/services/instagram-share.js");
const dispatcher = {};
const fixtures = [
    [429, {"Retry-After": "180"}, {error: "fetch.rate", retryAfter: "180"}],
    [429, {}, {error: "fetch.rate", retryAfter: undefined}],
    [302, {Location: "/reel/Abc_123/?tracking=x"}, {postId: "Abc_123"}],
    [301, {Location: "https://m.instagram.com/p/Abc-123"}, {postId: "Abc-123"}],
    [302, {Location: "https://instagram.com.example/p/Abc_123/"}, {error: "link.unsupported"}],
    [302, {Location: "/share/SecondAlias/"}, {error: "link.unsupported"}],
    [302, {Location: "/share/reel/SecondAlias/"}, {error: "link.unsupported"}],
    [302, {Location: "/stories/example/123/"}, {error: "link.unsupported"}],
    [302, {Location: "/accounts/login/?next=/reel/Abc_123/"}, {error: "link.login_required"}],
    [302, {Location: "https://www.instagram.com/accounts/login"}, {error: "link.login_required"}],
    [302, {Location: "https://example.test/accounts/login/"}, {error: "link.unsupported"}],
    [302, {Location: "/accounts/signup/"}, {error: "link.unsupported"}],
    [429, {Location: "/accounts/login/", "Retry-After": "75"}, {error: "fetch.rate", retryAfter: "75"}],
    [302, {Location: "https://login@www.instagram.com/p/Abc_123/"}, {error: "link.unsupported"}],
    [403, {}, {error: "link.unsupported"}],
];
for (const [status, headers, expected] of fixtures) {
    let calls = 0;
    const fakeFetch = async (url, options) => {
        calls++;
        assert.equal(url, "https://www.instagram.com/share/Fixture/");
        assert.equal(options.dispatcher, dispatcher);
        assert.equal(options.redirect, "manual");
        assert.equal(options.method, "GET");
        return new Response("", {status, headers});
    };
    assert.deepEqual(await resolveInstagramShare("Fixture", dispatcher, fakeFetch), expected);
    assert.equal(calls, 1);
}
assert.deepEqual(
    await resolveInstagramShare("../outside", dispatcher, async () => assert.fail("invalid token was sent")),
    {error: "link.unsupported"},
);
let metadataCalls = 0;
const metadata = guardInstagramFetch(async () => {
    metadataCalls++;
    return metadataCalls === 1 ? new Response("", {status: 404}) :
        new Response("", {status: 429, headers: {"Retry-After": "91"}});
});
assert.equal((await metadata.fetch()).status, 404);
await assert.rejects(() => metadata.fetch(), /rate limit/);
await assert.rejects(() => metadata.fetch(), /rate limit/);
assert.deepEqual(metadata.rateLimit, {error: "fetch.rate", retryAfter: "91"});
assert.equal(metadataCalls, 2);
console.log("cobalt-instagram-share-ok");
