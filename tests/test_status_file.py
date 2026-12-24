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


def test_a_file_that_seems_to_be_gone_for_a_moment(runtime_dir, monkeypatch):
    """os.stat is refused while the old file waits to be deleted."""
    write_status({"state": "running"})
    monkeypatch.setattr("pathlib.Path.exists", lambda path, **kwargs: False)
    assert read_status() == {"state": "running"}


def test_no_status_yet(runtime_dir):
    assert read_status() == {}


def test_the_reader_never_sees_an_empty_status(runtime_dir):
    """Far more often than in use (every few seconds), but with a pause: without one nobody else gets a turn."""
    write_status({"state": "running"})
    end = time.monotonic() + 1

    def write():
        while time.monotonic() < end:
            write_status({"state": "running"})
            time.sleep(0.005)

    writer = threading.Thread(target=write)
    writer.start()
    seen = []
    while time.monotonic() < end:
        seen.append(read_status())
        time.sleep(0.005)
    writer.join()
    assert len(seen) > 5 and all(s == {"state": "running"} for s in seen)
