"""Siteless contract for string columns extracted from MariaDB JSON tables."""

import re
import unittest
from pathlib import Path


class TestJsonTableCollation(unittest.TestCase):
	def test_string_columns_match_frappe_tables(self):
		root = Path(__file__).resolve().parents[1]
		column = re.compile(
			r"\b(?:VAR)?CHAR\s*\(\d+\)|\b(?:TINY|MEDIUM|LONG)?TEXT\b", re.I
		)
		expected = re.compile(r"\s+CHARACTER\s+SET\s+utf8mb4\s+COLLATE\s+utf8mb4_unicode_ci\b", re.I)
		for path in root.rglob("*"):
			if path.suffix not in {".py", ".sql"}:
				continue
			source = path.read_text()
			for call in re.finditer(r"\bJSON_TABLE\s*\(", source, re.I):
				# Skip quoted paths and balance nested COLUMNS and SQL function calls.
				depth = 1
				for token in re.finditer(r"'(?:''|[^'])*'|[()]", source[call.end():]):
					depth += (token[0] == "(") - (token[0] == ")")
					if depth == 0:
						break
				body = source[call.end():call.end() + token.start()]
				for match in column.finditer(body):
					line = source.count("\n", 0, call.end() + match.start()) + 1
					with self.subTest(file=str(path.relative_to(root)), line=line, column=match[0]):
						self.assertRegex(body[match.end():], "^" + expected.pattern)
