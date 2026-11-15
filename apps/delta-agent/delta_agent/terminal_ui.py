"""Local terminal grants; never configurable through a remote command."""
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QLabel, QComboBox, QListWidget,
                              QPushButton, QFileDialog, QDialog, QMessageBox)

HELP = ('Наблюдение: сведения о системе, диске, памяти и процессах.\n'
        'Проект: команды Bash в выбранной папке, без сети и доступа к остальным личным папкам. '
        'Все файлы выбранного проекта доступны для чтения, изменения и удаления.\n'
        'Пользователь: команды с доступом к файлам вашего пользователя и сети; '
        'возможны удаление данных и запуск программ. Это не изолированный проект. '
        'Root/sudo и интерактивный терминал не поддерживаются.\n'
        'Вывод команд поступает серверу Delta и выбранной модели. Разрешение сохраняется '
        'для этого сервера и аккаунта. Его можно отключить здесь в любой момент.')


class TerminalPanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        label = QLabel(HELP)
        label.setWordWrap(True)
        layout.addWidget(label)
        self.mode = QComboBox()
        for title, value in [('Отключено', 'off'), ('Наблюдение', 'observe'),
                             ('Изолированный проект', 'workspace'), ('Доступ пользователя', 'user')]:
            self.mode.addItem(title, value)
        layout.addWidget(self.mode)
        self.roots = QListWidget()
        layout.addWidget(self.roots)
        add = QPushButton('Добавить папку проекта')
        add.clicked.connect(self.add_root)
        layout.addWidget(add)
        remove = QPushButton('Убрать выбранную папку')
        remove.clicked.connect(lambda: self.roots.takeItem(self.roots.currentRow()))
        layout.addWidget(remove)
        layout.addStretch()

    def add_root(self):
        path = QFileDialog.getExistingDirectory(self, 'Папка для выполнения команд')
        if path and path not in self.paths():
            self.roots.addItem(path)

    def paths(self):
        return [self.roots.item(i).text() for i in range(self.roots.count())]

    def load(self, settings):
        self.mode.setCurrentIndex(self.mode.findData(settings.effective_terminal_mode()))
        self.roots.clear()
        self.roots.addItems(settings.terminal_roots)

    def apply(self, settings, previous):
        from .settings import DesktopSettings
        from pathlib import Path
        roots = DesktopSettings.valid_terminal_roots([str(Path(p).resolve(strict=True)) for p in self.paths()])
        if any(not Path(p).is_dir() for p in roots):
            raise ValueError('Выберите существующую папку.')
        mode = self.mode.currentData()
        if mode == 'workspace' and not roots:
            raise ValueError('Добавьте папку проекта.')
        same = (previous and previous.terminal_grant == settings.terminal_identity()
                and previous.terminal_mode == mode and previous.terminal_roots == roots)
        if mode != 'off' and not same:
            reply = QMessageBox.question(self, 'Разрешить команды на этом компьютере?',
                f'{settings.server}\nАккаунт: {settings.username}\nРежим: {self.mode.currentText()}\n'
                + '\n'.join(roots) + '\n\n' + HELP,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                return False
        settings.terminal_mode, settings.terminal_roots = mode, roots
        # An untouched first login will ask once when starting the worker.
        settings.terminal_grant = settings.terminal_identity() if same or mode != 'off' else ''
        if previous and previous.terminal_grant == settings.terminal_identity():
            settings.terminal_grant = settings.terminal_identity()
        return True


def first_grant(settings, parent):
    """Closing or declining is a remembered refusal, not an implicit allow."""
    dialog = QDialog(parent)
    dialog.setWindowTitle('Разрешение на команды Linux')
    dialog.resize(560, 520)
    layout = QVBoxLayout(dialog)
    identity = QLabel(f'Сервер: {settings.server}\nАккаунт: {settings.username}')
    identity.setWordWrap(True)
    layout.addWidget(identity)
    panel = TerminalPanel()
    layout.addWidget(panel)
    save = QPushButton('Сохранить выбор')
    layout.addWidget(save)

    def accept():
        try:
            if panel.apply(settings, None):
                dialog.accept()
        except ValueError:
            QMessageBox.warning(dialog, 'Папки проекта', 'Выберите существующую отдельную папку проекта.')
    save.clicked.connect(accept)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        settings.terminal_mode, settings.terminal_roots = 'off', []
    settings.terminal_grant = settings.terminal_identity()
