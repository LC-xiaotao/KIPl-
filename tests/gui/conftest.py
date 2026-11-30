"""Keep Qt alive until GUI objects have been released, including on Windows teardown."""

import gc
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="session", autouse=True)
def gui_application_lifetime():
    pytest.importorskip("qtpy")
    from qtpy.QtCore import QCoreApplication, QEvent
    from qtpy.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app
    # close() hides most Qt widgets, leaving callbacks and Matplotlib canvases alive.
    # Destroy them while the binding and application still exist, not in Py_Finalize.
    gc.collect()
    for widget in app.topLevelWidgets():
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    gc.collect()
