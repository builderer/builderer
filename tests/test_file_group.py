"""In-memory behavioral tests for file_group: strip_prefix -> (src, dst) resolution,
and how apple_application merges file_groups into structure-preserving resources."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from builderer import Case, Condition, Optional, Switch
from builderer.details.targets.file_group import FileGroup
from builderer.details.tools.sources import sources_main
from builderer.details.variable_expansion import bake_config, bake_variants
from builderer.generators.make.target_mk import TargetMk
from builderer.generators.xcode.model import DstSubfolderSpec, PBXCopyFilesBuildPhase
from builderer.generators.xcode.model_builder import generate_xcode_project

from factories import (
    make_apple_application,
    make_cc_binary,
    make_cc_library,
    make_config,
    make_package,
    make_workspace,
)

CONFIG = make_config(architecture="x64", build_config="debug")


def _file_group(name, *, srcs, strip_prefix="", workspace_root="pkg"):
    # srcs are given in their post-glob (package-prefixed) form, since these
    # in-memory tests do not run the workspace's globbing pass.
    return FileGroup(
        name=name, srcs=srcs, strip_prefix=strip_prefix, workspace_root=workspace_root
    )


def _app(resources, groups):
    binary = make_cc_binary("bin", srcs=["pkg/main.cpp"])
    app = make_apple_application(
        "App.app",
        binary=":bin",
        info_plist={"CFBundleIdentifier": "x", "CFBundleExecutable": "bin"},
        resources=resources,
    )
    pkg = make_package("pkg", [binary, app, *groups])
    return app, pkg, make_workspace([pkg])


def _makefile(app, pkg, ws):
    config = make_config(
        platform="macos",
        toolchain="clang",
        buildtool="make",
        architecture="arm64",
        build_config="debug",
        build_root="Out/build/macos",
    )
    tm = TargetMk(config, ws, Path("Out/build/macos"), pkg, app)
    return tm.rules_text()


class TestResourceDestinations(unittest.TestCase):
    """resource_destinations: strip_prefix -> (src, dst)"""

    def test_default_strip_prefix_keeps_full_package_relative_path(self):
        fg = _file_group("data", srcs=["pkg/assets/textures/oak.png"])
        self.assertEqual(
            fg.resource_destinations(CONFIG),
            [("pkg/assets/textures/oak.png", "assets/textures/oak.png")],
        )

    def test_explicit_strip_prefix_drops_prefix_and_preserves_subtree(self):
        fg = _file_group(
            "data",
            strip_prefix="assets",
            srcs=["pkg/assets/textures/oak.png", "pkg/assets/app.icon"],
        )
        self.assertEqual(
            fg.resource_destinations(CONFIG),
            [
                ("pkg/assets/textures/oak.png", "textures/oak.png"),
                # directly under prefix -> flat
                ("pkg/assets/app.icon", "app.icon"),
            ],
        )

    def test_strip_prefix_matching_normalizes_dotdot_and_trailing_slash(self):
        # Mirrors a {pkg:generate}/... reference resolving outside the package: the
        # match must use path normalization, never a naive string prefix.
        fg = _file_group(
            "gen",
            strip_prefix="../sandbox/gen/",
            srcs=["pkg/../sandbox/gen/a.icon", "pkg/../sandbox/gen/sub/b.icon"],
        )
        self.assertEqual(
            fg.resource_destinations(CONFIG),
            [
                ("pkg/../sandbox/gen/a.icon", "a.icon"),
                ("pkg/../sandbox/gen/sub/b.icon", "sub/b.icon"),
            ],
        )

    def test_source_outside_strip_prefix_errors(self):
        fg = _file_group("data", strip_prefix="assets", srcs=["pkg/other/x.bin"])
        with self.assertRaisesRegex(ValueError, "not under"):
            fg.resource_destinations(CONFIG)

    def test_unmatched_optional_strip_prefix_strips_nothing(self):
        fg = _file_group(
            "data",
            strip_prefix=Optional(Condition(architecture="ARM64"), "assets"),
            srcs=["pkg/assets/a.bin"],
        )
        self.assertEqual(
            fg.resource_destinations(CONFIG), [("pkg/assets/a.bin", "assets/a.bin")]
        )


class TestVariants(unittest.TestCase):
    """architecture/build_config conditionals, globbed by the workspace"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for name in ["x64/core.dll", "x64/layers.dll", "arm64/core.dll"]:
            path = self.root / "pkg/bin" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
        self.config = make_config(
            architecture=["x64", "ARM64"], build_config=["debug", "release"]
        )

    def _configure(self, target):
        target.workspace_root = (self.root / "pkg").as_posix()
        workspace = make_workspace([make_package("pkg", [target])])
        workspace.root = self.root
        workspace.configure(self.config)
        return workspace

    def _runtime(self):
        return _file_group(
            "runtime",
            strip_prefix=Switch(
                Case(Condition(architecture="x64"), "bin/x64"),
                Case(Condition(architecture="ARM64"), "bin/arm64"),
            ),
            srcs=[
                Switch(
                    Case(Condition(architecture="x64"), "bin/x64/*.dll"),
                    Case(Condition(architecture="ARM64"), "bin/arm64/*.dll"),
                ),
                # an exclude applies to the whole field, not just its own entry
                Optional(Condition(build_config="release"), "!**/layers.dll"),
            ],
        )

    def test_each_variant_globs_its_own_files(self):
        runtime = self._runtime()
        self._configure(runtime)
        bin_dir = (self.root / "pkg/bin").as_posix()
        x64_core = (f"{bin_dir}/x64/core.dll", "core.dll")
        x64_layers = (f"{bin_dir}/x64/layers.dll", "layers.dll")
        arm64_core = (f"{bin_dir}/arm64/core.dll", "core.dll")
        for arch, build_config, expected in [
            ("x64", "debug", [x64_core, x64_layers]),
            ("x64", "release", [x64_core]),
            ("ARM64", "debug", [arm64_core]),
            ("ARM64", "release", [arm64_core]),
        ]:
            with self.subTest(arch=arch, build_config=build_config):
                variant = bake_config(
                    self.config, architecture=arch, build_config=build_config
                )
                self.assertEqual(runtime.resource_destinations(variant), expected)

    def test_branches_no_variant_selects_are_not_evaluated(self):
        # they may name targets and env values that only exist in other configurations
        windows = Condition(platform="windows", build_config="debug")
        x86 = Condition(architecture="x86")
        runtime = _file_group(
            "runtime",
            strip_prefix=Switch(
                Case(windows, "{WindowsSDK:Repo}/bin"), Case(Condition(), "bin/x64")
            ),
            srcs=[
                "bin/x64/core.dll",
                Optional(windows, "{WindowsSDK:Repo}/bin/*.dll"),
                Optional(x86, "{__env__:X86_SDK}/*.dll"),
            ],
        )
        self.config.platform = "linux"
        self._configure(runtime)
        for variant in bake_variants(self.config):
            self.assertEqual(
                [dst for _, dst in runtime.resource_destinations(variant)],
                ["core.dll"],
            )

    def test_sources_lists_the_files_of_every_variant_once(self):
        workspace = self._configure(self._runtime())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sources_main(workspace, self.config, [], [], [])
        self.assertEqual(out.getvalue().count("core.dll"), 2)
        self.assertEqual(out.getvalue().count("layers.dll"), 1)
        self.assertIn("Total : 3 lines", out.getvalue())

    def test_other_targets_reject_variant_path_fields(self):
        lib = make_cc_library(
            "lib", srcs=[Optional(Condition(architecture="x64"), "x64.cpp")]
        )
        with self.assertRaisesRegex(ValueError, "pkg:lib.source: only file_group"):
            self._configure(lib)


class TestAppleApplicationResources(unittest.TestCase):
    """apple_application: merge + collision across file_groups"""

    def test_resolve_resources_merges_groups_sorted_by_destination(self):
        tex = _file_group(
            "tex", strip_prefix="assets", srcs=["pkg/assets/textures/oak.png"]
        )
        icons = _file_group("icons", strip_prefix="res", srcs=["pkg/res/app.icon"])
        app, pkg, ws = _app([":tex", ":icons"], [tex, icons])
        self.assertEqual(
            app.resolve_resources(ws, pkg, CONFIG),
            [
                ("pkg/res/app.icon", "app.icon"),
                ("pkg/assets/textures/oak.png", "textures/oak.png"),
            ],
        )

    def test_resolve_resources_errors_on_destination_collision(self):
        a = _file_group("a", strip_prefix="d1", srcs=["pkg/d1/config.json"])
        b = _file_group("b", strip_prefix="d2", srcs=["pkg/d2/config.json"])
        app, pkg, ws = _app([":a", ":b"], [a, b])
        with self.assertRaisesRegex(ValueError, "collision"):
            app.resolve_resources(ws, pkg, CONFIG)

    def test_resolve_resources_rejects_non_file_group_label(self):
        app, pkg, ws = _app([":bin"], [])  # the binary is not a file_group
        with self.assertRaisesRegex(ValueError, "must reference a file_group"):
            app.resolve_resources(ws, pkg, CONFIG)


class TestMakeResourceCopies(unittest.TestCase):
    """make generator: structure-preserving copies"""

    def test_make_preserves_subdirectories_and_flattens_root_files(self):
        tex = _file_group(
            "tex", strip_prefix="assets", srcs=["pkg/assets/textures/wood/oak.texture"]
        )
        icons = _file_group("icons", strip_prefix="res", srcs=["pkg/res/app.icon"])
        app, pkg, ws = _app([":tex", ":icons"], [tex, icons])
        mk = _makefile(app, pkg, ws)
        # nested file: its subdirectory is created and the file lands under it
        self.assertIn("$(MKDIR) $@/Contents/Resources/textures/wood", mk)
        self.assertIn(
            "$(CP) $(WORKSPACE_ROOT)/pkg/assets/textures/wood/oak.texture "
            "$@/Contents/Resources/textures/wood/oak.texture",
            mk,
        )
        # file directly under its strip_prefix lands flat at the resources root
        self.assertIn(
            "$(CP) $(WORKSPACE_ROOT)/pkg/res/app.icon $@/Contents/Resources/app.icon",
            mk,
        )
        # each resource is a prerequisite, so editing it triggers a re-copy
        self.assertIn("$(WORKSPACE_ROOT)/pkg/assets/textures/wood/oak.texture", mk)


class TestXcodeResourceCopies(unittest.TestCase):
    """xcode generator: per-subdir Copy Files phase actually wires the file"""

    def test_xcode_wires_resource_into_a_copy_files_phase_for_its_subdirectory(self):
        tex = _file_group(
            "tex", strip_prefix="assets", srcs=["pkg/assets/textures/wood/oak.texture"]
        )
        app, pkg, ws = _app([":tex"], [tex])
        config = make_config(
            buildtool="xcode",
            toolchain="clang",
            platform="macos",
            build_root="Out/build/macos.xcodeproj",
            architecture=["arm64"],
            build_config=["debug"],
        )
        proj = generate_xcode_project(config, ws)

        file_ref = next(
            f
            for f in proj.fileReferences
            if f.path.endswith("assets/textures/wood/oak.texture")
        )
        build_file = next(bf for bf in proj.buildFiles if bf.fileRef.id == file_ref.id)
        phase = next(
            p
            for p in proj.buildPhases
            if isinstance(p, PBXCopyFilesBuildPhase)
            and p.dstSubfolderSpec == DstSubfolderSpec.RESOURCES
            and p.dstPath == "textures/wood"
        )
        # the build file is a member of that phase -- the wiring Xcode needs to copy it
        # (a dangling file ref / empty phase would slip past a weaker existence check).
        self.assertIn(build_file.id, {ref.id for ref in phase.files})
