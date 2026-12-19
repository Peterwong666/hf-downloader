from __future__ import annotations

import atexit
import os
import shutil
import tempfile

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist

try:
    from setuptools.command.bdist_wheel import bdist_wheel as _bdist_wheel
except ImportError:
    from wheel.bdist_wheel import bdist_wheel as _bdist_wheel

# SMB shares may remove ._* companions together with their main file while
# setuptools is recursively deleting a stale directory. Keep all generated
# intermediates on the local filesystem; wheel/sdist output remains in dist/.
_BUILD_ROOT = tempfile.mkdtemp(prefix="hf-downloader-build-")
atexit.register(shutil.rmtree, _BUILD_ROOT, ignore_errors=True)


def _is_apple_double(path: str) -> bool:
    return os.path.basename(path).startswith("._")


def _has_apple_double_component(path: str) -> bool:
    return any(part.startswith("._") for part in path.replace("\\", "/").split("/"))


class BuildPyWithoutAppleDouble(build_py):
    def find_package_modules(self, package: str, package_dir: str):
        modules = super().find_package_modules(package, package_dir)
        return [module for module in modules if not _is_apple_double(module[2])]

    def find_data_files(self, package: str, src_dir: str):
        files = super().find_data_files(package, src_dir)
        return [path for path in files if not _is_apple_double(path)]


def _remove_archive_sidecar(archive: str) -> None:
    sidecar = os.path.join(os.path.dirname(archive), f"._{os.path.basename(archive)}")
    try:
        os.unlink(sidecar)
    except FileNotFoundError:
        pass


class BdistWheelWithoutAppleDouble(_bdist_wheel):
    def run(self) -> None:
        previous_files = len(self.distribution.dist_files)
        super().run()
        for command, _, archive in self.distribution.dist_files[previous_files:]:
            if command == "bdist_wheel":
                _remove_archive_sidecar(archive)


class SdistWithoutAppleDouble(sdist):
    def make_distribution(self) -> None:
        base_dir = self.distribution.get_fullname()
        base_name = os.path.abspath(os.path.join(self.dist_dir, base_dir))
        files = [path for path in self.filelist.files if not _has_apple_double_component(path)]
        self.filelist.files = files

        with tempfile.TemporaryDirectory(prefix="sdist-", dir=_BUILD_ROOT) as stage_root:
            self.make_release_tree(os.path.join(stage_root, base_dir), files)
            archive_files = []
            if "tar" in self.formats:
                self.formats.append(self.formats.pop(self.formats.index("tar")))
            for archive_format in self.formats:
                archive = self.make_archive(
                    base_name,
                    archive_format,
                    root_dir=stage_root,
                    base_dir=base_dir,
                    owner=self.owner,
                    group=self.group,
                )
                archive_files.append(archive)
                self.distribution.dist_files.append(("sdist", "", archive))
                _remove_archive_sidecar(archive)
            self.archive_files = archive_files


setup(
    cmdclass={
        "bdist_wheel": BdistWheelWithoutAppleDouble,
        "build_py": BuildPyWithoutAppleDouble,
        "sdist": SdistWithoutAppleDouble,
    },
    options={
        "build": {"build_base": os.path.join(_BUILD_ROOT, "build")},
        "egg_info": {"egg_base": _BUILD_ROOT},
        "bdist_wheel": {"bdist_dir": os.path.join(_BUILD_ROOT, "wheel")},
    },
)
