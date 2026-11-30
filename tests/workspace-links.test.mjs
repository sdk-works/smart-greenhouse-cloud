import test from 'node:test';
import assert from 'node:assert/strict';
import {readContext,workspaceLink,safeReturnPath} from '../frontend/src/services/workspaceLinks.mjs';
test('selectors survive round trip; tokens and payload are discarded',()=>{
 const href=workspaceLink('https://ai.jyaigreenhouse.com/?token=bad#secret','ai',{greenhouse_id:'GH-1',metric:'temperature',token:'secret',readings:'fake'});
 const u=new URL(href);assert.equal(u.searchParams.get('token'),null);assert.equal(u.hash,'');assert.deepEqual(readContext(u.search),{greenhouse_id:'GH-1',metric:'temperature'});
 assert.equal(new URL(workspaceLink('https://iot.jyaigreenhouse.com','greenhouse',readContext(u.search))).pathname,'/greenhouses/GH-1');
});
test('reject malicious IDs and arbitrary metrics',()=>{
 for(const id of ['../users','https://evil.test','<script>','a/b',''])assert.equal(readContext('?greenhouse_id='+encodeURIComponent(id)),null);
 assert.deepEqual(readContext('?greenhouse_id=GH-1&metric=token'),{greenhouse_id:'GH-1'});
});
test('time ranges remain bounded and valid',()=>{
 assert.ok(readContext('?greenhouse_id=GH-1&from=2026-11-28T00:00:00Z&to=2026-11-29T00:00:00Z').from);
 assert.equal(readContext('?greenhouse_id=GH-1&from=2020-01-01&to=2026-01-01').from,undefined);
});
test('no open redirects or credentials in login return',()=>{
 for(const u of ['//evil.test','https://evil.test','/login','/greenhouses/GH-1/../../bad'])assert.equal(safeReturnPath(u),'/dashboard');
 assert.equal(safeReturnPath('/greenhouses/GH-1?token=secret&metric=temperature&greenhouse_id=GH-1'),'/greenhouses/GH-1?greenhouse_id=GH-1&metric=temperature');
});
test('workspace URLs are HTTPS or local development only',()=>{
 assert.throws(()=>workspaceLink('javascript:alert(1)','ai'));
 assert.throws(()=>workspaceLink('http://external.test','ai'));
 assert.ok(workspaceLink('http://127.0.0.1:8765','ai'));
});
