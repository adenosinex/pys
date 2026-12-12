"""测试第 11 节六步验证层（截断/HTML5/CSS/JS module/外链/AppDB 精确核对/冒烟 try-finally）。"""

from __future__ import annotations

import unittest

from app.validator import run_data_smoke_test, validate_generated_page


class TestValidator(unittest.TestCase):
    def test_truncation_detected_first(self):
        r1 = validate_generated_page("<html><body>halfway", tier="html")
        self.assertFalse(r1.ok)
        self.assertTrue(r1.truncated)

        r2 = validate_generated_page(
            "<!DOCTYPE html><html><body>ok</body></html>",
            tier="html",
            finish_reason="MAX_TOKENS",
        )
        self.assertFalse(r2.ok)
        self.assertTrue(r2.truncated)

    def test_void_elements_and_module_script_and_local_vendor_pass(self):
        html_doc = """<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8">
  <link rel="stylesheet" href="/static/vendor/pico.min.css">
  <style>body { color: #222; }</style>
</head>
<body>
  <input type="text" placeholder="name"><br><hr>
  <script src="/static/vendor/chart.umd.min.js"></script>
  <script type="module">
    const items = [1, 2, 3];
    export const total = items.reduce((a, b) => a + b, 0);
  </script>
</body>
</html>"""
        rep = validate_generated_page(html_doc, tier="html")
        self.assertTrue(rep.ok, rep.errors)

    def test_blocks_external_links_css_error_and_js_syntax_error(self):
        bad_html = """<!DOCTYPE html>
<html>
<head>
  <link rel="stylesheet" href="https://cdn.example.com/a.css">
  <style>@import url('https://fonts.example.com/x.css'); body { color: "unclosed; }</style>
</head>
<body>
  <script>function broken( { return 1; }</script>
</body>
</html>"""
        rep = validate_generated_page(bad_html, tier="html")
        self.assertFalse(rep.ok)
        joined = "\n".join(rep.errors)
        self.assertIn("外部链接", joined)
        self.assertIn("JS 语法错误", joined)
        self.assertIn("CSS", joined)

    def test_appdb_precise_check_no_false_positive_on_ui_vars(self):
        schema = {
            "tables": [
                {"name": "tasks", "fields": [{"name": "title", "type": "text", "required": True}]}
            ]
        }
        good_app = """<!DOCTYPE html>
<html><head><script src="/static/apphub-db.js"></script></head>
<body>
<script>
  const modalOpen = false;
  const unknownUiField = "not a db column";
  async function init() {
    await AppDB.list('tasks', { filter: [{ field: 'title', op: 'like', value: 'a' }], sort: [{ field: 'created', dir: 'DESC' }] });
  }
</script>
</body></html>"""
        rep = validate_generated_page(good_app, tier="app", schema=schema)
        self.assertTrue(rep.ok, rep.errors)

        bad_app = """<!DOCTYPE html>
<html><head><script src="/static/apphub-db.js"></script></head>
<body>
<script>
  AppDB.list('wrong_table', { filter: [{ field: 'nonexistent', op: '=', value: '1' }] });
</script>
</body></html>"""
        rep2 = validate_generated_page(bad_app, tier="app", schema=schema)
        self.assertFalse(rep2.ok)
        self.assertTrue(any("wrong_table" in e for e in rep2.errors))
        self.assertTrue(any("nonexistent" in e for e in rep2.errors))

    def test_smoke_test_cleans_up_in_finally_even_on_patch_failure(self):
        schema = {
            "tables": [
                {"name": "notes", "fields": [{"name": "title", "type": "text", "required": True}]}
            ]
        }
        deleted_ids: list[str] = []

        def fake_create(slug, table, data):
            return {"id": "smoke1234567890", **data}

        def fake_query(slug, table, q):
            return {"items": [{"id": "smoke1234567890"}]}

        def fake_update(slug, table, rid, data):
            raise RuntimeError("simulated patch failure")

        def fake_delete(slug, table, rid):
            deleted_ids.append(rid)

        errs = run_data_smoke_test(
            "demo",
            schema,
            create_fn=fake_create,
            query_fn=fake_query,
            update_fn=fake_update,
            delete_fn=fake_delete,
        )
        self.assertEqual(len(errs), 1)
        self.assertEqual(deleted_ids, ["smoke1234567890"])


if __name__ == "__main__":
    unittest.main()
