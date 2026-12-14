import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image, PngImagePlugin

SCRIPT = Path(__file__).resolve().parents[1] / "limpador.py"


class Limpeza(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "entrada").mkdir()

    def limpar(self, original):
        raw = original.read_bytes()
        data = json.loads(subprocess.check_output(
            [sys.executable, str(SCRIPT), "--pasta"],
            env={**os.environ, "MBIZ_LIMPEZA_HOME": str(self.root)},
        ))
        self.assertEqual(original.read_bytes(), raw)
        self.assertEqual(len(data), 1)
        result = data[0]
        self.assertNotIn("erro", result, result)
        return self.root / "limpos" / result["lote"] / result["copia"]

    def test_png_sem_campo_de_texto(self):
        original = self.root / "entrada" / "teste.png"
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("Author", "Autoria fictícia")
        Image.new("RGB", (16, 16), "orange").save(original, pnginfo=metadata)
        with Image.open(self.limpar(original)) as copy:
            self.assertEqual(copy.getpixel((0, 0)), (255, 165, 0))
            self.assertNotIn("Author", copy.info)

    def test_jpg_preserva_orientacao_sem_autor(self):
        original = self.root / "entrada" / "teste.jpg"
        exif = Image.Exif()
        exif[274] = 6
        exif[315] = "Autor ficticio"
        Image.new("RGB", (16, 16), "red").save(original, exif=exif)
        with Image.open(self.limpar(original)) as copy:
            self.assertEqual(copy.getexif().get(274), 6)
            self.assertNotIn(315, copy.getexif())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg e FFprobe ausentes")
    def test_mp4_sem_titulo_personalizado(self):
        original = self.root / "entrada" / "teste.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=black:s=32x32:d=0.3", "-c:v", "mpeg4",
                        "-metadata", "title=Titulo ficticio", str(original)], check=True)
        copy = self.limpar(original)
        info = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(copy)]
        ))
        self.assertNotIn("title", info["format"].get("tags", {}))
        self.assertEqual(info["streams"][0]["codec_name"], "mpeg4")
