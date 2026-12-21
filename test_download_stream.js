const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const script = fs.readFileSync('static/script.js', 'utf8');

function browser(fetch) {
    const saves = [];
    const page = vm.createContext({
        document: { addEventListener() {} }, fetch, Blob, URL, AbortController,
        setTimeout: (fn, ms) => setTimeout(fn, Math.min(25, ms)), clearTimeout,
        setInterval, clearInterval, Date, console
    });
    vm.runInContext(script, page);
    for (const name of ['setDownloadingState', 'clearError', 'showEnvAlert',
        'reportWebDownload', 'updateJobProgress', 'updateDownloadBtnText']) {
        page[name] = () => {};
    }
    page.startBrowserDownload = url => saves.push(url);
    page.sleep = async () => {};
    return { page, saves };
}

test('XHS aborts a stalled body and hands off only once to the proxy', { timeout: 1000 }, async () => {
    let aborted = false;
    const { page, saves } = browser(async (_, { signal }) => new Response(new ReadableStream({
        start(controller) {
            controller.enqueue(new Uint8Array([1]));
            signal?.addEventListener('abort', () => {
                aborted = true;
                controller.error(new Error('aborted'));
            });
        }
    })));
    await page.startXiaohongshuCdnDownload('https://test.xhscdn.com/a', 'a.mp4');
    assert.equal(aborted, true);
    assert.equal(saves.length, 1);
    assert.match(saves[0], /^\/proxy-download\?/);
});

function partial(body, range) {
    return new Response(body, { status: 206, headers: { 'Content-Range': 'bytes ' + range, ETag: '"video"' } });
}

test('resumes a truncated response at the first missing byte', async () => {
    const requests = [];
    const { page } = browser(async (_, { headers }) => {
        requests.push(headers);
        return requests.length === 1 ? partial('abc', '0-5/6') : partial('def', '3-5/6');
    });
    const file = await page.fetchResumableFile('/file', 6);
    assert.equal(await file.text(), 'abcdef');
    assert.equal(requests[0].Range, 'bytes=0-');
    assert.equal(requests[1].Range, 'bytes=3-');
    assert.equal(requests[1]['X-Download-Range'], 'bytes=3-');
    assert.equal(requests[1]['X-Download-If-Range'], '"video"');
    assert.equal(requests[1]['If-Range'], '"video"');
});

test('a full 200 restart discards the old prefix', async () => {
    const queue = [partial('abc', '0-5/6'), new Response('abcdef')];
    const { page } = browser(async () => queue.shift());
    assert.equal(await (await page.fetchResumableFile('/file', 6)).text(), 'abcdef');
});

test('misaligned ranges cannot be spliced into a download', async () => {
    let attempts = 0;
    const { page } = browser(async () => ++attempts === 1 ? partial('abc', '0-5/6') : partial('cde', '2-4/6'));
    await assert.rejects(page.fetchResumableFile('/file', 6));
    assert.ok(attempts <= 4);
});

test('XHS trickle cannot keep a stalled transfer alive', async () => {
    let checkSpeed;
    const { page, saves } = browser(async (_, { signal }) => new Response(new ReadableStream({
        start(controller) {
            controller.enqueue(new Uint8Array([1]));
            signal.addEventListener('abort', () => controller.error(new Error('aborted')));
        }
    })));
    page.setInterval = (check, ms) => {
        assert.equal(ms, 8000);
        checkSpeed = check;
    };
    const download = page.startXiaohongshuCdnDownload('https://test.xhscdn.com/a', 'test.mp4');
    await new Promise(resolve => setImmediate(resolve));
    checkSpeed();
    await download;
    assert.equal(saves.length, 1);
    assert.match(saves[0], /^\/proxy-download\?/);
});

test('XHS saves a complete direct response without proxying', async () => {
    const { page, saves } = browser(async () => new Response('video', { headers: { 'Content-Length': '5' } }));
    await page.startXiaohongshuCdnDownload('https://test.xhscdn.com/a', 'test.mp4');
    assert.equal(saves.length, 1);
    assert.match(saves[0], /^blob:/);
});

test('large job uses native download and remains available for browser resume', async () => {
    const { page, saves } = browser(async () => assert.fail('must not fetch or delete'));
    await page.downloadWithResume('/file', 'test.mp4', 200 * 1024 * 1024);
    assert.deepEqual(saves, ['/file?resume=1']);
});

test('YouTube only acknowledges after the complete file is saved', async () => {
    const events = [];
    const { page } = browser(async (url, options) => {
        events.push(options.method || options.headers.Range);
        return events.length === 1 ? partial('abc', '0-5/6') : partial('def', '3-5/6');
    });
    page.startBrowserDownload = () => events.push('save');
    await page.downloadWithResume('/file', 'test.mp4', 6);
    assert.deepEqual(events, ['bytes=0-', 'bytes=3-', 'save', 'DELETE']);
});
