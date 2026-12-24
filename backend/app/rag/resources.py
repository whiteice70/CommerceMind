"""Memory-pressure resource protection for offline evaluation and imports.

The guard samples host memory with an injectable probe. Sustained pressure
(available memory below the floor or long-lived swap growth) enters a
protected mode that stops background retrieval evaluation, shrinks the set of
evaluation run combinations and limits large import batches. OOM events are
counted, and the guard records swap/available peaks for the fault report. It
never kills processes, touches volumes or modifies host settings.
"""
from __future__ import annotations

import ctypes
import os
import sys
from dataclasses import dataclass
from typing import Any, Callable, Sequence


class ResourcePressureError(RuntimeError):
    code = "RESOURCE_PRESSURE"


@dataclass(frozen=True)
class MemorySample:
    total_mb: int
    available_mb: int
    swap_used_mb: int
    oom_count: int = 0


def _windows_memory_sample() -> MemorySample:
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx failed")
    mib = 1024 * 1024
    total_phys = int(status.ullTotalPhys // mib)
    avail_phys = int(status.ullAvailPhys // mib)
    page_used = int((status.ullTotalPageFile - status.ullAvailPageFile) // mib)
    phys_used = max(total_phys - avail_phys, 0)
    swap_used = max(page_used - phys_used, 0)
    return MemorySample(
        total_mb=total_phys, available_mb=avail_phys, swap_used_mb=swap_used
    )


def _linux_memory_sample() -> MemorySample:
    values: dict[str, int] = {}
    with open("/proc/meminfo", encoding="ascii") as handle:
        for line in handle:
            if ":" not in line:
                continue
            key, _, rest = line.partition(":")
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                values[key] = int(parts[0])
    total_kb = values.get("MemTotal", 0)
    available_kb = values.get("MemAvailable")
    if available_kb is None:
        available_kb = (
            values.get("MemFree", 0)
            + values.get("Buffers", 0)
            + values.get("Cached", 0)
        )
    swap_total = values.get("SwapTotal", 0)
    swap_free = values.get("SwapFree", 0)
    return MemorySample(
        total_mb=total_kb // 1024,
        available_mb=available_kb // 1024,
        swap_used_mb=max(swap_total - swap_free, 0) // 1024,
    )


def default_memory_probe() -> MemorySample:
    """Best-effort host memory reading; missing sources report no pressure."""
    try:
        if os.path.exists("/proc/meminfo"):
            return _linux_memory_sample()
        if sys.platform == "win32":
            return _windows_memory_sample()
    except Exception:  # noqa: BLE001 - probe failure must never crash requests
        pass
    return MemorySample(total_mb=0, available_mb=1_000_000, swap_used_mb=0)


class ResourceGuard:
    """Deterministic pressure guard shared by evaluation and imports."""

    PRESSURE_MODES = ("es_only", "vector_only")

    def __init__(
        self,
        *,
        probe: Callable[[], MemorySample] | None = None,
        available_floor_mb: int = 2048,
        sustained_samples: int = 3,
        recovery_samples: int = 2,
        swap_growth_mb: int = 512,
        max_import_rows: int = 500,
        pressure_import_rows: int = 50,
    ) -> None:
        for name, value, low, high in (
            ("available_floor_mb", available_floor_mb, 64, 1_000_000),
            ("sustained_samples", sustained_samples, 1, 100),
            ("recovery_samples", recovery_samples, 1, 100),
            ("swap_growth_mb", swap_growth_mb, 1, 10_000_000),
            ("max_import_rows", max_import_rows, 1, 100_000),
            ("pressure_import_rows", pressure_import_rows, 1, 100_000),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f"{name} is out of range")
        if pressure_import_rows > max_import_rows:
            raise ValueError("pressure_import_rows must not exceed max_import_rows")
        self._probe = probe or default_memory_probe
        self._floor = available_floor_mb
        self._sustained = sustained_samples
        self._recovery = recovery_samples
        self._swap_growth = swap_growth_mb
        self._max_import = max_import_rows
        self._pressure_import = pressure_import_rows
        self._pressured = False
        self._pressure_count = 0
        self._normal_count = 0
        self._samples = 0
        self._last: MemorySample | None = None
        self._baseline_swap_mb: int | None = None
        self._swap_peak_mb = 0
        self._available_min_mb: int | None = None
        self._oom_count = 0
        self._actions: dict[str, int] = {
            "enter_pressure": 0,
            "exit_pressure": 0,
            "stop_background_evaluation": 0,
            "limit_imports": 0,
            "reduce_eval_modes": 0,
            "oom_events": 0,
            "imports_limited": 0,
        }

    @property
    def pressured(self) -> bool:
        return self._pressured

    @property
    def oom_count(self) -> int:
        return self._oom_count

    def observe(self) -> MemorySample:
        sample = self._probe()
        if not isinstance(sample, MemorySample):
            raise TypeError("memory probe must return MemorySample")
        self._samples += 1
        self._last = sample
        if self._baseline_swap_mb is None:
            self._baseline_swap_mb = sample.swap_used_mb
        self._swap_peak_mb = max(self._swap_peak_mb, sample.swap_used_mb)
        if self._available_min_mb is None:
            self._available_min_mb = sample.available_mb
        else:
            self._available_min_mb = min(self._available_min_mb, sample.available_mb)
        if sample.oom_count > self._oom_count:
            self._oom_mark(sample.oom_count - self._oom_count)

        low_available = sample.available_mb < self._floor
        swap_growing = (
            sample.swap_used_mb - self._baseline_swap_mb >= self._swap_growth
        )
        if low_available or swap_growing:
            self._pressure_count += 1
            self._normal_count = 0
            if self._pressure_count >= self._sustained and not self._pressured:
                self._pressured = True
                self._actions["enter_pressure"] += 1
                self._actions["stop_background_evaluation"] += 1
                self._actions["limit_imports"] += 1
                self._actions["reduce_eval_modes"] += 1
        else:
            self._normal_count += 1
            self._pressure_count = 0
            if self._pressured and self._normal_count >= self._recovery:
                self._pressured = False
                self._actions["exit_pressure"] += 1
        return sample

    def note_oom(self, source: str = "cuda_oom") -> None:
        if not isinstance(source, str) or not source:
            source = "cuda_oom"
        self._oom_mark(1)

    def _oom_mark(self, count: int) -> None:
        if count <= 0:
            return
        self._oom_count += count
        self._actions["oom_events"] += count

    def check_import_size(self, size: int) -> int:
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError("import size is invalid")
        limit = self.import_limit(size)
        if size > limit:
            self._actions["imports_limited"] += 1
            raise ResourcePressureError(
                f"import batch of {size} rows exceeds the current resource limit of {limit}"
            )
        return limit

    def note_import_limited(self) -> None:
        self._actions["imports_limited"] += 1

    def import_limit(self, requested: int) -> int:
        if isinstance(requested, bool) or not isinstance(requested, int) or requested < 0:
            raise ValueError("requested import size is invalid")
        cap = self._pressure_import if self._pressured else self._max_import
        return min(requested, cap)

    def allowed_eval_modes(self, modes: Sequence[str]) -> tuple[str, ...]:
        values = tuple(str(mode) for mode in modes)
        if not self._pressured:
            return values
        allowed = tuple(mode for mode in values if mode in self.PRESSURE_MODES)
        if not allowed:
            allowed = values[:1]
        self._actions["reduce_eval_modes"] += 1
        return allowed

    def evaluation_should_stop(self) -> bool:
        return self._pressured

    def snapshot(self) -> dict[str, Any]:
        last = self._last
        return {
            "state": "pressure" if self._pressured else "normal",
            "pressured": self._pressured,
            "samples": self._samples,
            "sustained_samples": self._sustained,
            "recovery_samples": self._recovery,
            "available_floor_mb": self._floor,
            "swap_growth_mb": self._swap_growth,
            "max_import_rows": self._max_import,
            "pressure_import_rows": self._pressure_import,
            "current_import_limit": (
                self._pressure_import if self._pressured else self._max_import
            ),
            "allowed_modes_under_pressure": list(self.PRESSURE_MODES),
            "swap_peak_mb": self._swap_peak_mb,
            "swap_baseline_mb": self._baseline_swap_mb or 0,
            "available_min_mb": self._available_min_mb,
            "oom_count": self._oom_count,
            "actions": dict(self._actions),
            "last_sample": (
                {
                    "total_mb": last.total_mb,
                    "available_mb": last.available_mb,
                    "swap_used_mb": last.swap_used_mb,
                    "oom_count": last.oom_count,
                }
                if last is not None
                else None
            ),
        }
