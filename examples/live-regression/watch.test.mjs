import assert from 'node:assert/strict';
import { once } from 'node:events';
import { createServer } from 'node:http';
import { test } from 'node:test';
import { setTimeout as sleep } from 'node:timers/promises';
import { Watch, project } from './watch.mjs';

const fixture = `<!doctype html><style>
  button { position: absolute; top: 150px; width: 160px; height: 50px; left: 140px; }
  #second { left: 640px; }
  </style><button id="login">Demo sign-in</button>
  <main hidden><button id="first">Filter</button><button id="second">Reset</button><p>All</p></main>
  <script>
    const result = document.querySelector('p');
    login.onclick = () => {
      login.hidden = true;
      document.querySelector('main').hidden = false;
      history.pushState({}, '', '/workspace');
    };
    first.onclick = () => result.textContent = 'Filtered';
    second.onclick = () => result.textContent = 'All';
  </script>`;

const config = {
  url: 'https://dev.example.org/', signedInPath: '/workspace', signedInSelector: 'main', paceMs: 1500,
  targets: {
    first: { label: 'Filter', selector: '#first' }, second: { label: 'Reset', selector: '#second' },
    result: { label: 'Selection', selector: 'p' },
  },
};

test('project settings reject credentials, external HTTP, empty markers and unreadable pacing', () => {
  for (const change of [{ url: 'https://a:b@example.org' }, { url: 'http://example.org' },
    { signedInSelector: '' }, { paceMs: 1 }])
    assert.equal(project.safeParse({ ...config, ...change }).success, false);
});

// Read pixels from the rendered page during the click, rather than asserting the requested Playwright options.
async function decorations(page) {
  const data = (await page.screenshot({ scale: 'css' })).toString('base64');
  return page.evaluate(async encoded => {
    const image = new Image();
    image.src = 'data:image/png;base64,' + encoded;
    await image.decode();
    const ctx = new OffscreenCanvas(image.width, image.height).getContext('2d');
    ctx.drawImage(image, 0, 0);
    function orange(x, y, width, height) {
      const rgba = ctx.getImageData(x, y, width, height).data;
      let n = 0;
      for (let i = 0; i < rgba.length; i += 4) {
        if (rgba[i] > 230 && rgba[i] - rgba[i + 1] > 35 && rgba[i + 1] > rgba[i + 2]) ++n;
      }
      return n;
    }
    return [140, 640].map(x => ({
      border: orange(x, 139, 160, 12),
      point: orange(x + 60, 155, 40, 40),
    }));
  }, data);
}

test('visible Chrome waits for a person, marks each click before dispatch and stops on logout', async t => {
  const app = createServer((_, res) => res.writeHead(200, { 'Content-Type': 'text/html' }).end(fixture));
  app.listen(0, '127.0.0.1');
  await once(app, 'listening');
  t.after(() => app.close());
  const watch = new Watch({ ...config, url: 'http://127.0.0.1:' + app.address().port });
  t.after(() => watch.close());
  const opening = watch.open();
  while (!watch.page) await Promise.race([opening, sleep(50)]);
  const page = watch.page;
  await page.locator('#login').waitFor();
  await assert.rejects(watch.act({ target: 'first' }), /signed-in/);
  await page.locator('#login').click();
  assert.match(await opening, /^READY/);
  await assert.rejects(watch.act({ target: 'missing' }), /Unknown/);
  for (const [index, target] of ['first', 'second'].entries()) {
    const clicking = watch.act({ target });
    await sleep(530);
    const marks = await decorations(page);
    assert.equal(await page.locator('p').innerText(), index ? 'Filtered' : 'All');
    assert.ok(marks[index].border > 200 && marks[index].point > 80, JSON.stringify(marks));
    assert.equal(marks[1 - index].border, 0);
    assert.equal(await clicking, 'CLICKED ' + target);
    const text = index ? 'All' : 'Filtered';
    assert.match(await watch.act({ target: 'result', count: 1, text }), /^PASS/);
  }
  await assert.rejects(watch.act({ target: 'result', count: 2 }), /expected 2, found 1/);
  await page.reload();
  await assert.rejects(watch.act({ target: 'first' }), /signed-in/);
  await watch.close();
  assert.ok(page.isClosed());
});
