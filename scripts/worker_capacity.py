"""Pick a conservative thread count per worker without multiplying worker RSS."""
import os
from pathlib import Path


def numbers(path):
    try:
        return [int(v) for v in Path(path).read_text().split()]
    except (OSError, ValueError):
        return []


def capacity():
    cpus = len(os.sched_getaffinity(0))
    quota = numbers('/sys/fs/cgroup/cpu.max')
    if not quota:
        quota = (numbers('/sys/fs/cgroup/cpu/cpu.cfs_quota_us') +
                 numbers('/sys/fs/cgroup/cpu/cpu.cfs_period_us'))
    if len(quota) == 2 and min(quota) > 0:
        cpus = min(cpus, quota[0] / quota[1])
    limit = (numbers('/sys/fs/cgroup/memory.max') or
             numbers('/sys/fs/cgroup/memory/memory.limit_in_bytes'))
    low_ram = limit and limit[0] < 768 * 1024 * 1024
    return 2 if cpus < 2 or low_ram else 4


if __name__ == '__main__':
    print(capacity())
