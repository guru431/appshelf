"""Include a prebuilt extension only in a platform-specific wheel."""
from pathlib import Path

from setuptools import Distribution, setup


class AppShelfDistribution(Distribution):
    def has_ext_modules(self):
        return any((Path(__file__).parent / "appshelf" / name).is_file()
                   for name in ("_appshelf.abi3.so", "_appshelf.pyd"))


setup(distclass=AppShelfDistribution)
