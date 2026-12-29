import unittest
from unittest.mock import patch
from PIL import Image, ImageOps
import photography as p


class PhotoTests(unittest.TestCase):
    def setUp(self):
        self.img = Image.new("RGB", (1600, 1000))
        self.img.paste("white", (300, 100, 900, 800))
        self.raw = p.jpeg(self.img)

    def test_duplicate(self):
        _, _, record = p.prepare(self.raw, {})
        for img in (self.img, ImageOps.mirror(self.img), self.img.resize((1280, 800)), ImageOps.crop(self.img, (160, 100))):
            with self.assertRaises(ValueError):
                p.prepare(p.jpeg(img), {"prior": record})

    def test_small(self):
        with self.assertRaises(ValueError):
            p.prepare(p.jpeg(self.img.resize((200, 100))), {})

    @patch("photography.decision")
    @patch("photography.fetch")
    @patch("photography.candidates")
    def test_order(self, candidates, fetch, decide):
        candidates.return_value = [dict(provider="Commons", label="warehouse", page=str(i), url="test")
                                   for i in (1, 2)]
        fetch.return_value = self.raw
        decide.side_effect = [dict(query="warehouse"), dict(accept=False),
                              dict(accept=True, alt="Stored goods")]
        _, record = p.select(None, "", "", "", {}, self.fail)
        self.assertEqual(record["page"], "2")

    @patch("photography.decision")
    @patch("photography.candidates", return_value=[])
    def test_fallback(self, _, decide):
        decide.side_effect = [dict(query="factory", scene="floor"), dict(accept=True, alt="Factory")]
        _, record = p.select(None, "", "", "", {}, lambda scene: self.raw)
        self.assertEqual(record["provider"], "AI illustration")

    @patch("photography.pexels", return_value=[])
    @patch("photography.commons")
    def test_broader_search(self, commons, pexels):
        commons.side_effect = lambda q, *args: [{"label": q}] if q == "forklift" else []
        self.assertEqual(next(p.candidates("Warehouse tracking", "barcode scanner"))["label"], "forklift")
