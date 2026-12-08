"""Design tokens for the editor chrome; the document retains its own palette."""
TOKENS = {
    "surface": "#20242b",
    "panel": "#272c34",
    "canvas": "#181c22",
    "field": "#303640",
    "line": "#3e4753",
    "text": "#e9edf3",
    "muted": "#aebac9",
    "accent": "#638bb5",
    "selection": "#35506b",
    "hover": "#384555",
}

STYLE = """
QMainWindow, QDialog, QFileDialog, QInputDialog, QMessageBox {{
    background: {surface}; color: {text};
}}
QWidget {{ color: {text}; }}
QDockWidget::title {{
    padding: 8px; background: {panel}; border-bottom: 1px solid {line};
}}
QFrame#sidebar, QFrame#inspector {{ background: {panel}; }}
QLabel#heading {{ font-weight: 700; }}
QLabel#brand {{ padding: 0 15px; font-size: 16px; font-weight: 700; }}
QToolBar {{
    background: {surface}; border: 0; border-bottom: 1px solid {line};
    spacing: 5px; padding: 5px;
}}
QToolButton, QPushButton {{
    padding: 6px 9px; border: 0; border-radius: 4px; background: {field};
}}
QToolButton:hover, QPushButton:hover {{ background: {hover}; }}
QToolButton:disabled, QPushButton:disabled {{ color: {muted}; }}
QPushButton#primary {{ background: {selection}; }}
QTreeWidget, QListWidget, QPlainTextEdit, QMenu {{
    background: {surface}; border: 0; outline: 0;
}}
QTreeWidget::item {{ min-height: 25px; padding: 2px; }}
QTreeWidget::item:selected, QListWidget::item:selected, QMenu::item:selected {{
    background: {selection}; color: {text};
}}
QGraphicsView {{ border: 0; background: {canvas}; }}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background: {field}; color: {text}; padding: 4px; border: 1px solid {line}; border-radius: 3px;
}}
QStatusBar {{ background: {surface}; color: {muted}; }}
QProgressBar {{ border: 1px solid {line}; text-align: center; }}
QProgressBar::chunk {{ background: {accent}; }}
""".format(**TOKENS)
