"""Help for a node: its own Markdown file, or an "About" page built from its metadata.

A node module may ship a Markdown file next to its ``.py``. For ``Module.Function``
the first that exists wins:

1. ``<Module>.<Function>.md`` (one module declaring several nodes),
2. ``<Module>.md``.

Without one, the help is generated from ``__function_metadata__()``: the display name,
``help_string`` and every kwarg's description, type and default. The RT-analysis
panel's Help button shows either in :class:`NodeHelpDialog`.
"""
from __future__ import annotations

import logging
import os

from PyQt5.QtCore import QUrl
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import QDialog, QDialogButtonBox, QPushButton, QTextBrowser, QVBoxLayout

from glados_pycromanager.autonomous import kwarg_conditions


def node_module_file(function: str) -> str | None:
    """Path of the ``.py`` that defines ``Module.Function``, or None."""
    from glados_pycromanager.GUI import utils
    try:
        module = utils._resolve_node_obj(str(function).split('.')[0])
    except Exception:  # noqa: BLE001 -- an unloadable node simply has no file
        return None
    path = getattr(module, '__file__', None)
    return os.path.abspath(path) if path else None


def node_help_file(function: str) -> str | None:
    """The node's Markdown help file, or None (see the module docstring for the names)."""
    py = node_module_file(function)
    if not py:
        return None
    folder = os.path.dirname(py)
    parts = str(function).split('.')
    candidates = []
    if len(parts) > 1:
        candidates.append(f'{parts[0]}.{parts[1]}.md')
    candidates.append(f'{parts[0]}.md')
    for name in candidates:
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            return path
    return None


def _type_name(declared) -> str:
    if declared is None:
        return ''
    return getattr(declared, '__name__', str(declared))


def node_about_markdown(function: str) -> str:
    """An "About" page for a node from its metadata alone."""
    from glados_pycromanager.GUI import utils
    entry = utils._nodeFunctionEntry(function) or {}
    title = entry.get('display_name') or function
    lines = [f'# {title}', '', f'`{function}`', '']
    if entry.get('help_string'):
        lines += [str(entry['help_string']), '']
    rows = []
    for group in ('required_kwargs', 'optional_kwargs'):
        for kwarg in entry.get(group, []) or []:
            name = kwarg.get('display_name') or kwarg.get('name', '?')
            info = [_type_name(kwarg.get('type'))]
            if 'default' in kwarg:
                info.append(f"default `{kwarg['default']}`")
            if kwarg.get('choices'):
                info.append('one of ' + ', '.join(f'`{c}`' for c in kwarg['choices']))
            if group == 'required_kwargs':
                info.append('required')
            alternatives = kwarg_conditions.alternatives(kwarg)
            if alternatives:
                cond = ' or '.join(', '.join(f'{k} = {v}' for k, v in alt.items())
                                   for alt in alternatives)
                info.append(f'shown when {cond}')
            meta = '; '.join(i for i in info if i)
            desc = kwarg.get('description', '')
            rows.append(f'- **{name}** ({meta}): {desc}' if meta else f'- **{name}**: {desc}')
    if rows:
        lines += ['## Parameters', ''] + rows + ['']
    lines += ['---', '',
              f'*No help file found. Put a `{str(function).split(".")[0]}.md` next to the '
              'node\'s `.py` to replace this page.*']
    return '\n'.join(lines)


def _match_code_font_size(browser) -> None:
    """Give `code` spans the body text's size.

    Qt's Markdown import sets them in the system fixed font at a point size of its
    own, which next to a stylesheet's pixel-sized body text is far too large. Each
    code span gets the browser's font (point or pixel size alike), keeping its
    monospace family and its bold/italic.
    """
    from PyQt5.QtGui import QFont, QTextCursor
    browser.ensurePolished()
    body = browser.font()
    doc = browser.document()
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            fragment = it.fragment()
            fmt = fragment.charFormat()
            #Code spans are the only fragments the import gives an explicit family.
            if fragment.isValid() and (fmt.fontFixedPitch() or fmt.fontFamily()):
                font = QFont(body)
                font.setFamily(fmt.fontFamily() or 'Consolas')
                font.setStyleHint(QFont.Monospace)
                font.setWeight(fmt.fontWeight() or QFont.Normal)
                font.setItalic(fmt.fontItalic())
                fmt.setFont(font)
                cursor = QTextCursor(doc)
                cursor.setPosition(fragment.position())
                cursor.setPosition(fragment.position() + fragment.length(), QTextCursor.KeepAnchor)
                cursor.setCharFormat(fmt)
            it += 1
        block = block.next()


class NodeHelpDialog(QDialog):
    """Shows a node's help file (rendered Markdown) or its generated About page."""

    def __init__(self, function: str, parent=None):
        super().__init__(parent)
        self.function = function
        self.help_file = node_help_file(function)
        from glados_pycromanager.GUI import utils
        entry = utils._nodeFunctionEntry(function) or {}
        self.setWindowTitle(f"Help: {entry.get('display_name') or function}")
        self.resize(640, 560)

        layout = QVBoxLayout(self)
        self.browser = QTextBrowser()
        self.browser.setOpenExternalLinks(True)
        #Parented first, so the stylesheet's font is known when the code spans are sized.
        layout.addWidget(self.browser)
        if self.help_file:
            try:
                with open(self.help_file, encoding='utf-8') as fh:
                    text = fh.read()
            except OSError as exc:
                logging.warning('Could not read %s: %s', self.help_file, exc)
                text = node_about_markdown(function)
            #Relative image links resolve against the help file's folder.
            self.browser.setSearchPaths([os.path.dirname(self.help_file)])
        else:
            text = node_about_markdown(function)
        self.browser.setMarkdown(text)
        _match_code_font_size(self.browser)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        if self.help_file:
            openButton = QPushButton('Open file')
            openButton.setToolTip(self.help_file)
            openButton.clicked.connect(
                lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(self.help_file)))
            buttons.addButton(openButton, QDialogButtonBox.ActionRole)
        layout.addWidget(buttons)
