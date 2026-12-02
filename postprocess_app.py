"""Open a recorded capture without connecting to cameras or launching PID."""
import argparse
from pathlib import Path


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture',nargs='?',type=Path)
    args=parser.parse_args()
    from beamdiag.gui import create_application
    from beamdiag.postprocess_gui import PostprocessWindow
    app=create_application()
    window=PostprocessWindow(args.capture)
    window.show()
    return app.exec()


if __name__=='__main__':
    raise SystemExit(main())
