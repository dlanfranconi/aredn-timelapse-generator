import os
import tempfile
import unittest
from unittest.mock import patch

import requests

import fenetre.launch_workflow as launch_workflow


class FakeDownload:
    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=1):
        yield self.content

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FailingDownload(FakeDownload):
    """The mesh drops partway through a piece."""

    def __init__(self):
        super().__init__(b"partial")

    def iter_content(self, chunk_size=1):
        yield self.content
        raise requests.ConnectionError("mesh dropped")


class FailedSdPieceTest(unittest.TestCase):
    """A Reolink window split into several SD files is downloaded piece by
    piece, hidden from Past Launches until they are joined. If a later piece
    fails, no piece may stay hidden for good (that also made a scrub wait
    FINALIZE_WAIT_S), and the half-downloaded temp file must not stay on
    disk."""

    files = [
        {"name": "Mp4Record/a.mp4", "size": 5},
        {"name": "Mp4Record/b.mp4", "size": 6},
    ]
    context = {"host": "cam", "scheme": "http", "username": "u", "password": "p"}

    def tearDown(self):
        launch_workflow._finalizing_paths.clear()

    def download(self, download_path):
        return launch_workflow._reolink_download_files(
            self.context, {"vendor": "reolink"}, self.files, download_path
        )

    @patch("fenetre.launch_workflow.requests.request")
    def test_failed_piece_releases_finished_pieces_and_drops_temp(self, request):
        request.side_effect = [FakeDownload(b"first"), FailingDownload()]
        with tempfile.TemporaryDirectory() as temp_dir:
            download_path = os.path.join(temp_dir, "launch-1-cam1-sd.mp4")
            first = launch_workflow._download_path_for_index(download_path, 1, 2)
            with self.assertRaises(requests.ConnectionError):
                self.download(download_path)

            self.assertEqual(launch_workflow._finalizing_paths, set())
            self.assertEqual(os.listdir(temp_dir), [os.path.basename(first)])


if __name__ == "__main__":
    unittest.main()
