// Offline UI flows: continuation, key isolation, polling recovery and real failures.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {webcrypto} from 'node:crypto';

const elements = {};
for (const id of ['imgBtn', 'imgRes', 'imgPrompt', 'imgSize', 'imgThread', 'vidBtn', 'vidRes', 'vidPrompt', 'vidDur', 'vidSize', 'vidThread']) {
  elements[id] = {value: id.endsWith('Thread') ? 'continue' : 'fixture', disabled: false};
}
elements.vidDur.value = '5';
const storage = new Map(), calls = [];
let fetchTask;
const context = vm.createContext({
  crypto: webcrypto, TextEncoder, Map, Date, console,
  FormData, File, URL,
  KEY: 'fixture-key', $: id => elements[id],
  localStorage: {getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v)},
  setTimeout: callback => { callback(); },
  esc: x => String(x), fmtBytes: n => String(n), toast: () => {}, loadMedia: () => {}, loadTasks: () => {},
  api: async (path, opts) => { calls.push({path, opts}); return fetchTask(path, opts); },
});
vm.runInContext(fs.readFileSync(new URL('../web/js/playground.js', import.meta.url), 'utf8'), context);
const evaluate = expression => vm.runInContext(expression, context);

let query = 0;
fetchTask = async (path, opts) => {
  if (opts) { assert.equal(JSON.parse(opts.body).previous_task_id, undefined); return {id: 'video-one', status: 'queued'}; }
  if (++query < 3) throw new Error('temporary connection error');
  return {id: 'video-one', status: 'completed', thread_id: 'thread-one', result: {url: '/fixture.mp4', bytes: 10}};
};
await evaluate('runVideo()');
assert.match(elements.vidRes.innerHTML, /生成成功/);
assert.match(elements.vidRes.innerHTML, /https:\/\/muse.ai\/thread\/thread-one/);
assert.equal(elements.vidBtn.disabled, false);
assert.equal(calls.filter(c => c.opts).length, 1, 'poll recovery must never resubmit');
assert.equal(query, 3);
assert.equal(storage.size, 1);
assert.ok([...storage.keys()].every(k => !k.includes('fixture-key')));

fetchTask = async (path, opts) => {
  if (opts) { assert.equal(JSON.parse(opts.body).previous_task_id, 'video-one'); return {id: 'image-two', status: 'queued'}; }
  return {id: 'image-two', status: 'completed', thread_id: 'thread-one', data: [{url: '/fixture.png', bytes: 10}]};
};
await evaluate('runImage()');
assert.match(elements.imgRes.innerHTML, /生成成功/);
assert.equal(JSON.parse(JSON.stringify(await evaluate("mediaThreadOptions('vidThread', KEY)"))).previous_task_id, 'image-two');

elements.vidThread.value = 'new';
assert.equal(Object.keys(await evaluate("mediaThreadOptions('vidThread', KEY)")).length, 0);
elements.vidThread.value = 'continue';
evaluate('lastMediaThreads.clear()');
assert.equal((await evaluate("mediaThreadOptions('vidThread', KEY)")).previous_task_id, 'image-two', 'refresh preserves last task');
evaluate("KEY = 'another-key'");
assert.equal(Object.keys(await evaluate("mediaThreadOptions('vidThread', KEY)")).length, 0, 'keys must have separate history');
evaluate("KEY = 'fixture-key'");

fetchTask = async (path, opts) => opts ? {id: 'bad-task', status: 'queued'} : {id: 'bad-task', status: 'failed', error: 'real failure'};
await evaluate('runVideo()');
assert.match(elements.vidRes.innerHTML, /生成失败/);
assert.equal(elements.vidBtn.disabled, false);
assert.equal((await evaluate("mediaThreadOptions('vidThread', KEY)")).previous_task_id, 'image-two', 'failed jobs must preserve last success');

fetchTask = async (path, opts) => {
  if (opts) return {id: 'still-running', status: 'queued'};
  throw new Error('network unavailable');
};
await evaluate('runVideo()');
assert.match(elements.vidRes.innerHTML, /状态查询中断/);
assert.doesNotMatch(elements.vidRes.innerHTML, /生成失败/);
assert.equal(elements.vidBtn.disabled, false);
assert.equal(evaluate("mediaThreadLink({thread_id: '../evil'})"), '');
for (const id of ['vidMode', 'vidSourceTask', 'vidRefUrls', 'vidRequestPreview', 'vidRefList']) elements[id] = {value:''};
elements.vidMode.value = 'image';
context.firstImage = new File(['first'], 'character.png', {type:'image/png'});
context.secondImage = new File(['second'], 'scene.png', {type:'image/png'});
evaluate("playReferences.vid = [{file:firstImage,preview:''},{file:secondImage,preview:''}]");
const multi = evaluate("videoRequestBody({prompt:'@Image1 walks into @Image2',duration:10})");
assert.ok(multi.body instanceof FormData);
assert.equal(multi.body.getAll('images').length, 2);
assert.equal(multi.body.getAll('images')[0].name, 'character.png');
assert.equal(multi.path, '/v1/videos');
elements.vidMode.value = 'text';
assert.throws(() => evaluate("videoRequestBody({prompt:'x'})"), /已添加素材/);
evaluate("playReferences.vid = []");
elements.vidMode.value = 'extend';
elements.vidSourceTask.value = 'video-one';
const extension = evaluate("videoRequestBody({prompt:'continue',duration:10})");
assert.equal(extension.path, '/v1/videos/extensions');
assert.deepEqual(JSON.parse(extension.body).video, {id:'video-one'});
assert.equal(JSON.parse(extension.body).video_mode, 'extend');
elements.vidSourceTask.value = '';
assert.throws(() => evaluate("videoRequestBody({prompt:'x'})"), /请先添加/);
console.log('PASS: UI continuation, refresh, key isolation, transient/persistent polling errors and failure handling');
console.log('PASS: multi-file request ordering, video mode validation and source-task extension');

// Responses for a different task cannot replace this submission's result.
elements.vidMode.value = 'text';
elements.vidSourceTask.value = '';
fetchTask = async (path, opts) => opts ? {id:'current-video',status:'queued'}
  : {id:'old-video',status:'completed',result:{url:'/old.mp4',bytes:10}};
await evaluate('runVideo()');
assert.match(elements.vidRes.innerHTML,/其他任务/);
assert.doesNotMatch(elements.vidRes.innerHTML,/生成成功|src="\/old.mp4"/);

// Editing the next prompt during submission cannot change the sent parameters
// or the prompt displayed alongside the current result; repeat calls do not POST.
elements.imgPrompt.value = '广州宣传海报';
elements.imgSize.value = '9:16';
let submitted, release;
const didSubmit = new Promise(resolve => {submitted=resolve;});
fetchTask = async (path, opts) => {
  if (opts) {
    assert.equal(JSON.parse(opts.body).prompt,'广州宣传海报');
    assert.equal(JSON.parse(opts.body).size,'9:16');
    submitted();
    return new Promise(resolve => {release=resolve;});
  }
  throw new Error('completed submission should not poll');
};
const firstRun = evaluate('runImage()');
await didSubmit;
const submittedCount = calls.filter(c=>c.opts).length;
elements.imgPrompt.value = '准备下一张舞者图片';
elements.imgSize.value = '16:9';
await evaluate('runImage()');
assert.equal(calls.filter(c=>c.opts).length,submittedCount);
release({id:'poster-current',status:'completed',prompt:'广州宣传海报',data:[{url:'/poster.png',bytes:20}]});
await firstRun;
assert.match(elements.imgRes.innerHTML,/本次提交：广州宣传海报/);
assert.match(elements.imgRes.innerHTML,/poster-current|src="\/poster.png"/);
assert.doesNotMatch(elements.imgRes.innerHTML,/准备下一张舞者图片/);

fetchTask = async () => ({id:'image-missing',status:'completed',data:[]});
await evaluate('runImage()');
assert.match(elements.imgRes.innerHTML,/没有返回图片地址/);
assert.doesNotMatch(elements.imgRes.innerHTML,/生成成功/);
fetchTask = async () => ({id:'prompt-mismatch',status:'completed',prompt:'旧的提示词',data:[{url:'/old.png',bytes:10}]});
await evaluate('runImage()');
assert.match(elements.imgRes.innerHTML,/提示词与本次提交不一致/);
assert.doesNotMatch(elements.imgRes.innerHTML,/生成成功|src="\/old.png"/);

let gotPoll, releasePoll;
const polling = new Promise(resolve=>{gotPoll=resolve;});
fetchTask = async (path,opts) => {
  if (opts) return {id:'key-changed',status:'queued'};
  gotPoll();return new Promise(resolve=>{releasePoll=resolve;});
};
const lateRun = evaluate('runImage()');
await polling;
evaluate("KEY='new-key'");
releasePoll({id:'key-changed',status:'completed',data:[{url:'/stale.png',bytes:10}]});
await lateRun;
assert.match(elements.imgRes.innerHTML,/状态查询中断/);
assert.doesNotMatch(elements.imgRes.innerHTML,/生成成功|src="\/stale.png"/);
evaluate("KEY='fixture-key'");
console.log('PASS: task ID validation, immutable submission, duplicate submission guard, missing media, prompt mismatch and late key responses');

// A one-hour queue budget must not stop UI monitoring after the old 30-minute cap.
let clock = 0, polls = 0;
context.Date = class extends Date { static now(){return clock;} };
context.setTimeout = callback => {clock += 31*60*1000; callback();};
fetchTask = async () => {polls++;return {id:'long-task',status:'completed'};};
context.pendingTask = {id:'long-task',status:'queued',queue_timeout:3600,generation_timeout:1800};
context.pendingBox = {};
await evaluate("pollMediaTask('/v1/videos/',pendingTask,pendingBox,0,KEY)");
assert.equal(polls,1,'Configured task budget must keep polling beyond 30 minutes');
