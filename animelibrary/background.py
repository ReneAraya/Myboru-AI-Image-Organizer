from PySide6.QtCore import QRunnable, QThreadPool, Qt, Signal, Slot


class TaskPool(QThreadPool):
    delivery = Signal(object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.delivery.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    @Slot(object, object)
    def _deliver(self, callback, payload):
        callback(payload)


class Task(QRunnable):
    def __init__(self, pool, work, ready, failed):
        super().__init__()
        self.pool, self.work, self.ready, self.failed = pool, work, ready, failed

    @Slot()
    def run(self):
        try:
            result = self.work()
        except Exception as error:
            self.pool.delivery.emit(self.failed, str(error) or type(error).__name__)
        else:
            self.pool.delivery.emit(self.ready, result)


def submit(pool, work, ready, failed):
    pool.start(Task(pool, work, ready, failed))
