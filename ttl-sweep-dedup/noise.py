"""Storage probe of the state volume (spec §8 step 0.2-0.3).

    python3 noise.py --probe

Prints one JSON line: O_DIRECT sequential read MiB/s and 4 KiB read latency of a probe
file, and whether a second RocksDB open of one store from another process is refused.
`PROBE_MIB` sets the file size, `STORAGE_LABEL` is echoed. The background burst (spec
§5.6) is not built in Phase 1a.
"""

import argparse
import json
import mmap
import os
import random
import statistics
import time
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context

from rocksdict import Rdict

MIB = 1024 * 1024
BLOCK = 4096
READS_4K = 200
PROBE_FILE = "probe.bin"
LOCK_DB = "lockdb"


def write_file(path: str, mib: int) -> None:
    """`mib` MiB of random bytes at `path`, fsynced."""
    block = os.urandom(MIB)
    with open(path, "wb") as fh:
        for _ in range(mib):
            fh.write(block)
        fh.flush()
        os.fsync(fh.fileno())


def probe(directory: str, mib: int) -> dict:
    """Sequential MiB/s and 4 KiB latency (ms) of O_DIRECT reads of a `mib` MiB file in
    `directory`. The file is written on the first call only; its pages are dropped
    before every read."""
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, PROBE_FILE)
    if not os.path.exists(path) or os.path.getsize(path) != mib * MIB:
        write_file(path, mib)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECT)
    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    # O_DIRECT needs page-aligned buffers; anonymous mmap memory is.
    big = mmap.mmap(-1, MIB)
    start = time.perf_counter()
    for i in range(mib):
        os.preadv(fd, [big], i * MIB)
    seq_s = time.perf_counter() - start
    small = mmap.mmap(-1, BLOCK)
    latencies = []
    for _ in range(READS_4K):
        offset = random.randrange(mib * MIB // BLOCK) * BLOCK
        t0 = time.perf_counter()
        os.preadv(fd, [small], offset)
        latencies.append((time.perf_counter() - t0) * 1000)
    os.close(fd)
    cuts = statistics.quantiles(latencies, n=100)
    return {
        "probe_mib": mib,
        "seq_read_mib_s": round(mib / seq_s, 2),
        "read_4k_p50_ms": round(cuts[49], 3),
        "read_4k_p99_ms": round(cuts[98], 3),
    }


def try_open(path: str) -> str:
    """Open the store at `path`; the error text, or `opened`."""
    try:
        Rdict(path).close()
    except Exception as exc:
        return str(exc)
    return "opened"


def lock_test(directory: str) -> dict:
    """Hold a RocksDB store open here and open it again from a spawned process."""
    path = os.path.join(directory, LOCK_DB)
    db = Rdict(path)
    with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as pool:
        error = pool.submit(try_open, path).result()
    db.close()
    return {"second_open_refused": "lock" in error.lower(), "second_open": error}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--probe", action="store_true", required=True)
    parser.parse_args()
    state_path = os.path.realpath(os.environ["Quix__Deployment__State__Path"])
    directory = os.path.join(state_path, ".probe")
    result = {
        "label": os.environ.get("STORAGE_LABEL", ""),
        **probe(directory, int(os.environ.get("PROBE_MIB", "256"))),
        **lock_test(directory),
    }
    print(json.dumps(result))


if __name__ == "__main__":
    main()
