"""Test fakes, one module or sub-package per boundary (design section 10).

Imported as ``tests.fakes`` (for example ``from tests.fakes.clock import FakeClock``). There is no
``tests/__init__.py``: the suite runs as ``python -m pytest`` from the repository root, which puts the root on
``sys.path``, so ``tests`` resolves as a namespace package and this folder as a regular sub-package (ruling R-42).
"""
