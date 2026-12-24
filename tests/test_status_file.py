"""A message is not lost because the tray app or the settings window reads status.json right now."""
import threading
import time

from ipc import STATUS_PATH, read_status, write_status


def test_the_status_is_written_although_somebody_reads(runtime_dir):
    write_status({"errors": []})
    with open(STATUS_PATH, encoding="utf-8") as reader:
        threading.Timer(0.15, reader.close).start()
        write_status({"errors": ["disk full"]})
    assert read_status() == {"errors": ["disk full"]}


def test_the_reader_never_sees_an_empty_status(runtime_dir):
    write_status({"state": "running"})
    end = time.monotonic() + 1
    writer = threading.Thread(target=lambda: [write_status({"state": "running"}) for _ in iter(lambda: time.monotonic() < end, False)])
    writer.start()
    seen = [read_status() for _ in iter(lambda: time.monotonic() < end, False)]
    writer.join()
    assert seen and all(s == {"state": "running"} for s in seen)
