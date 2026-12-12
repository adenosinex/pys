"""测试第 4 节命名规范与第 5 节 Schema 校验/建表护栏。"""

from __future__ import annotations

import unittest

from app.naming import (
    NamingError,
    to_physical_table,
    validate_field_name,
    validate_slug,
    validate_table_name,
)
from app.schema_validator import (
    RecordValidationError,
    SchemaValidationError,
    field_to_pb_definition,
    normalize_and_validate_schema,
    table_to_pb_collection_payload,
    validate_record_payload,
)


class TestNamingAndSchema(unittest.TestCase):
    def test_slug_rules_and_physical_table_conversion(self):
        self.assertEqual(validate_slug("my-books"), "my-books")
        self.assertEqual(to_physical_table("my-books", "books"), "draft_my_books__books")

        # 禁止连续连字符 --
        with self.assertRaises(NamingError):
            validate_slug("my--books")
        # 禁止数字开头、大写、结尾连字符、超长
        for bad in ("1abc", "MyBooks", "abc-", "a" * 33, ""):
            with self.assertRaises(NamingError):
                validate_slug(bad)

    def test_table_and_field_naming_blacklist(self):
        self.assertEqual(validate_table_name("reading_list"), "reading_list")
        with self.assertRaises(NamingError):
            validate_table_name("_hidden")
        with self.assertRaises(NamingError):
            validate_table_name("gen_projects")

        for sys_f in ("id", "created", "updated", "collectionId", "collectionName", "expand"):
            with self.assertRaises(NamingError):
                validate_field_name(sys_f)

    def test_collection_and_field_limits(self):
        too_many_tables = {
            "tables": [{"name": f"t{i}", "fields": [{"name": "a", "type": "text"}]} for i in range(4)]
        }
        with self.assertRaises(SchemaValidationError):
            normalize_and_validate_schema(too_many_tables)

        too_many_fields = {
            "tables": [
                {"name": "items", "fields": [{"name": f"f{i}", "type": "text"} for i in range(21)]}
            ]
        }
        with self.assertRaises(SchemaValidationError):
            normalize_and_validate_schema(too_many_fields)

    def test_pb_provisioning_guardrails(self):
        # bool 永远 required=False；number 默认 required=False；select 显式 maxSelect=1
        bool_pb = field_to_pb_definition({"name": "done", "type": "bool", "required": True})
        self.assertIs(bool_pb["required"], False)

        num_pb = field_to_pb_definition({"name": "amount", "type": "number", "required": True})
        self.assertIs(num_pb["required"], False)

        nonzero_num_pb = field_to_pb_definition(
            {"name": "qty", "type": "number", "required": True, "nonzero": True}
        )
        self.assertIs(nonzero_num_pb["required"], True)

        sel_pb = field_to_pb_definition(
            {"name": "cat", "type": "select", "options": ["a", "b"], "required": True}
        )
        self.assertEqual(sel_pb["maxSelect"], 1)
        self.assertEqual(sel_pb["values"], ["a", "b"])
        self.assertIs(sel_pb["required"], False)

        payload = table_to_pb_collection_payload(
            "my-books",
            {"name": "books", "fields": [{"name": "done", "type": "bool", "required": True}]},
        )
        self.assertEqual(payload["name"], "draft_my_books__books")
        self.assertIn("fields", payload)

    def test_write_layer_validation_allows_false_and_zero(self):
        table_schema = {
            "name": "ledger",
            "fields": [
                {"name": "title", "type": "text", "required": True},
                {"name": "amount", "type": "number", "required": True},
                {"name": "done", "type": "bool", "required": True},
                {"name": "cat", "type": "select", "options": ["food", "rent"], "required": True},
            ],
        }
        cleaned = validate_record_payload(
            table_schema,
            {"title": "免单", "amount": 0, "done": False, "cat": "food"},
        )
        self.assertEqual(cleaned["amount"], 0)
        self.assertIs(cleaned["done"], False)

        # 空字符串被写入层拒绝
        with self.assertRaises(RecordValidationError):
            validate_record_payload(
                table_schema,
                {"title": "   ", "amount": 0, "done": False, "cat": "food"},
            )

        # 导入模式自动剥离系统元字段，并保留合法 15 位 id
        imported = validate_record_payload(
            table_schema,
            {
                "id": "abc123456789012",
                "collectionId": "col123",
                "collectionName": "draft_old__ledger",
                "created": "2026-01-01",
                "updated": "2026-01-01",
                "expand": {},
                "obsolete_col": "drop_me",
                "title": "旧记录",
                "amount": 0,
                "done": False,
                "cat": "rent",
            },
            allow_system_id=True,
        )
        self.assertEqual(imported["id"], "abc123456789012")
        self.assertNotIn("collectionId", imported)
        self.assertNotIn("obsolete_col", imported)


if __name__ == "__main__":
    unittest.main()
