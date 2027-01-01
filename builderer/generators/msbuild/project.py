import os
from pathlib import Path
from typing import Dict, List, Tuple, Union
from xml.dom.minidom import Node, Document, Element

from builderer import Config
from builderer.details.as_iterator import str_scalar
from builderer.details.target_artifact import get_target_artifact_subpath
from builderer.details.package import Package
from builderer.details.targets.cc_binary import CCBinary
from builderer.details.targets.cc_library import CCLibrary
from builderer.details.targets.cc_shared_library import CCSharedLibrary
from builderer.details.targets.copy_files import CopyFiles
from builderer.details.targets.target import BuildTarget
from builderer.details.variable_expansion import bake_variants, resolve_conditionals
from builderer.details.workspace import Workspace
from builderer.generators.msbuild.settings import (
    CL_SWITCHES,
    DEBUG_RUNTIME_LIBRARIES,
    DEFAULT_COMPILE_SETTINGS,
    DEFAULT_LINK_SETTINGS,
    LINK_SWITCHES,
    PROJECT_LINK_PROPERTIES,
    map_flags,
    switches_for,
)
from builderer.generators.msbuild.utils import (
    as_msft_path,
    make_guid,
    msbuild_escape,
    msvc_file_rule,
)
from builderer.generators.msbuild.version import VisualStudioVersion

# Parent nodes that support appendChild in xml.dom.minidom stubs
ParentNode = Union[Document, Element]


def owner_doc(xnode: Node) -> Document:
    if isinstance(xnode, Document):
        return xnode
    else:
        assert xnode.ownerDocument
        return xnode.ownerDocument


def append_comment(xparent: ParentNode, value: str):
    xparent.appendChild(owner_doc(xparent).createComment(value))


def append_text(xparent: Element, value: str) -> Node:
    xtext = owner_doc(xparent).createTextNode(value)
    xparent.appendChild(xtext)
    return xtext


def append_element(xparent: ParentNode, name: str) -> Element:
    xelement = owner_doc(xparent).createElement(name)
    xparent.appendChild(xelement)
    return xelement


def append_text_element(xparent: ParentNode, name: str, value: str) -> Element:
    xelement = append_element(xparent, name)
    append_text(xelement, value)
    return xelement


def write_xml_to_path(xdoc, path: Path):
    # Generate new XML file contents...
    new_xml = xdoc.toprettyxml(indent="  ", newl="\n", encoding="utf-8")
    # Check if previous version matches and early exit to avoid bumping timestamps unnecessarily...
    try:
        with path.open("rb") as f:
            old_xml = f.read()
        if old_xml == new_xml:
            return
    except FileNotFoundError:
        pass
    # Write new XML contents if needed...
    with path.open("wb") as f:
        f.write(new_xml)


def get_project_guid(target: BuildTarget):
    return make_guid(os.path.join(target.workspace_root, target.name))


def get_project_root(config: Config, target: BuildTarget):
    return Path(config.build_root).joinpath(target.workspace_root)


def get_project_to_target(config: Config, target: BuildTarget):
    return Path(os.path.relpath(target.root, get_project_root(config, target)))


def get_vcxproj_path(config: Config, target: BuildTarget):
    return get_project_root(config, target).joinpath(f"{target.name}.vcxproj")


def get_filters_path(config: Config, target: BuildTarget):
    return get_project_root(config, target).joinpath(f"{target.name}.vcxproj.filters")


class MsBuildProject:
    CHARACTER_SET = "Unicode"

    def __init__(
        self,
        config: Config,
        workspace: Workspace,
        package: Package,
        target: BuildTarget,
        version: VisualStudioVersion,
    ):
        self.version = version
        self.base_config = config
        self.workspace = workspace
        self.package = package
        self.target = target
        self.project_root = get_project_root(config, target)
        self.target_root = get_project_to_target(config, target)
        self.vcxproj_path = get_vcxproj_path(config, target)
        self.filters_path = get_filters_path(config, target)
        self.project_guid = get_project_guid(target)
        self.build_configs = bake_variants(self.base_config)

    def __call__(self):
        self.project_root.mkdir(parents=True, exist_ok=True)
        self.generate_project()
        self.generate_filters()

    def generate_project(self):
        xdoc = Document()
        append_comment(xdoc, "Generated Automatically by Builderer")
        self._append_project(xdoc)
        write_xml_to_path(xdoc, self.vcxproj_path)

    def generate_filters(self):
        xdoc = Document()
        xproj = append_element(xdoc, "Project")
        xproj.setAttribute("ToolsVersion", self.version.filters_tools_version_str)
        xproj.setAttribute(
            "xmlns", "http://schemas.microsoft.com/developer/msbuild/2003"
        )
        # build lists for files and filters
        all_files = sorted(
            [
                Path(file)
                for _, files in self.target.get_file_path_fields()
                for file in files
            ]
        )
        if not all_files:
            return
        common_dir = Path(os.path.commonpath(all_files))
        filter_dirs = sorted(
            {
                dir
                for file in all_files
                for dir in Path(os.path.relpath(file, common_dir)).parents
                if dir != Path(".")
            }
        )
        # filters
        xgroup = append_element(xproj, "ItemGroup")
        for filter in filter_dirs:
            xfilter = append_element(xgroup, "Filter")
            xfilter.setAttribute("Include", as_msft_path(filter))
        # files
        xgroup = append_element(xproj, "ItemGroup")
        for file in all_files:
            xfile = append_element(xgroup, msvc_file_rule(file))
            xfile.setAttribute(
                "Include", as_msft_path(os.path.relpath(file, self.project_root))
            )
            append_text_element(
                xfile, "Filter", as_msft_path(os.path.relpath(file.parent, common_dir))
            )
        # write
        write_xml_to_path(xdoc, self.filters_path)

    @property
    def configuration_type(self):
        if isinstance(self.target, CCLibrary):
            # If no source files, use empty string to represent header-only library
            return "StaticLibrary" if self.target.srcs else ""
        elif isinstance(self.target, CCSharedLibrary):
            return "DynamicLibrary"
        elif isinstance(self.target, CCBinary):
            return "Application"
        elif isinstance(self.target, CopyFiles):
            return "Utility"
        else:
            raise RuntimeError("Unsupported target type")

    @property
    def requires_comnpiling(self):
        return isinstance(self.target, (CCLibrary, CCBinary, CCSharedLibrary))

    @property
    def requires_linking(self):
        return isinstance(self.target, (CCBinary, CCSharedLibrary))

    ### vcxproj support

    def _append_project_configurations(self, xparent: ParentNode):
        xgroup = append_element(xparent, "ItemGroup")
        xgroup.setAttribute("Label", "ProjectConfigurations")
        for config in self.build_configs:
            xprojconfig = append_element(xgroup, "ProjectConfiguration")
            xprojconfig.setAttribute(
                "Include", f"{config.build_config}|{config.architecture}"
            )
            xconfig = append_element(xprojconfig, "Configuration")
            append_text(xconfig, str_scalar(config.build_config))
            xplatform = append_element(xprojconfig, "Platform")
            append_text(xplatform, str_scalar(config.architecture))

    def _append_globals(self, xparent: ParentNode):
        xgroup = append_element(xparent, "PropertyGroup")
        xgroup.setAttribute("Label", "Globals")
        append_text_element(
            xgroup, "VCProjectVersion", self.version.vc_project_version_str
        )
        append_text_element(xgroup, "ProjectGuid", self.project_guid)
        append_text_element(xgroup, "UseMultiToolTask", "true")
        append_text_element(xgroup, "EnforceProcessCountAcrossBuilds", "true")
        # Visual Studio can't see what the copy target reads, so without this it
        # considers the project up to date and never copies a changed file
        if isinstance(self.target, CopyFiles):
            append_text_element(xgroup, "DisableFastUpToDateCheck", "true")

    def _append_dependencies(self, xparent: ParentNode):
        # Only linked targets carry edges, referencing their full transitive lib
        # closure: a static lib links nothing, so the linked target alone must list
        # every .lib to link.
        if not isinstance(self.target, (CCBinary, CCSharedLibrary)):
            return
        deps = [
            dep
            for _, dep in self.workspace.all_dependencies(self.package, self.target)
            if isinstance(dep, BuildTarget)
        ]
        if not deps:
            return
        xgroup = append_element(xparent, "ItemGroup")
        append_comment(xgroup, "deps")
        for dep in deps:
            xref = append_element(xgroup, "ProjectReference")
            xref.setAttribute(
                "Include",
                as_msft_path(
                    os.path.relpath(
                        get_vcxproj_path(self.base_config, dep), self.project_root
                    )
                ),
            )
            # The import library is linked; the DLL stays at its own output path
            if isinstance(dep, CCSharedLibrary):
                append_text_element(xref, "Private", "false")

    def _append_source_files(
        self, xparent: ParentNode, group_name: str, files: List[str]
    ):
        xgroup = append_element(xparent, "ItemGroup")
        append_comment(xgroup, group_name)

        for file in files:
            file_rule = msvc_file_rule(Path(file))
            xitem = append_element(xgroup, file_rule)
            xitem.setAttribute(
                "Include", as_msft_path(os.path.relpath(file, self.project_root))
            )

    def _output_dir(self, config: Config) -> Path:
        if isinstance(self.target, CopyFiles):
            return Path(self.target.resolve_output_dir(config))
        return get_target_artifact_subpath(
            config=config, package_name=self.package.name, target=self.target
        ).parent

    # An escaped path relative to the project directory
    def _project_path(self, path: Union[str, Path]) -> str:
        return msbuild_escape(as_msft_path(os.path.relpath(path, self.project_root)))

    def _append_config_properties(self, xparent: ParentNode, config: Config):
        xgroup = append_element(xparent, "PropertyGroup")
        xgroup.setAttribute(
            "Condition",
            f"'$(Configuration)|$(Platform)'=='{config.build_config}|{config.architecture}'",
        )
        xgroup.setAttribute("Label", "Configuration")
        append_text_element(xgroup, "ConfigurationType", self.configuration_type)
        if self.requires_comnpiling:
            runtime = self._compile_properties(config)[0].get("RuntimeLibrary")
            append_text_element(
                xgroup,
                "UseDebugLibraries",
                "true" if runtime in DEBUG_RUNTIME_LIBRARIES else "false",
            )
        append_text_element(xgroup, "PlatformToolset", self.version.platform_toolset)
        append_text_element(xgroup, "CharacterSet", self.CHARACTER_SET)
        append_text_element(
            xgroup,
            "OutDir",
            f"$(ProjectDir)\\{self._project_path(self._output_dir(config))}\\",
        )
        append_text_element(
            xgroup,
            "IntDir",
            "$(ProjectDir)\\.obj\\$(MSBuildProjectName)\\$(Platform)-$(Configuration)\\",
        )

    def _append_local_app_data_platform(self, xparent: ParentNode, config: Config):
        xsheet = append_element(xparent, "ImportGroup")
        xsheet.setAttribute("Label", "PropertySheets")
        xsheet.setAttribute(
            "Condition",
            f"'$(Configuration)|$(Platform)'=='{config.build_config}|{config.architecture}'",
        )
        xprop = append_element(xsheet, "Import")
        xprop.setAttribute(
            "Project", "$(UserRootDir)\\Microsoft.Cpp.$(Platform).user.props"
        )
        xprop.setAttribute(
            "Condition",
            "exists('$(UserRootDir)\\Microsoft.Cpp.$(Platform).user.props')",
        )
        xprop.setAttribute("Label", "LocalAppDataPlatform")

    def _append_output_properties(self, xparent: ParentNode, config: Config):
        # MSBuild writes $(OutDir)$(TargetName)$(TargetExt); name it after the
        # artifact path so it lands exactly where the artifact is expected. This
        # group must follow Microsoft.Cpp.props, which assigns TargetExt from
        # ConfigurationType unconditionally.
        if not self.configuration_type or isinstance(self.target, CopyFiles):
            return
        artifact_subpath = get_target_artifact_subpath(
            config=config, package_name=self.package.name, target=self.target
        )
        xgroup = append_element(xparent, "PropertyGroup")
        xgroup.setAttribute(
            "Condition",
            f"'$(Configuration)|$(Platform)'=='{config.build_config}|{config.architecture}'",
        )
        append_text_element(xgroup, "TargetName", msbuild_escape(artifact_subpath.stem))
        append_text_element(
            xgroup, "TargetExt", msbuild_escape(artifact_subpath.suffix)
        )

    def _append_config_definition_group(self, xparent: ParentNode, config: Config):
        xgroup = append_element(xparent, "ItemDefinitionGroup")
        xgroup.setAttribute(
            "Condition",
            f"'$(Configuration)|$(Platform)'=='{config.build_config}|{config.architecture}'",
        )
        if self.requires_comnpiling:
            self._append_compile_config(xgroup, config=config)
        if self.requires_linking:
            self._append_link_config(xgroup, config=config)

    def _compile_properties(self, config: Config) -> Tuple[Dict[str, str], List[str]]:
        assert isinstance(self.target, (CCLibrary, CCBinary, CCSharedLibrary))
        flags = [
            *resolve_conditionals(config=config, value=self.target.c_flags),
            *resolve_conditionals(config=config, value=self.target.cxx_flags),
        ]
        properties = DEFAULT_COMPILE_SETTINGS.copy()
        properties["ObjectFileName"] = "$(IntDir)%(Directory)"
        # Defines...
        defines = [
            *resolve_conditionals(config=config, value=self.target.private_defines)
        ]
        if isinstance(self.target, (CCLibrary, CCSharedLibrary)):
            defines.extend(
                resolve_conditionals(config=config, value=self.target.public_defines)
            )
        defines.extend(
            [
                define
                for _, dep_target in self.workspace.all_dependencies(
                    self.package, self.target
                )
                if isinstance(dep_target, (CCLibrary, CCSharedLibrary))
                for define in resolve_conditionals(
                    config=config, value=dep_target.public_defines
                )
            ]
        )
        properties["PreprocessorDefinitions"] = ";".join(defines)
        # Header search paths...
        includes = []
        if isinstance(self.target, (CCLibrary, CCBinary, CCSharedLibrary)):
            includes.extend(
                [
                    as_msft_path(os.path.relpath(include, self.project_root))
                    for include in resolve_conditionals(
                        config=config, value=self.target.private_includes
                    )
                ]
            )
        if isinstance(self.target, (CCLibrary, CCSharedLibrary)):
            includes.extend(
                [
                    as_msft_path(os.path.relpath(include, self.project_root))
                    for include in resolve_conditionals(
                        config=config, value=self.target.public_includes
                    )
                ]
            )
        includes.extend(
            [
                as_msft_path(os.path.relpath(include, self.project_root))
                for _, dep_target in self.workspace.all_dependencies(
                    self.package, self.target
                )
                if isinstance(dep_target, (CCLibrary, CCSharedLibrary))
                for include in resolve_conditionals(
                    config=config, value=dep_target.public_includes
                )
            ]
        )
        properties["AdditionalIncludeDirectories"] = ";".join(includes)
        # Known compiler flags become properties, the rest pass through...
        unknown_cflags = map_flags(
            properties, flags, switches_for(CL_SWITCHES, self.version.platform_toolset)
        )
        return properties, unknown_cflags

    def _append_compile_config(self, xparent: ParentNode, config: Config):
        xcompile = append_element(xparent, "ClCompile")
        properties, unknown_cflags = self._compile_properties(config)
        for k, v in properties.items():
            append_text_element(xcompile, k, v)
        append_text_element(xcompile, "AdditionalOptions", " ".join(unknown_cflags))

    def _link_properties(self, config: Config) -> Tuple[Dict[str, str], List[str]]:
        assert isinstance(self.target, (CCBinary, CCSharedLibrary))
        properties = DEFAULT_LINK_SETTINGS.copy()
        # Known linker flags become properties, the rest pass through...
        unknown_lflags = map_flags(
            properties,
            resolve_conditionals(config=config, value=self.target.link_flags),
            switches_for(LINK_SWITCHES, self.version.platform_toolset),
        )
        return properties, unknown_lflags

    def _append_link_config(self, xparent: ParentNode, config: Config):
        xlink = append_element(xparent, "Link")
        properties, unknown_lflags = self._link_properties(config)
        for k, v in properties.items():
            if k not in PROJECT_LINK_PROPERTIES:
                append_text_element(xlink, k, v)
        append_text_element(xlink, "AdditionalOptions", " ".join(unknown_lflags))
        # Ensure we link to our dependencies
        xprojref = append_element(xparent, "ProjectReference")
        append_text_element(xprojref, "LinkLibraryDependencies", "true")

    def _append_project_link_properties(self, xparent: ParentNode, config: Config):
        properties, _ = self._link_properties(config)
        project_properties = {
            k: v for k, v in properties.items() if k in PROJECT_LINK_PROPERTIES
        }
        if not project_properties:
            return
        xgroup = append_element(xparent, "PropertyGroup")
        xgroup.setAttribute(
            "Condition",
            f"'$(Configuration)|$(Platform)'=='{config.build_config}|{config.architecture}'",
        )
        for k, v in project_properties.items():
            append_text_element(xgroup, k, v)

    def _append_copy_files(self, xparent: ParentNode):
        assert isinstance(self.target, CopyFiles)
        for config in self.build_configs:
            xgroup = append_element(xparent, "ItemGroup")
            xgroup.setAttribute(
                "Condition",
                f"'$(Configuration)|$(Platform)'=='{config.build_config}|{config.architecture}'",
            )
            for src, dst in self.target.resolve_files(
                self.workspace, self.package, config
            ):
                xfile = append_element(xgroup, "CopiedFile")
                xfile.setAttribute("Include", self._project_path(src))
                append_text_element(xfile, "Destination", self._project_path(dst))
        xtarget = append_element(xparent, "Target")
        xtarget.setAttribute("Name", "CopyFiles")
        xtarget.setAttribute("AfterTargets", "Build")
        xcopy = append_element(xtarget, "Copy")
        xcopy.setAttribute("SourceFiles", "@(CopiedFile)")
        xcopy.setAttribute("DestinationFiles", "@(CopiedFile->'%(Destination)')")
        # Skips files whose size and timestamp both match. The native
        # CopyFileToFolders item skips any newer destination, which would keep
        # another architecture's file when they share an output_dir.
        xcopy.setAttribute("SkipUnchangedFiles", "true")

    def _append_project(self, xparent: ParentNode):
        xproj = append_element(xparent, "Project")
        xproj.setAttribute("DefaultTargets", "Build")
        xproj.setAttribute("ToolsVersion", self.version.project_tools_version_str)
        xproj.setAttribute(
            "xmlns", "http://schemas.microsoft.com/developer/msbuild/2003"
        )
        # Config
        self._append_project_configurations(xproj)
        self._append_globals(xproj)
        # Dependencies
        self._append_dependencies(xproj)
        # Source Files
        for group_name, files in self.target.get_file_path_fields():
            self._append_source_files(xproj, group_name, files)
        # Import default cpp properties
        append_element(xproj, "Import").setAttribute(
            "Project", "$(VCTargetsPath)\\Microsoft.Cpp.Default.props"
        )
        # Configuration properties
        for config in self.build_configs:
            self._append_config_properties(xproj, config=config)
        # Disable VCPKG
        xvcpkg = append_element(xproj, "PropertyGroup")
        xvcpkg.setAttribute("Label", "Vcpkg")
        append_text_element(xvcpkg, "VcpkgEnabled", "false")
        # Import cpp properties
        append_element(xproj, "Import").setAttribute(
            "Project", "$(VCTargetsPath)\\Microsoft.Cpp.props"
        )
        # Import app data platform properties
        # TODO: is this needed?
        for config in self.build_configs:
            self._append_local_app_data_platform(xproj, config=config)
        # Output file name
        for config in self.build_configs:
            self._append_output_properties(xproj, config=config)
        # Link properties MSBuild reads at project level
        if self.requires_linking:
            for config in self.build_configs:
                self._append_project_link_properties(xproj, config=config)
        # ItemDefinitionGroup
        for config in self.build_configs:
            self._append_config_definition_group(xproj, config=config)
        # Import cpp targets
        append_element(xproj, "Import").setAttribute(
            "Project", "$(VCTargetsPath)\\Microsoft.Cpp.targets"
        )
        if isinstance(self.target, CopyFiles):
            self._append_copy_files(xproj)
