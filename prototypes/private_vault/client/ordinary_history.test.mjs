import { test } from "node:test";
import assert from "node:assert/strict";
import { historyPage, historySigner } from "./ordinary_history.mjs";

test("ordinary cache requires consent and authenticates cached data against each Vault record", async t => {
  const sign = await historySigner("test", {owner_id:1,vault_id:"scope",key_epoch:1});
  const option = {consent:"bad", ticket:"page", key:"06".repeat(32)};
  const signal = new AbortController().signal;
  assert.equal(await historyPage(option, sign, {}, signal), undefined);
  option.consent = await sign("allow-server-to-read-ordinary-history");
  const row = {ref:{record_id:"row"}, ciphertext:"ciphertext"};
  const capture = {payload:{ephemeral:false, protected:false, temporary_kind:null, body:"private text", media:[]}};
  const cache = await historyPage(option, sign, {}, signal);
  let request;
  t.mock.method(globalThis,"fetch", async (_, init) => {
    request = JSON.parse(init.body);
    return Response.json({ok:true});
  });
  for (const flags of [{ephemeral:true}, {protected:true}, {temporary_kind:"view_once"}, {protected:null}]) {
    await cache.add(row, {payload:{...capture.payload,...flags}});
    cache.send();
    assert.equal(request, undefined);
  }
  await cache.add(row, capture);
  cache.send();
  assert.ok(!JSON.stringify(request).includes(capture.payload.body));
  option.hits = request.rows;
  const warm = await historyPage(option,sign,{},signal);
  assert.deepEqual(await warm.read(row),capture);
  assert.equal(await warm.read({...row,ciphertext:"modified"}),undefined);
  option.hits.row = "broken";
  assert.equal(await warm.read(row),undefined);
});
