"""In-memory, circular previews for the person and provisional group filters."""
from contextlib import closing
from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QIcon, QImage, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMenu, QPushButton, QScrollArea, QToolButton, QVBoxLayout, QWidget

from .background import submit
from .database import IDENTITY_FIELDS, connect
from .files import open_original, signature
from .library_widgets import TILE_MIME
from .raster import reduced_image


PAGE = 16
SIZE = 64
GROUPS = """
WITH available AS (
    SELECT f.*,p.name FROM current_faces f JOIN images i ON i.id=f.image_id
    JOIN locations l ON l.id=i.location_id LEFT JOIN face_people p ON p.id=f.person_id
    WHERE l.role='source' AND f.group_id IS NOT NULL AND i.image_type IN ('real_life','unclassified')
), cards AS (
    SELECT group_id AS card_id,count(DISTINCT image_id) AS photos,
           CASE WHEN count(DISTINCT person_id)=1 THEN min(name) END AS name,
           coalesce(min(id) FILTER(WHERE person_id IS NULL), min(id)) AS face_id,
           count(*) FILTER(WHERE person_id IS NULL) AS pending
    FROM available GROUP BY group_id
    HAVING pending>0 OR count(DISTINCT person_id)=1
)
"""
PEOPLE = """
WITH photos AS (
    SELECT v.person_id,count(*) AS photos FROM image_visible_people v
    JOIN images i ON i.id=v.image_id JOIN locations l ON l.id=i.location_id
    WHERE l.role='destination' GROUP BY v.person_id
), cards AS (
    SELECT p.id AS card_id,photos.photos,p.name,
           (SELECT v.face_id FROM face_visible_people v JOIN current_faces f ON f.id=v.face_id
            WHERE v.person_id=p.id ORDER BY v.automatic,f.analyzed_at,f.id LIMIT 1) AS face_id,
           (SELECT id FROM current_face_regions WHERE person_id=p.id ORDER BY id LIMIT 1) AS region_id
    FROM photos JOIN face_people p ON p.id=photos.person_id
)
"""


def cards(conn, groups, offset=0):
    query = GROUPS if groups else PEOPLE
    order = "(c.pending>0) DESC,c.card_id DESC" if groups else "c.name COLLATE NOCASE,c.card_id"
    if groups:
        coordinates = "f.x0,f.y0,f.x1,f.y1"
        joins = "JOIN current_faces f ON f.id=c.face_id JOIN images i ON i.id=f.image_id"
    else:
        coordinates = ",".join(f"coalesce(f.{column},r.{column}) AS {column}" for column in ("x0", "y0", "x1", "y1"))
        joins = """LEFT JOIN current_faces f ON f.id=c.face_id LEFT JOIN current_face_regions r ON r.id=c.region_id
                   JOIN images i ON i.id=coalesce(f.image_id,r.image_id)"""
    return conn.execute(
        query + f"""SELECT c.card_id,c.name,c.photos,{coordinates},i.*
                    FROM cards c {joins} ORDER BY {order} LIMIT ? OFFSET ?""", (PAGE + 1, offset),
    ).fetchall()


def _portrait(row):
    try:
        with open_original(Path(row["path"]), locked=True) as (stream, original):
            if signature(original) != tuple(row[key] for key in IDENTITY_FIELDS):
                return None
            with reduced_image(stream, original.size, (1200, 1200), orient=True) as image:
                width, height = image.size
                x0, x1 = row["x0"] * width, row["x1"] * width
                y0, y1 = row["y0"] * height, row["y1"] * height
                side = min(max(2, round(max(x1 - x0, y1 - y0) * 1.22)), width, height)
                left = min(max(0, round((x0 + x1 - side) / 2)), width - side)
                top = min(max(0, round((y0 + y1 - side) / 2)), height - side)
                with image.crop((left, top, left + side, top + side)) as crop:
                    with crop.convert("RGB").resize((SIZE * 2, SIZE * 2)) as raster:
                        data = raster.tobytes()
    except (OSError, ValueError):
        return None
    source = QImage(data, SIZE * 2, SIZE * 2, SIZE * 6, QImage.Format.Format_RGB888)
    circle = QImage(SIZE * 2, SIZE * 2, QImage.Format.Format_ARGB32_Premultiplied)
    circle.fill(Qt.GlobalColor.transparent)
    painter = QPainter(circle)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    clip = QPainterPath()
    clip.addEllipse(QRectF(0, 0, SIZE * 2, SIZE * 2))
    painter.setClipPath(clip)
    painter.drawImage(0, 0, source)
    painter.end()
    circle.setDevicePixelRatio(2)
    return circle


class PortraitButton(QToolButton):
    dropped = Signal()
    context_requested = Signal(object)

    def contextMenuEvent(self, event):
        event.accept()
        self.context_requested.emit(event.globalPos())

    def __init__(self, drag_source=None):
        super().__init__(checkable=True)
        self.source = drag_source
        self.setObjectName("personPortrait")
        self.setAcceptDrops(drag_source is not None)

    def accepts(self, event):
        return (self.source is not None and event.source() is self.source
                and event.mimeData().hasFormat(TILE_MIME) and bool(self.source.selected))

    def dragEnterEvent(self, event):
        if self.accepts(event):
            event.acceptProposedAction()

    def dropEvent(self, event):
        if self.accepts(event):
            event.acceptProposedAction()
            self.dropped.emit()


class PeopleStrip(QWidget):
    requested = Signal(object)
    review_requested = Signal(int)
    dropped = Signal(int)

    def __init__(self, database, pool, *, groups=False, drag_source=None):
        super().__init__()
        self.database, self.pool, self.groups = database, pool, groups
        self.drag_source = drag_source
        self.offset = self.generation = 0
        self.enabled_scope = self.closed = False
        self.selected = None
        self.buttons = {}
        title = "Grupos faciales" if groups else "Personas confirmadas"
        self.setAccessibleName(title)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        header = QHBoxLayout()
        heading = QLabel(title)
        heading.setObjectName("sectionTitle")
        header.addWidget(heading)
        header.addStretch()
        self.clear = QPushButton("Quitar filtro", clicked=lambda: self.requested.emit(None))
        self.review = QPushButton("Revisar grupo…", clicked=self._review)
        self.review.setVisible(groups)
        header.addWidget(self.clear)
        header.addWidget(self.review)
        self.previous = QPushButton("‹", accessibleName="Grupos o personas anteriores",
                                    clicked=lambda: self._page(-1))
        self.following = QPushButton("›", accessibleName="Siguientes grupos o personas",
                                     clicked=lambda: self._page(1))
        header.addWidget(self.previous)
        header.addWidget(self.following)
        layout.addLayout(header)
        self.scroll = QScrollArea(widgetResizable=True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFixedHeight(125)
        content = QWidget()
        self.row = QHBoxLayout(content)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(8)
        self.scroll.setWidget(content)
        layout.addWidget(self.scroll)
        self.hide()

    def set_scope(self, enabled):
        if self.enabled_scope != enabled:
            self.enabled_scope = enabled
            self.offset = 0
        self.refresh()

    def refresh(self):
        self.generation += 1
        if not self.enabled_scope or self.closed:
            self.hide()
            return
        generation, offset = self.generation, self.offset

        def load():
            with closing(connect(self.database)) as conn:
                records = cards(conn, self.groups, offset)
            return [(row, _portrait(row)) for row in records[:PAGE]], len(records) > PAGE

        def ready(payload):
            if self.closed or generation != self.generation:
                return
            records, more = payload
            if not records and self.offset:
                self.offset = 0
                self.refresh()
                return
            self._draw(records, more)

        submit(self.pool, load, ready, lambda _: ready(([], False)))

    def _draw(self, records, more):
        while self.row.count():
            item = self.row.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        self.buttons.clear()
        self.previous.setEnabled(self.offset > 0)
        self.following.setEnabled(more)
        for row, portrait in records:
            key, photos = row["card_id"], row["photos"]
            name = row["name"]
            title = name or f"Grupo {key}"
            detail = f"Grupo {key} · Arrastra fotografías para revisar su asociación.\n" if self.groups else ""
            tooltip = f"{title}\n{detail}{photos} {'foto' if photos == 1 else 'fotos'}"
            button = PortraitButton(self.drag_source)
            button.dropped.connect(lambda value=key: self.dropped.emit(value))
            button.context_requested.connect(lambda point, value=key, owner=button: self._context(owner, value, point))
            button.setAccessibleName(tooltip.replace("\n", " · "))
            button.setToolTip(tooltip)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setIconSize(QSize(SIZE, SIZE))
            button.setFixedWidth(114)
            button.setFixedHeight(100)
            short = button.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, 102)
            button.setText(short)
            if portrait is not None:
                button.setIcon(QIcon(QPixmap.fromImage(portrait)))
            button.clicked.connect(lambda _, value=key: self.requested.emit(value))
            self.row.addWidget(button)
            self.buttons[key] = button
        self.row.addStretch()
        self.set_selected(self.selected)
        self.setVisible(bool(records) or self.selected is not None)

    def _context(self, button, identifier, point):
        menu = QMenu(button)
        title = "Revisar grupo…" if self.groups else "Revisar persona…"
        menu.addAction(title, lambda: self.review_requested.emit(identifier))
        add = menu.addAction(
            "Añadir rostros de la selección…" if self.groups else "Asociar o reasignar selección…",
            lambda: self.dropped.emit(identifier),
        )
        add.setEnabled(self.drag_source is not None and bool(self.drag_source.selected))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(point)

    def set_selected(self, identifier):
        self.selected = identifier
        for key, button in self.buttons.items():
            button.setChecked(identifier == key)
        self.clear.setVisible(identifier is not None)
        self.review.setEnabled(identifier is not None)

    def _review(self):
        if self.selected is not None:
            self.review_requested.emit(self.selected)

    def _page(self, direction):
        self.offset += direction * PAGE
        self.scroll.horizontalScrollBar().setValue(0)
        self.refresh()

    def stop(self):
        self.closed = True
        self.generation += 1
