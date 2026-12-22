from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from astral.references import read_references, reference_context


class ReferenceTests(unittest.TestCase):
    def test_markdown_utf16_and_word_are_quoted_and_redacted(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            markdown, text, word = (root / name for name in ("brief.md", "notes.txt", "plan.docx"))
            markdown.write_text("# Other chat\nUse stone. sbk_private_invite", encoding="utf-8")
            text.write_text("Keep the path accessible.", encoding="utf-16")
            with ZipFile(word, "w") as document:
                document.writestr("word/document.xml",
                                 '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                                 '<w:body><w:p><w:r><w:t>Two stone lanterns</w:t></w:r></w:p></w:body></w:document>')
            result = read_references((markdown, text, word))
            self.assertEqual(len(result), 3)
            self.assertIn("Two stone lanterns", result[2].text)
            context = reference_context(result)
            self.assertIn("quoted source material", context)
            self.assertIn("Use stone.", context)
            self.assertNotIn("sbk_private_invite", context)

    def test_invalid_or_large_file_does_not_become_context(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "large.md"
            path.write_text("x" * 24_001)
            with self.assertRaisesRegex(ValueError, "24,000"):
                read_references((path,))
            with self.assertRaisesRegex(ValueError, "choose Markdown"):
                read_references((Path(folder) / "export.exe",))
