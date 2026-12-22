"""Writes dgbuilder.ico with 16..256 px images for the PyInstaller build:  python -m dgb.make_ico dgbuilder.ico

Qt's own ICO writer stores a single image, which Windows then shrinks into a blur; this writes a proper multi-size file
(PNG-compressed entries, supported since Windows Vista)."""
import os
import struct
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)


def build_ico(pngs):
    """pngs: list of (size, png_bytes) -> bytes of an .ico file."""
    head = struct.pack("<HHH", 0, 1, len(pngs))
    offset = 6 + 16 * len(pngs)
    entries, blobs = b"", b""
    for size, data in pngs:
        dim = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset + len(blobs))
        blobs += data
    return head + entries + blobs


def main(path: str) -> int:
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtWidgets import QApplication
    from . import gui
    app = QApplication.instance() or QApplication([])      # QPixmap needs a running application
    pngs = []
    for sz in SIZES:
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.WriteOnly)
        gui.icon_pixmap(sz).toImage().save(buf, "PNG")
        pngs.append((sz, bytes(ba)))
    with open(path, "wb") as f:
        f.write(build_ico(pngs))
    print("wrote %s (%d sizes)" % (path, len(pngs)))
    del app
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "dgbuilder.ico"))
