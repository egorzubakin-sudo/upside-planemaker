"""Tk desktop review UI using the same processing as the CLI."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from PIL import ImageTk

from .cli import read_profile
from .render import Lot, export, image, view, write_json
from .source import load, ocgs, page_at


@dataclass(frozen=True)
class Edit:
    hidden: tuple = ()
    box: tuple | None = None
    vertices: tuple = ()


class Studio:
    def __init__(self, root):
        self.root = root
        root.title("UPSIDE Plan Studio · 0.4")
        root.geometry("1080x740")
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.job = None
        self.source = None
        self.layers = []
        self.edit = Edit()
        self.undo, self.redo = [], []
        self.number = 1
        self.zoom = 1.0
        self.original = False
        self.page_rect = None
        self.page_count = 0
        self.corner = None

        bar = ttk.Frame(root, padding=6)
        bar.pack(fill="x")
        actions = [
            ("Открыть", self.open_file), ("Страница", self.select_page),
            ("До / после", self.toggle_original), ("Область", self.select_box),
            ("Контур", self.start_polygon), ("Отменить", lambda: self.history(self.undo, self.redo)),
            ("Повторить", lambda: self.history(self.redo, self.undo)), ("Сохранить пресет", self.save),
            ("Загрузить пресет", self.restore), ("Экспорт", self.export), ("Отмена операции", self.cancel),
        ]
        for label, action in actions:
            ttk.Button(bar, text=label, command=action).pack(side="left")

        body = ttk.Panedwindow(root, orient="horizontal")
        body.pack(fill="both", expand=True)
        side = ttk.Frame(body, padding=6, width=260)
        body.add(side, weight=0)
        self.query = tk.StringVar()
        ttk.Label(side, text="Слои, поиск по имени или xref").pack(anchor="w")
        ttk.Entry(side, textvariable=self.query).pack(fill="x")
        self.query.trace_add("write", lambda *_: self.populate())
        self.tree = ttk.Treeview(side, show="tree", selectmode="browse")
        scroll = ttk.Scrollbar(side, command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<Double-1>", self.flip)
        self.tree.bind("<space>", self.flip)
        self.canvas = tk.Canvas(body, background="#d7dee2")
        body.add(self.canvas, weight=1)
        self.canvas.bind("<Button-1>", self.click)
        self.canvas.bind("<ButtonPress-2>", lambda e: self.canvas.scan_mark(e.x, e.y))
        self.canvas.bind("<B2-Motion>", lambda e: self.canvas.scan_dragto(e.x, e.y, gain=1))
        self.canvas.bind("<ButtonPress-3>", lambda e: self.canvas.scan_mark(e.x, e.y))
        self.canvas.bind("<B3-Motion>", lambda e: self.canvas.scan_dragto(e.x, e.y, gain=1))
        self.canvas.bind("<MouseWheel>", lambda e: self.resize(e.delta > 0))
        self.canvas.bind("<Button-4>", lambda e: self.resize(True))
        self.canvas.bind("<Button-5>", lambda e: self.resize(False))
        self.status = tk.StringVar(value="Откройте PDF или ZIP. Двойной щелчок скрывает слой.")
        ttk.Label(root, textvariable=self.status, padding=6).pack(fill="x")
        self.progress = ttk.Progressbar(root, mode="indeterminate")
        self.progress.pack(fill="x")
        self.mode = None
        root.protocol("WM_DELETE_WINDOW", self.close)

    def run(self, operation, done, title):
        if self.job is not None:
            return
        self.status.set(title)
        self.progress.start()
        self.cancelled = False
        self.job = self.pool.submit(operation)

        def poll():
            if not self.job.done():
                self.root.after(70, poll)
                return
            future, self.job = self.job, None
            self.progress.stop()
            try:
                result = future.result()
                if not self.cancelled:
                    done(result)
            except Exception as error:
                if not self.cancelled:
                    messagebox.showerror("Plan Studio", str(error))
            if self.job is None:
                self.status.set("Готово" if not self.cancelled else "Операция завершена после отмены ожидания")

        self.root.after(70, poll)

    def cancel(self):
        if self.job:
            self.cancelled = True
            if not self.job.cancel():
                self.status.set("Ждём завершения операции. Уже записанный экспорт сохранится.")

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()

    def open_file(self):
        if self.job:
            return
        path = filedialog.askopenfilename(filetypes=[("PDF / ZIP", "*.pdf *.zip")])
        if not path:
            return
        member = None
        if Path(path).suffix.lower() == ".zip":
            member = simpledialog.askstring("ZIP", "Имя файла внутри ZIP. Для одного файла оставьте пустым.")
            if member is None:
                return

        def operation():
            source = load(path, member or None)
            with source.pdf() as doc:
                return source, ocgs(doc), len(doc)

        def done(result):
            self.source, self.layers, self.page_count = result
            self.number, self.zoom = 1, 1
            self.reset()
            self.refresh()

        self.run(operation, done, "Чтение источника…")

    def reset(self):
        self.edit = Edit()
        self.undo.clear()
        self.redo.clear()
        self.mode = self.corner = None

    def select_page(self):
        if not self.source or self.job:
            return
        number = simpledialog.askinteger("Страница", "Номер страницы PDF", minvalue=1,
                                         maxvalue=self.page_count, initialvalue=self.number)
        if number is not None and number != self.number:
            hidden = self.edit.hidden
            self.number = number
            self.reset()
            self.edit = Edit(hidden=hidden)
            self.refresh()

    def populate(self):
        self.tree.delete(*self.tree.get_children())
        term = self.query.get().strip().casefold()
        for layer in self.layers:
            xref, name = layer["xref"], layer["name"]
            if term in f"{xref} {name}".casefold():
                visible = xref not in self.edit.hidden and layer["default_on"]
                marker = "☑" if visible else "☐"
                self.tree.insert("", "end", iid=str(xref), text=f"{marker}  {name}  [{xref}]")

    def flip(self, _event):
        selected = self.tree.selection()
        if not selected or self.job:
            return
        xref = int(selected[0])
        layer = next(layer for layer in self.layers if layer["xref"] == xref)
        if layer["name"] == "0" or not layer["default_on"]:
            return
        hidden = tuple(sorted(set(self.edit.hidden) ^ {xref}))
        self.commit(replace(self.edit, hidden=hidden))
        self.refresh()

    def commit(self, edit):
        self.undo.append(self.edit)
        self.redo.clear()
        self.edit = edit
        self.populate()
        self.overlay()

    def history(self, before, after):
        if before and not self.job:
            after.append(self.edit)
            self.edit = before.pop()
            self.refresh()

    def refresh(self):
        if not self.source or self.job:
            return
        source, number = self.source, self.number
        hidden = () if self.original else self.edit.hidden
        dpi = self.zoom * 72

        def operation():
            with view(source, hidden) as doc:
                page = page_at(doc, number)
                return image(page, page.rect, dpi), tuple(page.rect)

        def done(result):
            picture, self.page_rect = result
            self.photo = ImageTk.PhotoImage(picture)
            self.canvas.delete("all")
            self.canvas.create_image(0, 0, image=self.photo, anchor="nw")
            self.canvas.configure(scrollregion=(0, 0, *picture.size))
            self.populate()
            self.overlay()

        self.run(operation, done, f"Рендер страницы {number}…")

    def toggle_original(self):
        if self.source and not self.job:
            self.original = not self.original
            self.refresh()

    def resize(self, increase):
        if self.source and not self.job:
            self.zoom = max(0.25, min(4, self.zoom * (1.25 if increase else 0.8)))
            self.refresh()

    def select_box(self):
        self.mode, self.corner = "box", None
        self.status.set("Выберите два угла области плана.")

    def start_polygon(self):
        if self.page_rect and not self.job:
            self.commit(replace(self.edit, vertices=()))
            self.mode = "polygon"
            self.status.set("Укажите вершины лота по порядку. Экспорт замкнёт контур.")

    def click(self, event):
        if not self.mode or self.job or not self.page_rect:
            return
        x = self.canvas.canvasx(event.x) / self.zoom
        y = self.canvas.canvasy(event.y) / self.zoom
        x0, y0, x1, y1 = self.page_rect
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            return
        if self.mode == "box":
            if self.corner is None:
                self.corner = x, y
                return
            a, b = self.corner
            if x != a and y != b:
                self.commit(replace(self.edit, box=(min(x, a), min(y, b), max(x, a), max(y, b))))
                self.mode = None
        else:
            self.commit(replace(self.edit, vertices=(*self.edit.vertices, (x, y))))

    def overlay(self):
        self.canvas.delete("overlay")
        if self.edit.box:
            self.canvas.create_rectangle(*(value * self.zoom for value in self.edit.box),
                                         outline="#086b94", width=2, tags="overlay")
        points = [value * self.zoom for point in self.edit.vertices for value in point]
        if len(points) >= 4:
            if len(points) > 4:
                points += points[:2]
            self.canvas.create_line(*points, fill="#bc3700", width=2, tags="overlay")

    def save(self):
        if self.source and not self.job:
            path = filedialog.asksaveasfilename(defaultextension=".json")
            if path:
                write_json(path, {"version": 1, "label": "DEMO",
                                  "source_sha256": self.source.digest, "hidden_xrefs": self.edit.hidden})

    def restore(self):
        if self.source and not self.job:
            path = filedialog.askopenfilename(filetypes=[("JSON", "*.json")])
            if path:
                try:
                    self.commit(replace(self.edit, hidden=tuple(read_profile(path, self.source))))
                    self.refresh()
                except Exception as error:
                    messagebox.showerror("Пресет", str(error))

    def export(self):
        if not self.source or self.job:
            return
        lot, snap = None, 0
        if self.edit.vertices:
            identifier = simpledialog.askstring("Лот", "Идентификатор лота")
            if not identifier:
                return
            scale = simpledialog.askfloat("Масштаб", "Подтверждённое число мм здания на 1 PDF-пункт")
            if scale is None:
                return
            wall = simpledialog.askstring("Граница", "Правило включения стены: inner, axis или outer")
            if wall is None:
                return
            snap = simpledialog.askfloat("Привязка", "Допуск до ближайшей вершины, PDF-пункты", initialvalue=0)
            if snap is None or not messagebox.askyesno("Лот", "Подтвердить границу, масштаб и правило стены?"):
                return
            lot = Lot(identifier, self.edit.vertices, scale, wall)
        formats = simpledialog.askstring("Экспорт", "Форматы через пробел", initialvalue="svg pdf png")
        if not formats:
            return
        formats = formats.lower().split()
        if set(formats) - {"svg", "pdf", "png"}:
            messagebox.showerror("Экспорт", "Выберите svg, pdf или png.")
            return
        folder = filedialog.asksaveasfilename(title="Имя новой папки для внутренней проверки")
        if folder:
            source, page, edit = self.source, self.number, self.edit
            self.run(lambda: export(source, page, edit.hidden, edit.box, lot, folder, formats, 96, True, snap),
                     lambda _: messagebox.showinfo("Экспорт", f"Для внутренней проверки\n{folder}"),
                     "Экспорт и проверка вектора…")


def main():
    root = tk.Tk()
    Studio(root)
    root.mainloop()


if __name__ == "__main__":
    main()
