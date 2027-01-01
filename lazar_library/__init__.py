"""Deprecated compatibility imports; use :mod:`minerva` instead."""

import importlib
import importlib.abc
import importlib.util
import sys
import warnings
from collections.abc import Sequence
from importlib.machinery import ModuleSpec
from types import ModuleType
from typing import ClassVar

import minerva

warnings.warn(
    "lazar_library is deprecated; import minerva instead", DeprecationWarning, stacklevel=1
)
__path__ = minerva.__path__


class _Alias(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    _specs: ClassVar[dict[str, ModuleSpec | None]] = {}

    def find_spec(  # noqa: PLR0917  # The import finder protocol defines this signature.
        self, fullname: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        if not fullname.startswith("lazar_library."):
            return None
        original = "minerva." + fullname.removeprefix("lazar_library.")
        spec = importlib.util.find_spec(original)
        if spec is None:
            return None
        return importlib.util.spec_from_loader(
            fullname, self, is_package=spec.submodule_search_locations is not None
        )

    def create_module(self, spec: ModuleSpec) -> ModuleType:
        module = importlib.import_module("minerva." + spec.name.removeprefix("lazar_library."))
        self._specs[spec.name] = module.__spec__
        return module

    def exec_module(self, module: ModuleType) -> None:
        spec = module.__spec__
        if spec is None:
            raise ImportError("legacy module has no import specification")
        module.__spec__ = self._specs.pop(spec.name)


sys.meta_path.insert(0, _Alias())
