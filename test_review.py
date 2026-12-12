import tempfile
import unittest
from pathlib import Path
from review import Review, classify, read

SAMPLE = Path(__file__).with_name("sample.csv")


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = Review(self.root, SAMPLE)
        self.addCleanup(lambda: self.app.db.close())

    def save(self, decision, text=None, move="next"):
        s = self.app.state()
        return self.app.act(dict(id=s["item"]["id"], v=s["v"], decision=decision,
                                 text=text, move=move))

    def test_triage(self):
        self.assertEqual(self.app.groups, dict(different=["D02"], missing=["D03"], flagged=["D04"]))

    def test_duplicate_ids(self):
        rows = read(SAMPLE)
        with self.assertRaises(ValueError):
            classify(rows + rows)

    def test_preserve_text_and_order(self):
        original = SAMPLE.read_bytes()
        value = '  改行\n"🍎",  '
        self.save("incorrect", value)
        self.save("correct")
        self.save("pending")
        out = read(self.app.out)
        self.assertEqual([r["text"] for r in out], ["りんご３個", value, "🍎", "棚の上"])
        self.assertEqual([r["human_verified"] for r in out], list("0110"))
        self.assertEqual(SAMPLE.read_bytes(), original)

    def test_resume_and_revision(self):
        self.save("correct", move="stay")
        self.save("correct", move="stay")
        self.save("incorrect", "訂正")
        self.app.db.close()
        self.app = Review(self.root, SAMPLE)
        self.assertEqual(self.app.state()["i"], 1)
        self.assertEqual(len(read(self.app.folder / "correction-history.csv")), 2)

    def test_stale_tab(self):
        self.save("pending", move="stay")
        with self.assertRaises(ValueError):
            self.app.act(dict(v=0, id="D02", decision="correct", move="next"))
        self.assertEqual(self.app.state()["done"], 0)
