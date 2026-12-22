import argparse
import logging
import os
from threading import Event, Thread

from waitress import serve

from resume_automation.studio.app import create_app
from resume_automation.studio.config import Settings
from resume_automation.studio.worker import serve_worker


def main():
    parser = argparse.ArgumentParser(description="Serve the Coforge resume converter")
    parser.add_argument("mode", choices=["serve", "web", "worker"], nargs="?", default="serve")
    parser.add_argument("--host", default=os.getenv("STUDIO_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("STUDIO_PORT", "8000")))
    args = parser.parse_args()
    settings = Settings.load()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    stop = Event()
    thread = None
    if args.mode != "web":
        if not settings.template.is_file():
            parser.error("The configured Word template is missing.")
    try:
        if args.mode == "worker":
            serve_worker(settings, stop)
        else:
            app = create_app(settings)
            if args.mode == "serve":
                thread = Thread(target=serve_worker, args=(settings, stop), daemon=True)
                thread.start()
            serve(
                app,
                host=args.host,
                port=args.port,
                threads=8,
                max_request_body_size=settings.body_limit,
                expose_tracebacks=False,
            )
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if thread:
            thread.join(timeout=2)


if __name__ == "__main__":
    main()
