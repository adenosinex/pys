"""测试第 5/10 节查询翻译与安全白名单。"""

from __future__ import annotations

import unittest

from app.query_translator import QueryTranslationError, translate_query


class TestQueryTranslator(unittest.TestCase):
    def setUp(self) -> None:
        self.table_schema = {
            "name": "expenses",
            "fields": [
                {"name": "title", "type": "text", "required": True},
                {"name": "amount", "type": "number", "required": True},
                {"name": "paid", "type": "bool", "required": True},
            ],
        }

    def test_type_aware_escaping_and_sort(self):
        q = translate_query(
            self.table_schema,
            {
                "filter": [
                    {"field": "title", "op": "like", "value": "O'Reilly\\Book"},
                    {"field": "amount", "op": ">=", "value": 100},
                    {"field": "paid", "op": "=", "value": False},
                ],
                "sort": [
                    {"field": "created", "dir": "DESC"},
                    {"field": "amount", "dir": "ASC"},
                ],
                "page": 2,
                "perPage": 999,
            },
        )
        self.assertEqual(
            q.pb_filter,
            r"title ~ 'O\'Reilly\\Book' && amount >= 100 && paid = false",
        )
        self.assertEqual(q.pb_sort, "-created,amount")
        self.assertEqual(q.page, 2)
        self.assertEqual(q.per_page, 500)  # 封顶 500

    def test_rejects_offset_and_unknown_fields_and_wrong_types(self):
        with self.assertRaises(QueryTranslationError):
            translate_query(self.table_schema, {"offset": 10})

        with self.assertRaises(QueryTranslationError):
            translate_query(
                self.table_schema,
                {"filter": [{"field": "secret_col", "op": "=", "value": "x"}]},
            )

        # number 字段不接受字符串（防止字典序退化）或 bool
        with self.assertRaises(QueryTranslationError):
            translate_query(
                self.table_schema,
                {"filter": [{"field": "amount", "op": ">", "value": "20"}]},
            )
        with self.assertRaises(QueryTranslationError):
            translate_query(
                self.table_schema,
                {"filter": [{"field": "amount", "op": "=", "value": True}]},
            )

        # 非法操作符
        with self.assertRaises(QueryTranslationError):
            translate_query(
                self.table_schema,
                {"filter": [{"field": "title", "op": "OR 1=1", "value": "x"}]},
            )


if __name__ == "__main__":
    unittest.main()
