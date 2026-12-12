"""测试 HTML 注入器与同源 AppDB SDK 双模式（Node 实测）。"""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

from app.html_injector import prepare_deployed_html, prepare_preview_html

SDK_PATH = Path(__file__).resolve().parent.parent / "static" / "apphub-db.js"


class TestSDKAndInjector(unittest.TestCase):
    def test_html_injector_deployed_and_preview(self):
        raw = "<!DOCTYPE html><html><head><title>T</title></head><body>Hi</body></html>"
        dep = prepare_deployed_html(raw, "my-books")
        self.assertIn('<meta name="apphub-project" content="my-books">', dep)
        self.assertNotIn("apphub-preview", dep)

        prev = prepare_preview_html(raw, "my-books", "https://ai.shoc.zin7.de")
        self.assertIn('<base href="https://ai.shoc.zin7.de/">', prev)
        self.assertIn('<meta name="apphub-preview" content="1">', prev)
        self.assertIn("makeMemStorage", prev)

    def test_appdb_sdk_dual_mode_in_node(self):
        # 1) 验证 SDK 自身通过 node --check
        chk = subprocess.run(["node", "--check", str(SDK_PATH)], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stderr)

        # 2) 在 Node 中实测直连 fetch 模式 + 预览 postMessage 代理模式
        js_harness = f"""
const fs = require('fs');
const vm = require('vm');
const sdkCode = fs.readFileSync({json.dumps(str(SDK_PATH))}, 'utf8');

async function testDirect() {{
  let called = null;
  const ctx = {{
    setTimeout,
    clearTimeout,
    origin: 'https://ai.shoc.zin7.de',
    location: {{ protocol: 'https:' }},
    document: {{
      querySelector: (sel) => sel.includes('apphub-project') ? {{ getAttribute: () => 'my-books' }} : null
    }},
    fetch: async (url, opts) => {{
      called = {{ url, method: opts.method, body: JSON.parse(opts.body) }};
      return {{ ok: true, status: 200, json: async () => ({{ items: [{{ id: '1' }}] }}) }};
    }}
  }};
  ctx.window = ctx;
  vm.runInNewContext(sdkCode, ctx);
  const res = await ctx.AppDB.list('books', {{ page: 1, perPage: 10 }});
  if (called.url !== '/api/db/my-books/books/query' || res.items.length !== 1) {{
    throw new Error('Direct mode failed');
  }}
}}

async function testPreviewProxy() {{
  let msgHandler = null;
  let posted = null;
  const ctx = {{
    setTimeout,
    clearTimeout,
    origin: 'null',
    location: {{ protocol: 'about:' }},
    document: {{
      querySelector: (sel) => {{
        if (sel.includes('apphub-project')) return {{ getAttribute: () => 'my-books' }};
        if (sel.includes('apphub-preview')) return {{ getAttribute: () => '1' }};
        return null;
      }}
    }},
    addEventListener: (ev, fn) => {{ if (ev === 'message') msgHandler = fn; }},
    parent: {{
      postMessage: (msg) => {{
        posted = msg;
        setTimeout(() => msgHandler({{ data: {{ type: 'apphub-db-response', reqId: msg.reqId, ok: true, data: {{ id: 'new123' }} }} }}), 5);
      }}
    }}
  }};
  ctx.window = ctx;
  vm.runInNewContext(sdkCode, ctx);
  const res = await ctx.AppDB.create('books', {{ title: 'Test' }});
  if (posted.action !== 'create' || posted.table !== 'books' || res.id !== 'new123') {{
    throw new Error('Preview proxy mode failed');
  }}
}}

Promise.all([testDirect(), testPreviewProxy()]).then(() => console.log('SDK_OK'));
"""
        proc = subprocess.run(["node", "-e", js_harness], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SDK_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
