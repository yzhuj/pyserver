from pathlib import Path
from PyServer import App

app = App(Path(__file__).parent / "web")
count = 0
app.publish("count", count)


@app.api
def increment():
    global count
    count += 1
    app.publish("count", count)
    app.emit("log", f"Count increased to {count}")
    return count


if __name__ == "__main__":
    app.run()
