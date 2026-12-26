"""Capture actual Plan read dependencies; unknown or partial inputs fail confirmation closed."""

import asyncio
import hashlib
from dataclasses import replace

from omniassistant.contracts.plans import PlanInputs
from omniassistant.errors import ToolError
from omniassistant.services.workspace.read_only import ReadOnlyWorkspace


def workspace_key(workspace):
    return hashlib.sha256(workspace.input_identity.encode()).hexdigest()


class PlanningWorkspace(ReadOnlyWorkspace):
    def __init__(self, workspace):
        super().__init__(workspace)
        self.reads = {}
        self.listings = {}
        self.existence = {}
        self.error = None
        self.excluded = {}

    def remember(self, values, path, value):
        if len(values) >= 4096 and path not in values:
            self.error = "input_evidence_limit"
        elif path in values and values[path] != value:
            self.error = "inputs_changed_during_plan"
        else:
            values[path] = value

    async def read(self, path, limit):
        try:
            data = await super().read(path, limit)
        except (ToolError, OSError, TimeoutError):
            self.error = "input_unavailable"
            raise
        self.remember(self.reads, path, hashlib.sha256(data).hexdigest())
        return data

    async def search_read(self, path, limit):
        try:
            data = await self._workspace.read(path, limit)
        except ToolError as error:
            if error.code in {"file_too_large", "path_denied", "not_regular"}:
                self.remember(self.excluded, path, (limit, error.code))
            else:
                self.error = "input_unavailable"
            raise
        except (OSError, TimeoutError):
            self.error = "input_unavailable"
            raise
        self.remember(self.reads, path, hashlib.sha256(data).hexdigest())
        return data

    async def files(self, path):
        try:
            names, truncated = await super().files(path)
        except (ToolError, OSError, TimeoutError):
            self.error = "input_unavailable"
            raise
        if truncated:
            self.error = "input_listing_incomplete"
        self.remember(self.listings, path, tuple(sorted(names)))
        return names, truncated

    async def exists(self, path):
        try:
            value = await super().exists(path)
        except (ToolError, OSError, TimeoutError):
            self.error = "input_unavailable"
            raise
        self.remember(self.existence, path, value)
        return value

    def evidence(self):
        error = self.error
        if not self.reads and not self.listings and not self.existence:
            error = error or "no_input_evidence"
        return PlanInputs(
            workspace_key(self._workspace),
            tuple(self.reads.items()),
            tuple(self.listings.items()),
            tuple(self.existence.items()),
            error,
            tuple((path, limit, code) for path, (limit, code) in self.excluded.items()),
        )

    async def checkpoint(self, timeout_s):
        evidence = self.evidence()
        try:
            async with asyncio.timeout(timeout_s):
                reason = await verify_inputs(self._workspace, evidence)
        except TimeoutError:
            reason = "input_check_timeout"
        return replace(evidence, error=reason)


async def verify_inputs(workspace, evidence):
    if evidence.error:
        return evidence.error
    if workspace_key(workspace) != evidence.workspace:
        return "workspace_changed"
    try:
        for path, limit, expected in evidence.excluded:
            try:
                await workspace.read(path, limit)
            except ToolError as error:
                if error.code == expected:
                    continue
                return "input_exclusion_changed"
            return "input_exclusion_changed"
        for path, names in evidence.listings:
            current, truncated = await workspace.files(path)
            if truncated or tuple(sorted(current)) != names:
                return "input_listing_changed"
        for path, expected in evidence.reads:
            # Revalidation has a bounded file size even if an external process grew it.
            actual = hashlib.sha256(await workspace.read(path, 16 * 1024 * 1024)).hexdigest()
            if actual != expected:
                return "input_file_changed"
        for path, expected in evidence.existence:
            if await workspace.exists(path) != expected:
                return "input_existence_changed"
    except (ToolError, OSError, TimeoutError):
        return "input_unavailable"
    return None


class ConfirmedPlanWorkspace:
    """Revalidate once more immediately before the first model-requested mutation."""

    def __init__(self, workspace, verify):
        self._workspace = workspace
        self._verify = verify
        self._begun = False

    def __getattr__(self, name):
        return getattr(self._workspace, name)

    async def before_mutation(self):
        if not self._begun:
            await self._verify()
            self._begun = True

    async def write(self, *args, **kwargs):
        await self.before_mutation()
        return await self._workspace.write(*args, **kwargs)

    async def command(self, *args, **kwargs):
        await self.before_mutation()
        return await self._workspace.command(*args, **kwargs)
