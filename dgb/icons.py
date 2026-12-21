"""Small vector icons drawn with QPainter (no font or image files, sharp at any scale, any colour)."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

NAMES = ("home", "profile", "detect", "preflight", "build", "monitor", "role", "logical")


def _poly(p: QPainter, pts) -> None:
    path = QPainterPath(QPointF(*pts[0]))
    for x, y in pts[1:]:
        path.lineTo(x, y)
    p.drawPath(path)


def _arrow(p: QPainter, x1, y1, x2, y2) -> None:
    p.drawLine(QPointF(x1, y1), QPointF(x2, y2))
    d = 3.2 if x2 > x1 else -3.2
    _poly(p, [(x2 - d, y2 - 3), (x2, y2), (x2 - d, y2 + 3)])


def _draw(p: QPainter, name: str) -> None:
    """Draw on a 24 x 24 canvas."""
    if name == "home":
        _poly(p, [(3, 11), (12, 3.5), (21, 11)])
        _poly(p, [(5.5, 9.5), (5.5, 20), (18.5, 20), (18.5, 9.5)])
        _poly(p, [(10, 20), (10, 14), (14, 14), (14, 20)])
    elif name == "profile":                      # sliders
        for y, x in ((6, 8), (12, 16), (18, 10)):
            p.drawLine(QPointF(3.5, y), QPointF(20.5, y))
            p.setBrush(p.pen().color())
            p.drawEllipse(QPointF(x, y), 2.2, 2.2)
            p.setBrush(Qt.NoBrush)
    elif name == "detect":                       # magnifier
        p.drawEllipse(QPointF(10.5, 10.5), 6.5, 6.5)
        p.drawLine(QPointF(15.3, 15.3), QPointF(21, 21))
        _poly(p, [(7.8, 10.6), (9.8, 12.6), (13.4, 8.6)])
    elif name == "preflight":                    # shield with a check
        path = QPainterPath(QPointF(12, 2.8))
        path.lineTo(20, 5.8)
        path.lineTo(20, 12)
        path.cubicTo(20, 17, 16.5, 20, 12, 21.5)
        path.cubicTo(7.5, 20, 4, 17, 4, 12)
        path.lineTo(4, 5.8)
        path.closeSubpath()
        p.drawPath(path)
        _poly(p, [(8.2, 12), (11, 14.8), (16, 9)])
    elif name == "build":                        # source server -> standby server
        p.drawRoundedRect(QRectF(2.5, 4.5, 7.5, 15), 1.8, 1.8)
        p.drawRoundedRect(QRectF(14, 4.5, 7.5, 15), 1.8, 1.8)
        p.drawLine(QPointF(4.5, 9), QPointF(8, 9))
        p.drawLine(QPointF(16, 9), QPointF(19.5, 9))
        _arrow(p, 10.6, 14, 13.6, 14)
    elif name == "monitor":                      # heartbeat
        _poly(p, [(2.5, 12.5), (7, 12.5), (9.5, 5), (13, 19.5), (15.5, 12.5), (21.5, 12.5)])
    elif name == "role":                         # switchover arrows
        _arrow(p, 4, 8, 20, 8)
        _arrow(p, 20, 16, 4, 16)
    elif name == "logical":                      # branch
        p.drawLine(QPointF(6.5, 6.5), QPointF(6.5, 17.5))
        p.drawEllipse(QPointF(6.5, 5), 2.2, 2.2)
        p.drawEllipse(QPointF(6.5, 19), 2.2, 2.2)
        p.drawEllipse(QPointF(17.5, 8), 2.2, 2.2)
        path = QPainterPath(QPointF(17.5, 10.2))
        path.cubicTo(17.5, 15, 6.5, 12.5, 6.5, 16.8)
        p.drawPath(path)
    else:
        raise ValueError(name)


def pixmap(name: str, size: int = 24, color: str = "#FFFFFF", dpr: float = 2.0) -> QPixmap:
    px = QPixmap(int(size * dpr), int(size * dpr))
    px.setDevicePixelRatio(dpr)
    px.fill(Qt.transparent)
    p = QPainter(px)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 24.0, size / 24.0)
    pen = QPen(QColor(color), 1.9)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    _draw(p, name)
    p.end()
    return px


def icon(name: str, color: str = "#000000", size: int = 20) -> QIcon:
    return QIcon(pixmap(name, size, color))
