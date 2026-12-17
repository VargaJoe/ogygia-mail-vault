"""Serve the packaged local UI on a separate origin for browser regressions."""
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import argparse


class UIHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(Path(__file__).resolve().parents[1] / "ogygia/static"), **kwargs)

    def do_GET(self):
        root = Path(__file__).resolve().parents[1]
        self.directory = str(root / "ogygia/static")
        if self.path.startswith("/mobile/"):
            self.directory = str(root / "mobile/www")
            self.path = self.path[len("/mobile"):]
        if self.path.startswith("/api/"):
            self.send_error(404)
            return
        if self.path.startswith("/static/"):
            self.path = self.path[len("/static"):]
        super().do_GET()

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8773)
    ThreadingHTTPServer(("127.0.0.1", parser.parse_args().port), UIHandler).serve_forever()
