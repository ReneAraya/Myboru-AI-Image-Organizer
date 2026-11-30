"""Local line icons for the primary navigation tabs."""
from math import cos, pi, sin

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap, QPolygonF


def navigation_icon(index):
    canvas = QPixmap(36, 36)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(1.5, 1.5)
    pen = QPen(QColor("#8279cc"))
    pen.setWidthF(1.7)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)

    def line(points):
        painter.drawPolyline(QPolygonF([QPointF(*point) for point in points]))

    if index == 0:
        painter.drawRoundedRect(QRectF(3, 4, 18, 16), 2, 2)
        painter.drawEllipse(QRectF(14, 7, 3, 3))
        line(((4, 17), (9, 12), (12, 15), (15, 12), (20, 17)))
    elif index == 1:
        line(((3, 19), (3, 6), (9, 6), (12, 9), (20, 9), (20, 19), (3, 19)))
        line(((6, 14), (16, 14)))
    elif index == 2:
        painter.drawEllipse(QRectF(3, 3, 5, 5))
        painter.drawEllipse(QRectF(16, 16, 5, 5))
        line(((5.5, 8), (5.5, 18.5), (16, 18.5)))
    elif index == 3:
        painter.drawEllipse(QRectF(6, 5, 10, 10))
        line(((14.5, 13.5), (20, 19)))
        line(((3, 8), (3, 3), (8, 3)))
        line(((16, 3), (21, 3), (21, 8)))
    elif index == 4:
        line(((4, 4), (4, 20), (21, 20)))
        for x, start in ((8, 12), (13, 8), (18, 5)):
            line(((x, 17), (x, start)))
    else:
        points = tuple((12 + radius * cos(angle * pi / 16), 12 + radius * sin(angle * pi / 16))
                       for angle, radius in enumerate((7, 9, 9, 7) * 8))
        line((*points, points[0]))
        painter.drawEllipse(QRectF(9, 9, 6, 6))
    painter.end()
    canvas.setDevicePixelRatio(2)
    return QIcon(canvas)
