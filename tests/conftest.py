import os
import shutil
import tempfile
from pathlib import Path


_TEST_DATA_DIR = Path(tempfile.mkdtemp(prefix="icp-pytest-data-"))
os.environ["ICP_DATA_DIR"] = str(_TEST_DATA_DIR)


def pytest_sessionfinish(session, exitstatus):
    _ = session, exitstatus
    shutil.rmtree(_TEST_DATA_DIR)
