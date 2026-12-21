import { readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js';
import { z } from 'zod';
import { Watch, WatchError, targetName } from './watch.mjs';

const server = new McpServer({ name: 'live-regression', version: '0.1.0' });
const transport = new StdioServerTransport();
const configPath = resolve(process.env.WATCH_ROOT || '.', '.agents/skills/regression/watch.json');
let watch;

function tool(name, description, inputSchema, invoke) {
  server.registerTool(name, { description, inputSchema }, async args => {
    try {
      if (name !== 'watch_open' && name !== 'watch_close' && !watch) throw new WatchError('Run watch_open first.');
      return { content: [{ type: 'text', text: await invoke(args) }] };
    } catch (error) {
      const text = error instanceof WatchError ? error.message : 'Browser operation failed. Check the application.';
      return { isError: true, content: [{ type: 'text', text }] };
    }
  });
}

tool('watch_open', 'Open the configured app. The user signs in directly in Chrome. Wait for READY.', {}, async () => {
  if (!watch) {
    try {
      watch = new Watch(JSON.parse(await readFile(configPath, 'utf8')));
    } catch {
      throw new WatchError('Check .agents/skills/regression/watch.json in the opened application folder.');
    }
  }
  return watch.open();
});
tool('watch_click', 'Show the pointer and click one visible target by its project name.',
  { target: targetName }, args => watch.act(args));
tool('watch_check', 'Check visible count and optional text on each match. The page content stays in Chrome.', {
  target: targetName, count: z.number().int().min(0), text: z.string().trim().min(1).optional(),
}, args => {
  if (args.count === 0 && args.text) throw new WatchError('A text check requires at least one match.');
  return watch.act(args);
});
tool('watch_close', 'Close the browser and discard this run.', {}, async () => {
  await watch?.close();
  watch = undefined;
  return 'CLOSED';
});

server.server.onclose = () => watch?.close();
await server.connect(transport);
