import posixpath

from typing import List, Tuple, Union

from builderer import Config, ConditionalValue
from builderer.details.targets.file_group import FileGroup, merge_file_groups
from builderer.details.targets.target import BuildTarget
from builderer.details.variable_expansion import resolve_conditionals


# Copies file_groups into output_dir during the native build. Building a binary or
# shared library also brings the copies it transitively depends on up to date.
class CopyFiles(BuildTarget):
    def __init__(
        self,
        *,
        files: list,
        output_dir: Union[str, ConditionalValue],
        deps: list = [],
        **kwargs,
    ):
        super().__init__(deps=[*files, *deps], **kwargs)
        # file_group target labels, also folded into deps above
        self.files = files
        self.output_dir = output_dir

    def resolve_output_dir(self, config: Config) -> str:
        return resolve_conditionals(config, self.output_dir)

    # Merged (src, dst) pairs from the referenced file_groups. dst includes
    # output_dir, so like an output_path it is relative to the workspace root.
    def resolve_files(
        self, workspace, package, config: Config
    ) -> List[Tuple[str, str]]:
        output_dir = self.resolve_output_dir(config)
        return [
            (src, posixpath.join(output_dir, dst))
            for src, dst in merge_file_groups(
                workspace, package, self, self.files, config
            )
        ]


# Everything copied comes from a file_group, which declares where its files come from.
CopyFiles.allowed_deps_types = (FileGroup,)
