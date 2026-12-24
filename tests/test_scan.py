"""Full scan: what ends up in the backup folder."""


def test_new_files_are_copied(backup):
    backup.write("a.txt", "one")
    backup.write("sub/b.txt", "two")
    backup.scan()
    assert (backup.dest / "a.txt").read_text() == "one"
    assert (backup.dest / "sub/b.txt").read_text() == "two"
    assert backup.errors == []


def test_deleted_file_goes_to_the_recycle_bin(backup):
    backup.write("a.txt", "one")
    gone = backup.write("sub/b.txt", "two")
    backup.scan()
    gone.unlink()
    backup.scan()
    assert not (backup.dest / "sub/b.txt").exists()
    assert backup.binned() == {"sub/b.txt": "two"}
