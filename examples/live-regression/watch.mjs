import { setTimeout as sleep } from 'node:timers/promises';
import { chromium } from 'playwright-core';
import { z } from 'zod';

export const targetName = z.string().regex(/^[a-zA-Z0-9_-]{1,48}$/);
const selector = z.string().min(1).max(500);
const startUrl = z.string().url().refine(value => {
  const u = new URL(value);
  const local = ['127.0.0.1', 'localhost', '[::1]'].includes(u.hostname);
  return !u.username && !u.password && (u.protocol === 'https:' || (local && u.protocol === 'http:'));
});

export const project = z.strictObject({
  url: startUrl,
  signedInPath: z.string().startsWith('/'),
  signedInSelector: selector,
  paceMs: z.number().int().min(650).max(3000).default(1300),
  targets: z.record(targetName, z.strictObject({
    label: z.string().trim().min(1).max(54),
    selector,
  })),
});

export class WatchError extends Error {}

function escape(text) {
  return text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
}

function banner(step, action, label, top) {
  const color = { Click: '#88e6ff', Pass: '#80ecc0', Fail: '#ffac9f' }[action] || '#ffda8e';
  return `<div aria-hidden="true" style="all:initial;position:fixed;${top ? 'top' : 'bottom'}:20px;left:50%;
    transform:translateX(-50%);display:flex;align-items:center;gap:12px;white-space:nowrap;pointer-events:none;
    border:1px solid #ffffff38;border-radius:14px;background:#10192bf7;box-shadow:0 5px 22px #09112045;
    font:600 15px/22px system-ui,sans-serif;color:white;padding:11px 18px;z-index:2147483647">
    <span style="font-size:12px;color:#c6d3e6">FreeHand</span>
    <span style="border-left:1px solid #50607b;padding-left:12px;font-variant-numeric:tabular-nums;
      color:${color}">${String(step).padStart(2, '0')} &nbsp; ${action}</span>
    <span>${escape(label)}</span></div>`;
}

/** Each instance serves one FreeHand session in one application directory. */
export class Watch {
  constructor(config) {
    this.config = project.parse(config);
    this.origin = new URL(config.url).origin;
  }

  async open() {
    if (this.browser?.isConnected()) throw new WatchError('A run is already open. Close it before starting another.');
    this.ready = false;
    this.step = 0;
    this.notice = undefined;
    try {
      this.browser = await chromium.launch({
        channel: 'chrome', headless: false, chromiumSandbox: true,
        args: ['--window-size=1240,730', '--window-position=30,8'],
      });
      this.page = await this.browser.newPage({ viewport: null, acceptDownloads: false });
      const page = this.page;
      await page.goto(this.config.url, { waitUntil: 'commit', timeout: 30000 });
      const deadline = Date.now() + 180000;
      while (!await this.signedIn(true)) {
        if (page.isClosed() || Date.now() >= deadline) throw new WatchError('Sign-in was closed or timed out.');
        await sleep(250);
      }
      await page.screencast.showActions({
        cursor: 'pointer', duration: this.config.paceMs,
        style: {
          title: 'display:none',
          highlight: 'outline:4px solid #ff5b22;outline-offset:3px;border-radius:8px;background:#ff84212b',
          point: 'width:22px;height:22px;border-radius:50%;background:#ff551c;'
            + 'box-shadow:0 0 0 5px #fff,0 0 0 10px #ff5b2266',
        },
      });
      this.ready = true;
      return 'READY · ' + Object.keys(this.config.targets).join(', ');
    } catch (error) {
      await this.close();
      if (error instanceof WatchError) throw error;
      throw new WatchError('Could not start the run. Check Chrome, display, URL and sign-in settings.');
    }
  }

  async signedIn(checkPath = false) {
    const page = this.page;
    if (!page || page.isClosed()) return false;
    const url = new URL(page.url());
    if (url.origin !== this.origin || (checkPath && url.pathname !== this.config.signedInPath)) return false;
    return page.locator('css=' + this.config.signedInSelector).isVisible();
  }

  async guard() {
    if (!this.ready || !await this.signedIn()) {
      this.ready = false;
      throw new WatchError('No active signed-in page. Close this run and use watch_open to start again.');
    }
  }

  async show(action, label, box) {
    const top = box && box.y + box.height > (await this.page.evaluate(() => innerHeight)) - 94;
    await this.notice?.dispose();
    this.notice = await this.page.screencast.showOverlay(banner(this.step, action, label, top));
  }

  async act({ target, count, text }) {
    await this.guard();
    if (!Object.hasOwn(this.config.targets, target)) throw new WatchError('Unknown project target.');
    const { label, selector } = this.config.targets[target];
    const items = this.page.locator('css=' + selector).filter({ visible: true });
    this.step++;
    if (count === undefined) {
      try {
        await items.scrollIntoViewIfNeeded({ timeout: 5000 });
        await this.show('Click', label, await items.boundingBox({ timeout: 2000 }));
        await this.guard();
        await items.click({ timeout: 10000 });
        await this.guard();
        return 'CLICKED ' + target;
      } catch (error) {
        if (error instanceof WatchError) throw error;
        throw new WatchError('Click incomplete or outcome unknown. Check the window before retrying.');
      }
    }

    const deadline = Date.now() + 5000;
    let actual;
    do {
      await this.guard();
      actual = await items.count();
      if (actual === count && (!text || await items.filter({ hasText: text }).count() === count)) {
        const box = actual ? await items.first().boundingBox({ timeout: 1500 }) : null;
        await this.show('Pass', label + ' · ' + actual, box);
        await sleep(this.config.paceMs * 0.65);
        return 'PASS ' + target + ' · ' + actual;
      }
      await sleep(150);
    } while (Date.now() < deadline);
    await this.show('Fail', label, null);
    throw new WatchError('FAIL ' + target + ' · expected ' + count + ', found ' + actual
      + (text ? ' (text check included)' : ''));
  }

  async close() {
    this.ready = false;
    await this.browser?.close();
    this.browser = undefined;
    this.page = undefined;
    return 'CLOSED';
  }
}
