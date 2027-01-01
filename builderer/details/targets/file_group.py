import os

from pathlib import Path
from typing import Dict, Iterator, List, Tuple, Union

from builderer import Config, ConditionalValue
from builderer.details.targets.target import (
    PreBuildTarget,
    RepositoryTarget,
    Target,
)
from builderer.details.variable_expansion import resolve_conditionals


# A declaration-only target: globbed files whose layout is preserved relative to
# strip_prefix when a consumer (apple_application, copy_files) copies them. Emits no
# build-system target of its own; consumers read its (src, dst) pairs. Conditionals,
# globbing, and deps (e.g. a generate_files source) work via the usual machinery.
class FileGroup(Target):
    def __init__(
        self,
        *,
        srcs: list = [],
        strip_prefix: Union[str, ConditionalValue] = "",
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.srcs = srcs
        # Stripped from each source to form its destination; defaults to the package
        # root (strips nothing). Expanded but not globbed, matched via relpath.
        self.strip_prefix = strip_prefix

    def get_file_path_fields(self) -> Iterator[Tuple[str, list]]:
        if self.srcs:
            yield "source", self.srcs

    # (src, dst) per source matched for config, dst = src relative to strip_prefix
    # (POSIX). srcs/strip_prefix are already expanded+globbed in the same frame, so dst
    # is computed here once, build-system-agnostically. Errors if src escapes strip_prefix.
    def resource_destinations(self, config: Config) -> List[Tuple[str, str]]:
        # An Optional that doesn't match leaves strip_prefix unset
        strip_prefix = resolve_conditionals(config, self.strip_prefix) or ""
        strip_root = os.path.normpath(Path(self.workspace_root) / strip_prefix)
        results: List[Tuple[str, str]] = []
        for src in resolve_conditionals(config, self.srcs):
            dst = Path(os.path.relpath(src, strip_root)).as_posix()
            if dst == ".." or dst.startswith("../"):
                raise ValueError(
                    f"file_group '{self.name}': '{src}' is not under "
                    f"strip_prefix '{strip_prefix}'"
                )
            results.append((src, dst))
        return results


FileGroup.allowed_deps_types = (RepositoryTarget, PreBuildTarget)


# The (src, dst) pairs of every file_group in labels, a field of target, sorted by
# dst. Raises on a destination collision, naming both sources.
def merge_file_groups(
    workspace, package, target: Target, labels: List[str], config: Config
) -> List[Tuple[str, str]]:
    dst_to_src: Dict[str, str] = {}
    for label in labels:
        _, file_group = workspace.find_target(label, package)
        if not isinstance(file_group, FileGroup):
            raise ValueError(
                f"{type(target).__name__} '{target.name}' entry '{label}' must "
                f"reference a file_group target"
            )
        for src, dst in file_group.resource_destinations(config):
            existing = dst_to_src.get(dst)
            if existing is not None and existing != src:
                raise ValueError(
                    f"{type(target).__name__} '{target.name}' collision at "
                    f"'{dst}': '{existing}' and '{src}' both map there"
                )
            dst_to_src[dst] = src
    return sorted(((src, dst) for dst, src in dst_to_src.items()), key=lambda p: p[1])
