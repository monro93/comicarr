"""Minimal PySide6.QtCore stand-in for headless kcc-c2e.

Kindle Comic Converter's CLI still imports QCoreApplication for i18n.
translate() returns the source string, which is what CLI mode does when no
QTranslator is installed.
"""


class QCoreApplication:
    @staticmethod
    def instance():
        return None

    @staticmethod
    def translate(_context, source, _disambiguation=None, _n=-1):
        return source

    def removeTranslator(self, _translator):
        return False

    def installTranslator(self, _translator):
        return False


class QTranslator:
    def load(self, *_args, **_kwargs):
        return False
