"""Run-owned workspace facade. Only the trusted workflow can replace its phase view."""


class PhasedWorkspace:
    def __init__(self, base):
        self.base = base
        self.current = base

    def __getattr__(self, name):
        return getattr(self.current, name)

    async def close(self):
        await self.base.close()
