"""Tk folder dialog. Run in its own process so Tk owns the main thread."""
import sys


def select_directory(title):
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    try:
        if sys.platform == "win32":
            # A withdrawn owner can leave the native dialog behind the browser.
            # Map a transparent topmost owner before opening the modal dialog.
            root.title(title)
            root.geometry("1x1")
            root.attributes("-alpha", 0)
            root.attributes("-topmost", True)
            root.update()
            root.lift()
        else:
            root.withdraw()
        return filedialog.askdirectory(parent=root, title=title, mustexist=True) or ""
    finally:
        root.destroy()


if __name__ == "__main__":
    print(select_directory(sys.argv[1]))
