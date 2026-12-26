from __future__ import annotations

import io
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent


def read_jpeg(stream) -> bytes:
    """One JPEG frame from an image2pipe stream (SOI .. EOI)."""
    data = bytearray()
    while not data.endswith(b"\xff\xd9"):
        byte = stream.read(1)
        if not byte:
            raise EOFError("producer closed its output")
        data += byte
    return bytes(data)


class SlideshowWithoutImagesTests(unittest.TestCase):
    def test_no_images_is_black_at_output_size_until_one_arrives(self) -> None:
        width, height = 64, 36
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            listing = root / "images.list"
            listing.write_text("", encoding="utf-8")
            process = subprocess.Popen(
                [sys.executable, str(HERE / "slideshow.py"), "--images-list", str(listing),
                 "--width", str(width), "--height", str(height), "--fps", "20",
                 "--hold", "0.1", "--fade", "0", "--position-file", "",
                 "--color-mode-file", ""],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=HERE,
                env={"PATH": "", "PYTHONPATH": str(HERE)},
            )
            try:
                for _ in range(10):
                    frame = Image.open(io.BytesIO(read_jpeg(process.stdout)))
                    self.assertEqual(frame.size, (width, height))
                    self.assertLessEqual(max(frame.convert("L").getextrema()), 8)

                red = root / "red.png"
                Image.new("RGB", (100, 100), (255, 0, 0)).save(red)
                listing.write_text(f"{red}\n", encoding="utf-8")
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    frame = Image.open(io.BytesIO(read_jpeg(process.stdout))).convert("RGB")
                    if frame.getpixel((width // 2, height // 2))[0] > 200:
                        break
                else:
                    self.fail("the listed image never replaced the black frame")
            finally:
                process.kill()
                process.wait()


if __name__ == "__main__":
    unittest.main()
