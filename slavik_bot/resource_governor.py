"""Single-process admission for Kubik. MemAvailable already accounts for residents."""
from __future__ import annotations

import asyncio
import inspect
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

MAX_HEAVY_CONTAINERS = 2
MAX_HEAVY_MEDIA_RENDERS = 1
MAX_ACTIVE_PROJECTS = 8
MIN_MEM_AVAILABLE_BYTES = int(1.8 * 1024**3)
GIB = 1024**3


@dataclass(frozen=True, slots=True)
class ResourceClaim:
    ram_bytes: int = 0
    docker_slots: int = 0
    cpu_units: float = 0.0
    render_slots: int = 0


STEP_RESOURCE_PROFILES = {
    "interactive_repl": ResourceClaim(GIB, 1, 2.0),
    "project_repl": ResourceClaim(GIB, 1, 2.0),
    "media_render_ffmpeg": ResourceClaim(GIB, 0, 2.0, 1),
    "browser_session": ResourceClaim(GIB, 0, 1.0),
    "remote_api_wait": ResourceClaim(),
    "waiting_child": ResourceClaim(),
}


def mem_available():
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


@dataclass(slots=True)
class Resident:
    claim: ResourceClaim
    unload: object = None
    busy: object = None
    runtime_state_required: bool = False


class ResourceGovernor:
    def __init__(self, memory=mem_available):
        self.memory = memory
        self.admission_lock = asyncio.Lock()
        self.active = {}
        self.residents = {}
        self.changed = asyncio.Event()

    def _fits(self, claim):
        if not claim.ram_bytes and not claim.docker_slots and not claim.render_slots:
            return True
        active = list(self.active.values())
        slots = sum(r.claim.docker_slots for r in self.residents.values())
        return (slots + sum(a.docker_slots for a in active) + claim.docker_slots <= MAX_HEAVY_CONTAINERS
                and sum(a.render_slots for a in active) + claim.render_slots <= MAX_HEAVY_MEDIA_RENDERS
                and (not claim.ram_bytes or
                     self.memory() - sum(a.ram_bytes for a in active) - claim.ram_bytes >= MIN_MEM_AVAILABLE_BYTES))

    async def acquire(self, profile, *, wait=True, on_wait=None, evict=True):
        claim = STEP_RESOURCE_PROFILES[profile]
        token = object()
        while True:
            async with self.admission_lock:
                if self._fits(claim):
                    self.active[token] = claim
                    return token
                victim = next(((key, r) for key, r in self.residents.items()
                               if r.unload and not r.runtime_state_required and not r.busy()
                               and (claim.docker_slots or self.memory() < MIN_MEM_AVAILABLE_BYTES + claim.ram_bytes)), None)
                if victim and evict:
                    key, resident = victim
                    # reset_session calls drop_resident synchronously after the process exits.
                    await resident.unload()
                    self.drop_resident(key)
                    continue
                if not wait:
                    return None
                self.changed.clear()
            if on_wait:
                result = on_wait()
                if inspect.isawaitable(result):
                    await result
                on_wait = None
            try:
                await asyncio.wait_for(self.changed.wait(), 1)
            except TimeoutError:
                pass  # MemAvailable can change independently.

    async def materialize(self, token, key, *, unload=None, busy=None, runtime_state_required=False):
        async with self.admission_lock:
            claim = self.active[token]
            self.residents[key] = Resident(claim, unload, busy, runtime_state_required)
            self.active[token] = ResourceClaim(cpu_units=claim.cpu_units, render_slots=claim.render_slots)

    def drop_resident(self, key):
        self.residents.pop(key, None)
        self.changed.set()

    async def release(self, token):
        async with self.admission_lock:
            self.active.pop(token, None)
            self.changed.set()

    @asynccontextmanager
    async def use_resident(self, key):
        token = object()
        async with self.admission_lock:
            resident = self.residents.get(key)
            if resident:
                self.active[token] = ResourceClaim(cpu_units=resident.claim.cpu_units)
        try:
            yield
        finally:
            await self.release(token)

    @asynccontextmanager
    async def reserve(self, profile, **kwargs):
        token = await self.acquire(profile, **kwargs)
        try:
            yield token
        finally:
            if token is not None:
                await self.release(token)

    @asynccontextmanager
    async def browser_session(self):
        async with self.reserve("browser_session") as token:
            try:
                yield token
            finally:
                self.drop_resident(token)

    async def reconcile(self, sandbox):
        try:
            rc, out = await sandbox._docker("ps", "--filter", "label=slavik.scope_mode=project",
                                           "--format", "{{.Names}}")
        except (OSError, TimeoutError):
            return
        if not rc:
            async with self.admission_lock:
                for key in getattr(self, "_discovered", set()) - set(out.splitlines()):
                    self.drop_resident(key)
                self._discovered = set(out.splitlines())
                for name in out.splitlines():
                    if name:
                        self.residents.setdefault(name, Resident(STEP_RESOURCE_PROFILES["project_repl"]))
