"""Behavioral tests for copy_files: destinations, collision checks, and what each
generator emits for it and for the targets that depend on it."""

import unittest
from pathlib import Path
from xml.dom.minidom import Document

from builderer import Case, Condition, Optional, Switch
from builderer.details.target_artifact import check_artifact_collisions
from builderer.generators.make.target_mk import TargetMk
from builderer.generators.msbuild.project import MsBuildProject
from builderer.generators.msbuild.version import VS_VERSIONS
from builderer.generators.xcode.model_builder import generate_xcode_project

from factories import (
    make_apple_application,
    make_cc_binary,
    make_cc_library,
    make_cc_shared_library,
    make_config,
    make_copy_files,
    make_file_group,
    make_package,
    make_workspace,
)

VS2022 = VS_VERSIONS[2022]

# srcs are given in their post-glob (package-prefixed) form, since these in-memory
# tests do not run the workspace's globbing pass.
RUNTIME_SRCS = [
    Switch(
        Case(Condition(architecture="x64"), "pkg/bin/x64/core.dll"),
        Case(Condition(architecture="ARM64"), "pkg/bin/arm64/core.dll"),
    ),
    Optional(Condition(build_config="debug"), "pkg/bin/layers.dll"),
]
OUTPUT_DIR = Switch(
    Case(Condition(build_config="debug"), "Out/debug"),
    Case(Condition(build_config="release"), "Out/release"),
)


def _stage(srcs=["pkg/bin/a.dll", "pkg/bin/sub/b.dll"], output_dir="Out/debug"):
    return [
        make_file_group("runtime", strip_prefix="bin", srcs=srcs),
        make_copy_files("stage", files=[":runtime"], output_dir=output_dir),
    ]


def _workspace(targets):
    pkg = make_package("pkg", targets)
    return make_workspace([pkg]), pkg


class TestResolveFiles(unittest.TestCase):
    def test_resolves_sources_and_destinations_per_variant(self):
        group, stage = _stage(RUNTIME_SRCS, OUTPUT_DIR)
        ws, pkg = _workspace([group, stage])
        debug = make_config(architecture="x64", build_config="debug")
        release = make_config(architecture="ARM64", build_config="release")
        self.assertEqual(
            stage.resolve_files(ws, pkg, debug),
            [
                ("pkg/bin/layers.dll", "Out/debug/layers.dll"),
                ("pkg/bin/x64/core.dll", "Out/debug/x64/core.dll"),
            ],
        )
        self.assertEqual(
            stage.resolve_files(ws, pkg, release),
            [("pkg/bin/arm64/core.dll", "Out/release/arm64/core.dll")],
        )

    def test_rejects_non_file_group_label(self):
        lib = make_cc_library("lib", srcs=["pkg/a.cpp"])
        stage = make_copy_files("stage", files=[":lib"], output_dir="Out")
        ws, pkg = _workspace([lib, stage])
        with self.assertRaisesRegex(ValueError, "must reference a file_group"):
            stage.resolve_files(ws, pkg, make_config())


class TestCollisions(unittest.TestCase):
    def _check(self, *targets, **config):
        ws, _ = _workspace([*_stage(), *targets])
        check_artifact_collisions(ws, make_config(**config))

    def test_copy_over_an_artifact_is_rejected(self):
        # differs by case only: one file on macOS and Windows filesystems
        app = make_cc_binary("app", srcs=["pkg/m.cpp"], output_path="Out/debug/A.dll")
        with self.assertRaisesRegex(ValueError, "pkg:stage.*pkg:app.*both produce"):
            self._check(app)

    def test_two_copies_to_the_same_file_are_rejected(self):
        other = make_file_group("other", strip_prefix="d2", srcs=["pkg/d2/sub/b.dll"])
        stage = make_copy_files("stage2", files=[":other"], output_dir="Out/debug")
        with self.assertRaisesRegex(ValueError, "pkg:stage.*pkg:stage2.*both produce"):
            self._check(other, stage)

    def test_output_dir_shared_with_artifacts_and_architectures_is_allowed(self):
        app = make_cc_binary("app", srcs=["pkg/m.cpp"], output_path="Out/debug/app.exe")
        self._check(app, architecture=["x64", "ARM64"])


class TestMsBuild(unittest.TestCase):
    def _project(self, targets, target, config):
        ws, pkg = _workspace(targets)
        doc = Document()
        MsBuildProject(config, ws, pkg, target, VS2022)._append_project(doc)
        return doc

    def test_copies_the_files_of_each_variant_after_the_build(self):
        group, stage = _stage(RUNTIME_SRCS, OUTPUT_DIR)
        config = make_config(
            architecture=["x64", "ARM64"], build_config=["debug", "release"]
        )
        doc = self._project([group, stage], stage, config)
        copies: dict[str, list[tuple[str, str]]] = {}
        for item in doc.getElementsByTagName("CopiedFile"):
            (destination,) = item.getElementsByTagName("Destination")
            copies.setdefault(item.parentNode.getAttribute("Condition"), []).append(
                (item.getAttribute("Include"), destination.firstChild.nodeValue)
            )
        up = "..\\..\\..\\.."
        core = (f"{up}\\pkg\\bin\\x64\\core.dll", "..\\..\\..\\debug\\x64\\core.dll")
        layers = (f"{up}\\pkg\\bin\\layers.dll", "..\\..\\..\\debug\\layers.dll")
        self.assertEqual(len(copies), 4)
        self.assertEqual(
            copies["'$(Configuration)|$(Platform)'=='debug|x64'"], [layers, core]
        )
        self.assertEqual(
            copies["'$(Configuration)|$(Platform)'=='release|ARM64'"],
            [
                (
                    f"{up}\\pkg\\bin\\arm64\\core.dll",
                    "..\\..\\..\\release\\arm64\\core.dll",
                )
            ],
        )
        (target,) = doc.getElementsByTagName("Target")
        self.assertEqual(target.getAttribute("AfterTargets"), "Build")
        (copy,) = target.getElementsByTagName("Copy")
        # size and timestamp must match, so an architecture switch replaces files
        self.assertEqual(copy.getAttribute("SkipUnchangedFiles"), "true")

    def test_visual_studio_always_runs_the_copy(self):
        # only the copy itself knows whether its sources changed
        group, stage = _stage()
        app = make_cc_binary("app", srcs=["pkg/m.cpp"])
        for target, expected in [(stage, 1), (app, 0)]:
            with self.subTest(target=target.name):
                doc = self._project([group, stage, app], target, make_config())
                flags = doc.getElementsByTagName("DisableFastUpToDateCheck")
                self.assertEqual(len(flags), expected)

    def test_linked_targets_build_copies_reached_through_libraries(self):
        group, stage = _stage()
        sdk = make_cc_library("sdk", hdrs=["pkg/sdk.h"], deps=[":stage"])
        app = make_cc_binary("app", srcs=["pkg/m.cpp"], deps=[":sdk"])
        shared = make_cc_shared_library("shared", srcs=["pkg/s.cpp"], deps=[":sdk"])
        targets = [group, stage, sdk, app, shared]
        for target in [app, shared]:
            with self.subTest(target=target.name):
                doc = self._project(targets, target, make_config())
                self.assertIn(
                    "stage.vcxproj",
                    [
                        ref.getAttribute("Include")
                        for ref in doc.getElementsByTagName("ProjectReference")
                    ],
                )

    def test_writes_no_filters_since_it_has_no_sources(self):
        group, stage = _stage()
        ws, pkg = _workspace([group, stage])
        project = MsBuildProject(make_config(), ws, pkg, stage, VS2022)
        project.generate_filters()
        self.assertFalse(project.filters_path.exists())


class TestMake(unittest.TestCase):
    def _rules(self, targets, target, platform="linux", architecture="x86-64"):
        ws, pkg = _workspace(targets)
        config = make_config(
            platform=platform,
            toolchain="clang",
            buildtool="make",
            architecture=architecture,
            build_config="debug",
            build_root=f"Out/build/{platform}",
        )
        mk = TargetMk(config, ws, Path(config.build_root), pkg, target)
        return mk.rules_text().splitlines()

    def test_each_file_is_copied_when_it_or_the_rules_change(self):
        group, stage = _stage()
        rules = self._rules([group, stage], stage)
        a = "$(WORKSPACE_ROOT)/Out/debug/a.dll"
        b = "$(WORKSPACE_ROOT)/Out/debug/sub/b.dll"
        self.assertIn(f"pkg@stage: {a} {b}", rules)
        self.assertIn(
            f"{a}: $(WORKSPACE_ROOT)/pkg/bin/a.dll $(RULES__pkg@stage)", rules
        )
        self.assertIn(
            f"{b}: $(WORKSPACE_ROOT)/pkg/bin/sub/b.dll $(RULES__pkg@stage)", rules
        )

    def test_linked_targets_order_copies_reached_through_libraries_first(self):
        group, stage = _stage()
        sdk = make_cc_library("sdk", hdrs=["pkg/sdk.h"], deps=[":stage"])
        app = make_cc_binary(
            "app", srcs=["pkg/m.cpp"], deps=[":sdk"], output_path="Out/debug/app"
        )
        rules = self._rules([group, stage, sdk, app], app)
        # order-only: a new copy must not relink
        self.assertIn("$(WORKSPACE_ROOT)/Out/debug/app: | pkg@stage", rules)

    def test_app_bundles_reach_copies_through_their_binary(self):
        group, stage = _stage()
        app = make_cc_binary(
            "app", srcs=["pkg/m.cpp"], deps=[":stage"], output_path="Out/debug/app"
        )
        bundle = make_apple_application(
            "App.app",
            binary=":app",
            info_plist={"CFBundleIdentifier": "x", "CFBundleExecutable": "app"},
            output_path="Out/debug/App.app",
        )
        targets = [group, stage, app, bundle]
        macos = {"platform": "macos", "architecture": "arm64"}
        self.assertIn(
            "$(WORKSPACE_ROOT)/Out/debug/app: | pkg@stage",
            self._rules(targets, app, **macos),
        )
        self.assertTrue(
            any(
                line.startswith(
                    "$(WORKSPACE_ROOT)/Out/debug/App.app: $(WORKSPACE_ROOT)/Out/debug/app "
                )
                for line in self._rules(targets, bundle, **macos)
            )
        )


class TestXcode(unittest.TestCase):
    def test_copy_files_is_rejected(self):
        ws, _ = _workspace(_stage())
        config = make_config(
            buildtool="xcode",
            toolchain="clang",
            platform="macos",
            build_root="Out/build/macos.xcodeproj",
            architecture=["arm64"],
        )
        with self.assertRaisesRegex(ValueError, "not supported by the Xcode generator"):
            generate_xcode_project(config, ws)
