"""Qt's own texts (message box buttons, right-click menus) must be Chinese like the rest of the app."""

import pytest
from PySide6.QtCore import QCoreApplication, QTranslator
from PySide6.QtWidgets import QApplication

from tape_backup.ui.app import install_chinese


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_qt_buttons_and_menus_are_chinese(qapp):
    assert QCoreApplication.translate("QPlatformTheme", "&Yes") == "&Yes"  # without the translation
    assert install_chinese(qapp)
    assert QCoreApplication.translate("QPlatformTheme", "&Yes") != "&Yes"
    assert QCoreApplication.translate("QWidgetTextControl", "&Copy") != "&Copy"
    for translator in qapp.findChildren(QTranslator):  # leave the shared app as other tests expect it
        qapp.removeTranslator(translator)
        translator.deleteLater()
