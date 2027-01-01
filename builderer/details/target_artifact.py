import os

from copy import deepcopy
from pathlib import Path
from typing import Dict, List, Optional

from builderer import Config
from builderer.details.as_iterator import str_iter
from builderer.details.naming import package_directories
from builderer.details.package import Package
from builderer.details.targets.apple_application import AppleApplication
from builderer.details.targets.cc_binary import CCBinary
from builderer.details.targets.cc_library import CCLibrary
from builderer.details.targets.cc_shared_library import CCSharedLibrary
from builderer.details.targets.copy_files import CopyFiles
from builderer.details.targets.metal_library import MetalLibrary
from builderer.details.targets.swift_binary import SwiftBinary
from builderer.details.targets.swift_library import SwiftLibrary
from builderer.details.targets.target import BuildTarget
from builderer.details.variable_expansion import resolve_conditionals
from builderer.details.workspace import Workspace

LIBRARY_NAMING_BY_PLATFORM = {
    "windows": ("", ".lib"),
    "linux": ("lib", ".a"),
    "macos": ("lib", ".a"),
    "ios": ("lib", ".a"),
    "emscripten": ("lib", ".a"),
}

SHARED_LIBRARY_NAMING_BY_PLATFORM = {
    "windows": ("", ".dll"),
    "linux": ("lib", ".so"),
    "macos": ("lib", ".dylib"),
}

BINARY_EXTENSION_BY_PLATFORM = {
    "windows": ".exe",
    "linux": "",
    "macos": "",
    "ios": "",
    "emscripten": "",
}


def _normalize_app_bundle_name(name: str) -> str:
    return name if name.endswith(".app") else f"{name}.app"


def _default_artifact_filename(config: Config, target: BuildTarget) -> str:
    if isinstance(target, (CCLibrary, SwiftLibrary)):
        prefix, extension = LIBRARY_NAMING_BY_PLATFORM[config.platform]
        return f"{prefix}{target.name}{extension}"
    if isinstance(target, CCSharedLibrary):
        if config.platform not in SHARED_LIBRARY_NAMING_BY_PLATFORM:
            raise ValueError(f"cc_shared_library is not supported on {config.platform}")
        prefix, extension = SHARED_LIBRARY_NAMING_BY_PLATFORM[config.platform]
        return f"{prefix}{target.name}{extension}"
    if isinstance(target, (CCBinary, SwiftBinary)):
        extension = BINARY_EXTENSION_BY_PLATFORM[config.platform]
        return f"{target.name}{extension}"
    if isinstance(target, AppleApplication):
        return _normalize_app_bundle_name(target.name)
    if isinstance(target, MetalLibrary):
        return f"{target.name}.metallib"
    raise TypeError(f"unsupported build target type '{type(target).__name__}'")


# Directory that holds a config's build outputs. An Xcode build_root is the
# .xcodeproj bundle itself, which Xcode owns, so its outputs go beside it instead
# (e.g. Out/build/macos-xcode.noindex).
def artifact_root(config) -> Path:
    build_root = Path(config.build_root)
    if build_root.suffix == ".xcodeproj":
        # Spotlight skips directories ending in ".noindex", the same convention
        # Xcode's own DerivedData uses (Build/Intermediates.noindex), so macOS
        # doesn't index every intermediate and product as it's written.
        return build_root.with_suffix(".noindex")
    return build_root


# <artifact root>/.artifacts/<arch>/<build_config>/<package>. Packages map to
# directories; the workspace-root package "." adds no directory.
def _package_artifact_root(config, package_name: str) -> Path:
    return artifact_root(config).joinpath(
        ".artifacts",
        str(config.architecture),
        str(config.build_config),
        package_name,
    )


def _default_artifact_subpath(config, package_name: str, target: BuildTarget) -> Path:
    return _package_artifact_root(config, package_name).joinpath(
        _default_artifact_filename(config, target)
    )


def get_target_artifact_subpath(config, package_name: str, target: BuildTarget) -> Path:
    output_path = resolve_conditionals(config=config, value=target.output_path)
    if output_path:
        return Path(output_path)
    return _default_artifact_subpath(config, package_name, target)


def get_target_artifact_filename(config, package_name: str, target: BuildTarget) -> str:
    return get_target_artifact_subpath(config, package_name, target).name


def _resolve_config_variant(
    config: Config, build_config: Optional[str], build_arch: Optional[str]
) -> Config:
    resolve_config = deepcopy(config)
    resolve_config.build_config = build_config or list(str_iter(config.build_config))[0]
    resolve_config.architecture = build_arch or list(str_iter(config.architecture))[0]
    return resolve_config


def get_target_artifact_path(
    workspace: Workspace,
    config: Config,
    package: Package,
    target: BuildTarget,
    build_config: Optional[str] = None,
    build_arch: Optional[str] = None,
) -> Path:
    if not isinstance(target, BuildTarget):
        raise TypeError(
            f"unsupported run target type '{type(target).__name__}' for package '{package.name}'"
        )
    resolve_config = _resolve_config_variant(config, build_config, build_arch)
    return workspace.root / get_target_artifact_subpath(
        resolve_config, package.name, target
    )


# Every file or bundle a target writes, relative to the workspace root. A
# header-only library builds nothing.
def _output_subpaths(
    workspace: Workspace, config: Config, package: Package, target
) -> List[Path]:
    if isinstance(target, CopyFiles):
        return [
            Path(dst) for _, dst in target.resolve_files(workspace, package, config)
        ]
    if not isinstance(target, BuildTarget):
        return []
    if isinstance(target, CCLibrary) and not target.srcs:
        return []
    return [get_target_artifact_subpath(config, package.name, target)]


# Fails generation when two targets would write the same file, or when one would
# land on a package's output directory. Paths compare case-insensitively, since
# macOS and Windows filesystems do. Checked per arch and build_config: an explicit
# output_path or output_dir without the arch in it is meant to be shared across
# architectures.
def check_artifact_collisions(workspace: Workspace, config: Config):
    package_names = {
        "/".join(parts) for parts in package_directories(workspace.packages)
    }
    for arch in str_iter(config.architecture):
        for build_config in str_iter(config.build_config):
            variant = _resolve_config_variant(config, build_config, arch)
            package_roots = {
                _package_artifact_root(variant, name): name for name in package_names
            }
            owners: Dict[str, str] = {}
            for package, target in workspace.targets:
                name = f"{package.name}:{target.name}"
                for path in _output_subpaths(workspace, variant, package, target):
                    key = os.path.normpath(path).casefold()
                    if key in owners:
                        raise ValueError(
                            f"targets '{owners[key]}' and '{name}' both produce "
                            f"'{path.as_posix()}' for {arch}/{build_config}"
                        )
                    owners[key] = name
                    if path in package_roots:
                        raise ValueError(
                            f"target '{name}' produces '{path.as_posix()}', which is "
                            f"where package directory '{package_roots[path]}' keeps "
                            f"its artifacts"
                        )
