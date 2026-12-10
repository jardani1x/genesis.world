"""Read-only host gates shared by bounded Living World workers."""
import os
import shutil
from pathlib import Path


def headroom():
    memory = next(int(line.split()[1]) / 1024 for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:'))
    thermal = Path('/sys/class/thermal/thermal_zone0/temp')
    return dict(available_mib=memory, load1=os.getloadavg()[0],
                temperature_c=int(thermal.read_text()) / 1000 if thermal.exists() else None,
                free_gib=shutil.disk_usage('.').free / 2**30)


def gate(reading=None):
    r = reading if reading is not None else headroom()
    if r['available_mib'] < 450 or r['load1'] > 6 or r['free_gib'] < 1 or (r['temperature_c'] is not None and r['temperature_c'] > 75):
        raise RuntimeError(f'Living World pressure stop: {r}')
    return r
