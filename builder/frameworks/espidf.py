# Copyright 2020-present PlatformIO <contact@platformio.org>
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Espressif IDF

Espressif IoT Development Framework for ESP32 MCU

https://github.com/espressif/esp-idf
"""

import json
import subprocess
import sys
import shutil
import os
import re
import platform as sys_platform
from pathlib import Path

import click
import semantic_version

from SCons.Script import (
    ARGUMENTS,
    Builder,
    COMMAND_LINE_TARGETS,
    DefaultEnvironment,
)

from platformio import fs
from platformio.compat import IS_WINDOWS
from platformio.proc import exec_command
from platformio.builder.tools.piolib import ProjectAsLibBuilder
from platformio.package.version import get_original_version, pepver_to_semver

# Added to avoid conflicts between installed Python packages from
# the IDF virtual environment and PlatformIO Core
# Note: This workaround can be safely deleted when PlatformIO 6.1.7 is released
if os.environ.get("PYTHONPATH"):
    del os.environ["PYTHONPATH"]

env = DefaultEnvironment()
env.SConscript("_embed_files.py", exports="env")

platform = env.PioPlatform()
board = env.BoardConfig()
mcu = board.get("build.mcu", "esp32")
idf_variant = mcu.lower()

# Required until Arduino switches to v5
IDF6_OR_NEWER = (
    int(platform.get_package_version("framework-espidf").split(".")[1][0]) > 5
)

IDF_ENV_VERSION = "1.0.0"
FRAMEWORK_DIR = platform.get_package_dir("framework-espidf")
TOOLCHAIN_DIR = platform.get_package_dir(
    "toolchain-riscv32-esp"
    if mcu in ("esp32c3", "esp32c5", "esp32c6", "esp32h2")
    else "toolchain-xtensa-esp-elf"
)

BOOTLOADER_OFFSETS = {
    "esp32": "0x1000",
    "esp32s2": "0x1000",
    "esp32s3": "0x0",
    "esp32c3": "0x0",
    "esp32c5": "0x2000",
    "esp32c6": "0x0",
    "esp32h2": "0x0",
}


assert os.path.isdir(FRAMEWORK_DIR)
assert os.path.isdir(TOOLCHAIN_DIR)

# Arduino framework as a component is not compatible with ESP-IDF >=4.1
if "arduino" in env.subst("$PIOFRAMEWORK"):
    ARDUINO_FRAMEWORK_DIR = platform.get_package_dir(
        "framework-arduinoespressif32"
    )
    # Possible package names in 'package@version' format is not
    # compatible with CMake
    if "@" in os.path.basename(ARDUINO_FRAMEWORK_DIR):
        new_path = os.path.join(
            os.path.dirname(ARDUINO_FRAMEWORK_DIR),
            os.path.basename(ARDUINO_FRAMEWORK_DIR).replace("@", "-"),
        )
        os.rename(ARDUINO_FRAMEWORK_DIR, new_path)
        ARDUINO_FRAMEWORK_DIR = new_path
    assert ARDUINO_FRAMEWORK_DIR and os.path.isdir(ARDUINO_FRAMEWORK_DIR)

BUILD_DIR = env.subst("$BUILD_DIR")
PROJECT_DIR = env.subst("$PROJECT_DIR")
PROJECT_SRC_DIR = env.subst("$PROJECT_SRC_DIR")
CMAKE_API_REPLY_PATH = os.path.join(".cmake", "api", "v1", "reply")
SDKCONFIG_PATH = os.path.expandvars(
    board.get(
        "build.esp-idf.sdkconfig_path",
        os.path.join(PROJECT_DIR, "sdkconfig.%s" % env.subst("$PIOENV")),
    )
)


def get_project_lib_includes(env):
    project = ProjectAsLibBuilder(env, "$PROJECT_DIR")
    project.install_dependencies()
    project.search_deps_recursive()

    paths = []
    for lb in env.GetLibBuilders():
        if not lb.dependent:
            continue
        lb.env.PrependUnique(CPPPATH=lb.get_include_dirs())
        paths.extend(lb.env["CPPPATH"])

    DefaultEnvironment().Replace(__PIO_LIB_BUILDERS=None)

    return paths


def is_cmake_reconfigure_required(cmake_api_reply_dir):
    cmake_cache_file = os.path.join(BUILD_DIR, "CMakeCache.txt")
    cmake_txt_files = [
        os.path.join(PROJECT_DIR, "CMakeLists.txt"),
        os.path.join(PROJECT_SRC_DIR, "CMakeLists.txt"),
    ]
    cmake_preconf_dir = os.path.join(BUILD_DIR, "config")
    deafult_sdk_config = os.path.join(PROJECT_DIR, "sdkconfig.defaults")
    idf_deps_lock = os.path.join(PROJECT_DIR, "dependencies.lock")
    ninja_buildfile = os.path.join(BUILD_DIR, "build.ninja")

    for d in (cmake_api_reply_dir, cmake_preconf_dir):
        if not os.path.isdir(d) or not os.listdir(d):
            return True
    if not os.path.isfile(cmake_cache_file):
        return True
    if not os.path.isfile(ninja_buildfile):
        return True
    if not os.path.isfile(SDKCONFIG_PATH) or os.path.getmtime(
        SDKCONFIG_PATH
    ) > os.path.getmtime(ninja_buildfile):
        return True
    if os.path.isfile(deafult_sdk_config) and os.path.getmtime(
        deafult_sdk_config
    ) > os.path.getmtime(ninja_buildfile):
        return True
    if os.path.isfile(idf_deps_lock) and os.path.getmtime(
        idf_deps_lock
    ) > os.path.getmtime(ninja_buildfile):
        return True
    if any(
        os.path.getmtime(f) > os.path.getmtime(ninja_buildfile)
        for f in cmake_txt_files + [cmake_preconf_dir, FRAMEWORK_DIR]
    ):
        return True

    return False


def is_proper_idf_project():
    return all(
        os.path.isfile(path)
        for path in (
            os.path.join(PROJECT_DIR, "CMakeLists.txt"),
            os.path.join(PROJECT_SRC_DIR, "CMakeLists.txt"),
        )
    )


def collect_src_files():
    return [
        f
        for f in env.MatchSourceFiles("$PROJECT_SRC_DIR", env.get("SRC_FILTER"))
        if not f.endswith((".h", ".hpp"))
    ]


def normalize_path(path):
    if PROJECT_DIR in path:
        path = path.replace(PROJECT_DIR, "${CMAKE_SOURCE_DIR}")
    return fs.to_unix_path(path)


def create_default_project_files():
    root_cmake_tpl = """cmake_minimum_required(VERSION 3.16.0)
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(%s)
"""
    prj_cmake_tpl = """# This file was automatically generated for projects
# without default 'CMakeLists.txt' file.

FILE(GLOB_RECURSE app_sources %s/*.*)

idf_component_register(SRCS ${app_sources})
"""

    if not os.listdir(PROJECT_SRC_DIR):
        # create a default main file to make CMake happy during first init
        with open(os.path.join(PROJECT_SRC_DIR, "main.c"), "w", encoding="utf8") as fp:
            fp.write("void app_main() {}")

    project_dir = PROJECT_DIR
    if not os.path.isfile(os.path.join(project_dir, "CMakeLists.txt")):
        with open(os.path.join(project_dir, "CMakeLists.txt"), "w", encoding="utf8") as fp:
            fp.write(root_cmake_tpl % os.path.basename(project_dir))

    project_src_dir = PROJECT_SRC_DIR
    if not os.path.isfile(os.path.join(project_src_dir, "CMakeLists.txt")):
        with open(os.path.join(project_src_dir, "CMakeLists.txt"), "w", encoding="utf8") as fp:
            fp.write(prj_cmake_tpl % normalize_path(PROJECT_SRC_DIR))


def get_cmake_code_model(src_dir, build_dir, extra_args=None):
    cmake_api_dir = os.path.join(build_dir, ".cmake", "api", "v1")
    cmake_api_query_dir = os.path.join(cmake_api_dir, "query")
    cmake_api_reply_dir = os.path.join(cmake_api_dir, "reply")
    query_file = os.path.join(cmake_api_query_dir, "codemodel-v2")

    if not os.path.isfile(query_file):
        os.makedirs(os.path.dirname(query_file))
        open(query_file, "a").close()  # create an empty file

    if not is_proper_idf_project():
        create_default_project_files()

    if is_cmake_reconfigure_required(cmake_api_reply_dir):
        run_cmake(src_dir, build_dir, extra_args)

    if not os.path.isdir(cmake_api_reply_dir) or not os.listdir(
        cmake_api_reply_dir
    ):
        sys.stderr.write("Error: Couldn't find CMake API response file\n")
        env.Exit(1)

    codemodel = {}
    for target in os.listdir(cmake_api_reply_dir):
        if target.startswith("codemodel-v2"):
            with open(os.path.join(cmake_api_reply_dir, target), "r", encoding="utf8") as fp:
                codemodel = json.load(fp)

    assert codemodel["version"]["major"] == 2
    return codemodel


def populate_idf_env_vars(idf_env):
    idf_env["IDF_PATH"] = fs.to_unix_path(FRAMEWORK_DIR)
    additional_packages = [
        os.path.join(TOOLCHAIN_DIR, "bin"),
        platform.get_package_dir("tool-ninja"),
        os.path.join(platform.get_package_dir("tool-cmake"), "bin"),
        os.path.dirname(get_python_exe()),
    ]

    if mcu not in ("esp32c3", "esp32c5", "esp32c6", "esp32h2"):
        additional_packages.append(
            os.path.join(platform.get_package_dir("toolchain-esp32ulp"), "bin"),
        )

    if IS_WINDOWS:
        additional_packages.append(platform.get_package_dir("tool-mconf"))

    idf_env["PATH"] = os.pathsep.join(additional_packages + [idf_env["PATH"]])

    # Some users reported that the `IDF_TOOLS_PATH` var can seep into the
    # underlying build system. Unsetting it is a safe workaround.
    if "IDF_TOOLS_PATH" in idf_env:
        del idf_env["IDF_TOOLS_PATH"]

    # Unlike IDF, PlatformIO allows multiple targets per environment. This
    # difference may cause CMake configuration errors if the automatically
    # handled folder "managed_components" was modified on the disk by
    # a previous target
    if board.get("build.esp-idf.overwrite_managed_components", "yes") == "yes":
        idf_env["IDF_COMPONENT_OVERWRITE_MANAGED_COMPONENTS"] = "1"

    idf_env["ESP_ROM_ELF_DIR"] = platform.get_package_dir("tool-esp-rom-elfs")


def get_target_config(project_configs, target_index, cmake_api_reply_dir):
    target_json = project_configs.get("targets")[target_index].get(
        "jsonFile", ""
    )
    target_config_file = os.path.join(cmake_api_reply_dir, target_json)
    if not os.path.isfile(target_config_file):
        sys.stderr.write(
            "Error: Couldn't find target config %s\n" % target_json
        )
        env.Exit(1)

    with open(target_config_file, encoding="utf8") as fp:
        return json.load(fp)


def load_target_configurations(cmake_codemodel, cmake_api_reply_dir):
    configs = {}
    project_configs = cmake_codemodel.get("configurations")[0]
    for config in project_configs.get("projects", []):
        for target_index in config.get("targetIndexes", []):
            target_config = get_target_config(
                project_configs, target_index, cmake_api_reply_dir
            )
            configs[target_config["name"]] = target_config

    return configs


def build_library(
    default_env,
    lib_config,
    project_src_dir,
    prepend_dir=None,
    debug_allowed=True,
    extra_obj_files=None
):
    extra_obj_files = extra_obj_files or []

    lib_name = lib_config["nameOnDisk"]
    lib_path = lib_config["paths"]["build"]

    if prepend_dir:
        lib_path = os.path.join(prepend_dir, lib_path)
    lib_objects = compile_source_files(
        lib_config, default_env, project_src_dir, prepend_dir, debug_allowed
    )
    return default_env.Library(
        target=os.path.join("$BUILD_DIR", lib_path, lib_name),
        source=lib_objects + extra_obj_files,
    )


def get_app_includes(app_config):
    plain_includes = []
    sys_includes = []
    cg = app_config["compileGroups"][0]
    for inc in cg.get("includes", []):
        inc_path = inc["path"]
        if inc.get("isSystem", False):
            sys_includes.append(inc_path)
        else:
            plain_includes.append(inc_path)

    return {"plain_includes": plain_includes, "sys_includes": sys_includes}


def extract_defines(compile_group):
    def _normalize_define(define_string):
        define_string = define_string.strip()
        if "=" in define_string:
            define, value = define_string.split("=", maxsplit=1)
            if any(char in value for char in (" ", "<", ">")):
                value = f'"{value}"'
            elif '"' in value and not value.startswith("\\"):
                value = value.replace('"', '\\"')
            return (define, value)
        return define_string

    result = [
        _normalize_define(d.get("define", ""))
        for d in compile_group.get("defines", [])
        if d
    ]

    for f in compile_group.get("compileCommandFragments", []):
        fragment = f.get("fragment", "").strip()
        if fragment.startswith('"'):
            fragment = fragment.strip('"')
        if fragment.startswith("-D"):
            result.append(_normalize_define(fragment[2:]))

    return result


def get_app_defines(app_config):
    return extract_defines(app_config["compileGroups"][0])


def extract_link_args(target_config):
    def _add_to_libpath(lib_path, link_args):
        if lib_path not in link_args["LIBPATH"]:
            link_args["LIBPATH"].append(lib_path)

    def _add_archive(archive_path, link_args):
        archive_name = os.path.basename(archive_path)
        if archive_name not in link_args["LIBS"]:
            _add_to_libpath(os.path.dirname(archive_path), link_args)
            link_args["LIBS"].append(archive_name)

    link_args = {"LINKFLAGS": [], "LIBS": [], "LIBPATH": [], "__LIB_DEPS": []}

    for f in target_config.get("link", {}).get("commandFragments", []):
        fragment = f.get("fragment", "").strip()
        fragment_role = f.get("role", "").strip()
        if not fragment or not fragment_role:
            continue
        args = click.parser.split_arg_string(fragment)
        if fragment_role == "flags":
            link_args["LINKFLAGS"].extend(args)
        elif fragment_role in ("libraries", "libraryPath"):
            if fragment.startswith("-l"):
                link_args["LIBS"].extend(args)
            elif fragment.startswith("-L"):
                lib_path = fragment.replace("-L", "").strip(" '\"")
                _add_to_libpath(lib_path, link_args)
            elif fragment.startswith("-") and not fragment.startswith("-l"):
                # CMake mistakenly marks LINKFLAGS as libraries
                link_args["LINKFLAGS"].extend(args)
            elif fragment.endswith(".a"):
                archive_path = fragment
                # process static archives
                if os.path.isabs(archive_path):
                    # In case of precompiled archives
                    _add_archive(archive_path, link_args)
                else:
                    # In case of archives within project
                    if archive_path.startswith(".."):
                        # Precompiled archives from project component
                        _add_archive(
                            os.path.normpath(
                                os.path.join(BUILD_DIR, archive_path)
                            ),
                            link_args,
                        )
                    else:
                        # Internally built libraries used for
                        # dependency resolution
                        link_args["__LIB_DEPS"].append(
                            os.path.basename(archive_path)
                        )

    return link_args


def filter_args(args, allowed, ignore=None):
    if not allowed:
        return []

    ignore = ignore or []
    result = []
    i = 0
    length = len(args)
    while i < length:
        if any(args[i].startswith(f) for f in allowed) and not any(
            args[i].startswith(f) for f in ignore
        ):
            result.append(args[i])
            if i + 1 < length and not args[i + 1].startswith("-"):
                i += 1
                result.append(args[i])
        i += 1
    return result


def get_app_flags(default_env, app_config, default_config):
    TRACKED_SCOPES = ("ASPPFLAGS", "CFLAGS", "CCFLAGS", "CXXFLAGS")

    def _get_env_flags(config):
        result_env = default_env.Clone()
        envs = prepare_build_envs(config, default_env)
        for build_env in envs:
            result_env.MergeFlags(
                {key: build_env.get(key, []) for key in TRACKED_SCOPES}
            )

        result_env.AppendUnique(ASPPFLAGS=result_env["CCFLAGS"])
        return {key: result_env.get(key, []) for key in TRACKED_SCOPES}

    default_env_flags = _get_env_flags(default_config)
    project_env_flags = _get_env_flags(app_config)

    return {
        key: project_env_flags.get(key) or default_env_flags.get(key)
        for key in TRACKED_SCOPES
    }


def get_sdk_configuration():
    config_path = os.path.join(BUILD_DIR, "config", "sdkconfig.json")
    if not os.path.isfile(config_path):
        print('Warning: Could not find "sdkconfig.json" file\n')

    try:
        with open(config_path, "r", encoding="utf8") as fp:
            return json.load(fp)
    except:
        return {}


def load_component_paths(
    framework_components_dir, ignored_component_prefixes=None
):
    def _scan_components_from_framework():
        result = []
        for component in os.listdir(framework_components_dir):
            component_path = os.path.join(framework_components_dir, component)
            if component.startswith(
                ignored_component_prefixes
            ) or not os.path.isdir(component_path):
                continue
            result.append(component_path)

        return result

    # First of all, try to load the list of used components from
    # the project description
    components = []
    ignored_component_prefixes = ignored_component_prefixes or []
    project_description_file = os.path.join(
        BUILD_DIR, "project_description.json"
    )
    if os.path.isfile(project_description_file):
        with open(project_description_file, encoding="utf8") as fp:
            try:
                data = json.load(fp)
                for path in data.get("build_component_paths", []):
                    if not os.path.basename(path).startswith(
                        ignored_component_prefixes
                    ):
                        components.append(path)
            except:
                print(
                    "Warning: Could not find load components from project description!\n"
                )

    return components or _scan_components_from_framework()


def extract_linker_script_fragments_backup(
    framework_components_dir, sdk_config
):
    # Hardware-specific components are excluded from search and
    # added manually below
    project_components = load_component_paths(
        framework_components_dir, ignored_component_prefixes=("esp32", "riscv")
    )

    result = []
    for component_path in project_components:
        linker_fragment = os.path.join(component_path, "linker.lf")
        if os.path.isfile(linker_fragment):
            result.append(linker_fragment)

    if not result:
        sys.stderr.write(
            "Error: Failed to extract paths to linker script fragments\n"
        )
        env.Exit(1)

    if mcu in ("esp32c3", "esp32c5", "esp32c6", "esp32h2"):
        result.append(
            os.path.join(framework_components_dir, "riscv", "linker.lf")
        )

    # Add extra linker fragments
    for fragment in (
        os.path.join("esp_system", "app.lf"),
        os.path.join("esp_common", "common.lf"),
        os.path.join("esp_common", "soc.lf"),
        os.path.join("newlib", "system_libs.lf"),
        os.path.join("newlib", "newlib.lf"),
    ):
        result.append(os.path.join(framework_components_dir, fragment))

    if sdk_config.get("SPIRAM_CACHE_WORKAROUND", False):
        result.append(
            os.path.join(
                framework_components_dir,
                "newlib",
                "esp32-spiram-rom-functions-c.lf",
            )
        )

    if board.get("build.esp-idf.extra_lf_files", ""):
        result.extend(
            [
                lf if os.path.isabs(lf) else os.path.join(PROJECT_DIR, lf)
                for lf in board.get("build.esp-idf.extra_lf_files").splitlines()
                if lf.strip()
            ]
        )

    return result


def extract_linker_script_fragments(
    ninja_buildfile, framework_components_dir, sdk_config
):
    def _normalize_fragment_path(base_dir, fragment_path):
        if not os.path.isabs(fragment_path):
            fragment_path = os.path.abspath(
                os.path.join(base_dir, fragment_path)
            )
        if not os.path.isfile(fragment_path):
            print("Warning! The `%s` fragment is not found!" % fragment_path)

        return fragment_path

    assert os.path.isfile(
        ninja_buildfile
    ), "Cannot extract linker fragments! Ninja build file is missing!"

    result = []
    with open(ninja_buildfile, encoding="utf8") as fp:
        for line in fp.readlines():
            if "sections.ld: CUSTOM_COMMAND" not in line:
                continue
            for fragment_match in re.finditer(r"(\S+\.lf\b)+", line):
                result.append(
                    _normalize_fragment_path(
                        BUILD_DIR, fragment_match.group(0).replace("$:", ":")
                    )
                )

            break

    # Fall back option if the new algorithm didn't work
    if not result:
        result = extract_linker_script_fragments_backup(
            framework_components_dir, sdk_config
        )

    if board.get("build.esp-idf.extra_lf_files", ""):
        for fragment_path in board.get(
            "build.esp-idf.extra_lf_files"
        ).splitlines():
            if not fragment_path.strip():
                continue
            result.append(_normalize_fragment_path(PROJECT_DIR, fragment_path))

    return result


def create_custom_libraries_list(ldgen_libraries_file, ignore_targets):
    if not os.path.isfile(ldgen_libraries_file):
        sys.stderr.write(
            "Error: Couldn't find the list of framework libraries\n"
        )
        env.Exit(1)

    pio_libraries_file = ldgen_libraries_file + "_pio"

    if os.path.isfile(pio_libraries_file):
        return pio_libraries_file

    lib_paths = []
    with open(ldgen_libraries_file, "r", encoding="utf8") as fp:
        lib_paths = fp.readlines()

    with open(pio_libraries_file, "w", encoding="utf8") as fp:
        for lib_path in lib_paths:
            if all(
                "lib%s.a" % t.replace("__idf_", "") not in lib_path
                for t in ignore_targets
            ):
                fp.write(lib_path)

    return pio_libraries_file


def generate_project_ld_script(sdk_config, ignore_targets=None):
    ignore_targets = ignore_targets or []
    linker_script_fragments = extract_linker_script_fragments(
        os.path.join(BUILD_DIR, "build.ninja"),
        os.path.join(FRAMEWORK_DIR, "components"),
        sdk_config,
    )

    # Create a new file to avoid automatically generated library entry as files
    # from this library are built internally by PlatformIO
    libraries_list = create_custom_libraries_list(
        os.path.join(BUILD_DIR, "ldgen_libraries"), ignore_targets
    )

    args = {
        "script": os.path.join(FRAMEWORK_DIR, "tools", "ldgen", "ldgen.py"),
        "config": SDKCONFIG_PATH,
        "fragments": " ".join(
            ['"%s"' % fs.to_unix_path(f) for f in linker_script_fragments]
        ),
        "kconfig": os.path.join(FRAMEWORK_DIR, "Kconfig"),
        "env_file": os.path.join("$BUILD_DIR", "config.env"),
        "libraries_list": libraries_list,
        "objdump": os.path.join(
            TOOLCHAIN_DIR,
            "bin",
            env.subst("$CC").replace("-gcc", "-objdump"),
        ),
    }

    cmd = (
        '"$ESPIDF_PYTHONEXE" "{script}" --input $SOURCE '
        '--config "{config}" --fragments {fragments} --output $TARGET '
        '--kconfig "{kconfig}" --env-file "{env_file}" '
        '--libraries-file "{libraries_list}" '
        '--objdump "{objdump}"'
    ).format(**args)

    initial_ld_script = os.path.join(
        FRAMEWORK_DIR,
        "components",
        "esp_system",
        "ld",
        idf_variant,
        "sections.ld.in",
    )

    initial_ld_script = preprocess_linker_script(
        initial_ld_script,
        os.path.join(
            BUILD_DIR,
            "esp-idf",
            "esp_system",
            "ld",
            "sections.ld.in",
        ),
        [
            os.path.join(BUILD_DIR, "config"),
            os.path.join(FRAMEWORK_DIR, "components", "esp_system", "ld"),
        ],
    )

    return env.Command(
        os.path.join("$BUILD_DIR", "sections.ld"),
        initial_ld_script,
        env.VerboseAction(cmd, "Generating project linker script $TARGET"),
    )


# A temporary workaround to avoid modifying CMake mainly for the "heap" library.
# The "tlsf.c" source file in this library has an include flag relative
# to CMAKE_CURRENT_SOURCE_DIR which breaks PlatformIO builds that have a
# different working directory
def _fix_component_relative_include(config, arg, source_index):
    source_file_path = config["sources"][source_index]["path"]
    result = arg.replace("..", os.path.dirname(source_file_path) + "/..")

    return result


def process_response_file(build_env, response_flag):
    if response_flag.endswith("asmflags"):
        build_env.AppendUnique(ASFLAGS=[response_flag])
    elif response_flag.endswith("cflags"):
        build_env.AppendUnique(CFLAGS=[response_flag])
    elif response_flag.endswith("cxxflags"):
        build_env.AppendUnique(CXXFLAGS=[response_flag])
    elif response_flag.endswith("ldflags"):
        build_env.AppendUnique(LINKFLAGS=[response_flag])


# C++ Flag Leak Workaround
# see https://github.com/platformio/platform-espressif32/issues/1759

_CPP_ONLY_FLAGS = {"-fpermissive", "-fvisibility-inlines-hidden", "-Weffc++"}
_C_ONLY_FLAGS = set()

_f_cpp_flags = [
    "elide-constructors", "rtti", "exceptions", "strict-enums",
    "use-cxa-atexit", "threadsafe-statics", "implicit-templates",
    "sized-deallocation"
]

_w_cpp_flags = [
    "non-virtual-dtor", "delete-non-virtual-dtor", "overloaded-virtual",
    "old-style-cast", "useless-cast", "sign-promo", "reorder",
    "ctor-dtor-privacy", "noexcept", "strict-null-sentinel",
    "zero-as-null-pointer-constant", "catch-value", "conditionally-supported",
    "multiple-inheritance", "virtual-inheritance", "templates"
]

# Standard C-only warning flags that throw errors if passed to g++
_w_c_flags = [
    "strict-prototypes", "missing-prototypes", "implicit-function-declaration",
    "error-implicit-function-declaration", "implicit-int", "declaration-after-statement",
    "pointer-sign", "old-style-definition", "nested-externs", "traditional", 
    "traditional-conversion", "jump-misses-init", "override-init",
    "c90-c99-compat", "c99-c11-compat", "old-style-declaration"
]

# Generate all permutations (-f vs -fno-, and -W vs -Wno- vs -Werror=)
for f in _f_cpp_flags:
    _CPP_ONLY_FLAGS.add(f"-f{f}")
    _CPP_ONLY_FLAGS.add(f"-fno-{f}")

for w in _w_cpp_flags:
    _CPP_ONLY_FLAGS.add(f"-W{w}")
    _CPP_ONLY_FLAGS.add(f"-Wno-{w}")
    _CPP_ONLY_FLAGS.add(f"-Werror={w}")

for w in _w_c_flags:
    _C_ONLY_FLAGS.add(f"-W{w}")
    _C_ONLY_FLAGS.add(f"-Wno-{w}")
    _C_ONLY_FLAGS.add(f"-Werror={w}")


def _is_cpp_only(flag):
    if isinstance(flag, (list, tuple)):
        flag = flag[0]

    if flag in _CPP_ONLY_FLAGS:
        return True

    # Fast prefix checks for dynamic flags (like -Wc++11-compat or -std=c++11)
    if (
        flag.startswith("-Wc++")
        or flag.startswith("-Wno-c++")
        or flag.startswith("-Werror=c++")
    ):
        return True

    return False


def _is_c_only(flag):
    if isinstance(flag, (list, tuple)):
        flag = flag[0]

    if flag in _C_ONLY_FLAGS:
        return True

    # Catch C standards (e.g., -std=c99, -std=gnu11) but avoid C++ standards (-std=c++11)
    if flag.startswith("-std=") and "++" not in flag:
        return True

    return False


def parse_flag_extended(env, build_flag):
    parsed = env.ParseFlags(build_flag)

    new_cflags = parsed.get("CFLAGS", [])
    new_cxxflags = parsed.get("CXXFLAGS", [])
    new_ccflags = []

    # Rebuilding the lists is significantly faster
    for flag in parsed.get("CCFLAGS", []):
        if _is_cpp_only(flag):
            # It's a C++ flag, route it to CXXFLAGS if not already there
            if flag not in new_cxxflags:
                new_cxxflags.append(flag)
        elif _is_c_only(flag):
            # It's a C-only flag, route it to CFLAGS
            if flag not in new_cflags:
                new_cflags.append(flag)
        else:
            # It's safe for BOTH C and C++ (e.g., -O2, -g, -Wall), keep it in CCFLAGS
            new_ccflags.append(flag)

    parsed["CCFLAGS"] = new_ccflags
    parsed["CXXFLAGS"] = new_cxxflags
    parsed["CFLAGS"] = new_cflags
    return parsed


def prepare_build_envs(config, default_env, debug_allowed=True):
    FLAGS_WITH_ARGS = {
        "-include",
        "-isystem",
        "-imacros",
        "-iprefix",
        "-iwithprefix",
        "-iwithprefixbefore",
        "-isysroot",
        "-imultilib",
        "-MF",
        "-MT",
        "-MQ",
        "-x",
    }

    build_envs = []
    target_compile_groups = config.get("compileGroups", [])
    if not target_compile_groups:
        print(
            "Warning! The `%s` component doesn't register any source files. "
            "Check if sources are set in component's "
            "CMakeLists.txt!" % config["name"]
        )

    is_build_type_debug = "debug" in env.GetBuildType() and debug_allowed
    for cg in target_compile_groups:
        includes = []
        sys_includes = []
        for inc in cg.get("includes", []):
            inc_path = inc["path"]
            if inc.get("isSystem", False):
                sys_includes.append(inc_path)
            else:
                includes.append(inc_path)

        defines = extract_defines(cg)
        compile_commands = cg.get("compileCommandFragments", [])
        build_env = default_env.Clone()
        build_env.SetOption("implicit_cache", 1)
        build_env["_LANG"] = cg.get("language", "")

        if (
            config.get("paths", {})
            .get("source", "")
            .startswith("managed_components")
        ):
            # SCons normalizes source file nodes to relative paths when
            # expanding $SOURCES, even when the original source paths are
            # absolute. This causes issues when IDF's managed components that
            # are located in the root of PlatformIO project and expect the
            # path to be absolute.

            # This workaround overrides the source paths used by CCCOM and
            # CXXCOM with a custom SCons construction variable that resolves
            # source nodes through their 'abspath' property while preserving
            # the existing TEMPFILE handling.

            # This keeps SCons dependency tracking unchanged while ensuring
            # compiler commands receive absolute source paths.
            build_env["_IDF_MANAGED_COMPONENT_ABS_SOURCES_HOOK"] = (
                lambda target, source, env, for_signature: [
                    s.abspath for s in source
                ]
            )
            build_env["CCCOM"] = build_env["CCCOM"].replace(
                "$SOURCES", "$_IDF_MANAGED_COMPONENT_ABS_SOURCES_HOOK"
            )
            build_env["CXXCOM"] = build_env["CXXCOM"].replace(
                "$SOURCES", "$_IDF_MANAGED_COMPONENT_ABS_SOURCES_HOOK")

        skip_next = False
        for i, cc in enumerate(compile_commands):
            if skip_next:
                skip_next = False
                continue
            build_flags = click.parser.split_arg_string(cc.get("fragment", ""))
            for build_flag in build_flags:
                if build_flag.startswith("@"):
                    process_response_file(build_env, build_flag)
                elif build_flag.startswith('"'):
                    build_flag = build_flag.strip('"')
                elif not build_flag.startswith("-D"):
                    if build_flag in FLAGS_WITH_ARGS and i + 1 < len(
                        compile_commands
                    ):
                        build_flag = (
                            build_flag
                            + " "
                            + compile_commands[i + 1].get("fragment", "")
                        )
                        skip_next = True
                    parsed_flag = parse_flag_extended(build_env, build_flag)
                    build_env.AppendUnique(**parsed_flag)
                    if cg.get("language", "") == "ASM":
                        build_env.AppendUnique(
                            ASPPFLAGS=parsed_flag.get("CCFLAGS", [])
                        )

        build_env.AppendUnique(CPPDEFINES=defines, CPPPATH=includes)
        if sys_includes:
            build_env.AppendUnique(
                CCFLAGS=[("-isystem", inc) for inc in sys_includes]
            )
        build_env.ProcessUnFlags(default_env.get("BUILD_UNFLAGS"))
        if is_build_type_debug:
            build_env.ConfigureDebugFlags()
        build_envs.append(build_env)

    return build_envs


def compile_source_files(
    config, default_env, project_src_dir, prepend_dir=None, debug_allowed=True
):
    build_envs = prepare_build_envs(config, default_env, debug_allowed)
    objects = []
    # The source "path" will have had any symlinks resolved, so resolve any
    # symlinks in components_dir in order for the .startswith() to work as
    # expected below.
    components_dir = str(
        Path(
            fs.to_unix_path(os.path.join(FRAMEWORK_DIR, "components"))
        ).resolve()
    )
    for source in config.get("sources", []):
        if source["path"].endswith(".rule"):
            continue
        compile_group_idx = source.get("compileGroupIndex")
        if compile_group_idx is not None:
            src_dir = config["paths"]["source"]
            if not os.path.isabs(src_dir):
                src_dir = os.path.join(
                    project_src_dir, config["paths"]["source"]
                )
            src_path = source.get("path")
            if not os.path.isabs(src_path):
                # For cases when sources are located near CMakeLists.txt
                src_path = os.path.join(project_src_dir, src_path)

            obj_path = os.path.join("$BUILD_DIR", prepend_dir or "")
            if (
                str(Path(src_path).resolve())
                .lower()
                .startswith(components_dir.lower())
            ):
                obj_path = os.path.join(
                    obj_path, os.path.relpath(src_path, components_dir)
                )
            else:
                if not os.path.isabs(source["path"]):
                    obj_path = os.path.join(obj_path, source["path"])
                else:
                    obj_path = os.path.join(
                        obj_path, os.path.basename(src_path)
                    )

            preserve_source_file_extension = (
                board.get("build.esp-idf.preserve_source_file_extension", "yes")
                == "yes"
            )

            objects.append(
                build_envs[compile_group_idx].StaticObject(
                    target=(
                        obj_path
                        if preserve_source_file_extension
                        else os.path.splitext(obj_path)[0]
                    )
                    + ".o",
                    source=os.path.realpath(src_path),
                )
            )

    return objects


def run_tool(cmd):
    idf_env = os.environ.copy()
    populate_idf_env_vars(idf_env)

    result = exec_command(cmd, env=idf_env)
    if result["returncode"] != 0:
        sys.stderr.write(result["out"] + "\n")
        sys.stderr.write(result["err"] + "\n")
        env.Exit(1)

    if int(ARGUMENTS.get("PIOVERBOSE", 0)):
        print(result["out"])
        print(result["err"])


def RunMenuconfig(target, source, env):
    idf_env = os.environ.copy()
    populate_idf_env_vars(idf_env)

    rc = subprocess.call(
        [
            os.path.join(
                platform.get_package_dir("tool-cmake"), "bin", "cmake"
            ),
            "--build",
            BUILD_DIR,
            "--target",
            "menuconfig",
        ],
        env=idf_env,
    )

    if rc != 0:
        sys.stderr.write("Error: Couldn't execute 'menuconfig' target.\n")
        env.Exit(1)


def run_cmake(src_dir, build_dir, extra_args=None):
    cmd = [
        os.path.join(
            platform.get_package_dir("tool-cmake") or "", "bin", "cmake"
        ),
        "-S",
        src_dir,
        "-B",
        build_dir,
        "-G",
        "Ninja",
    ]

    if extra_args:
        cmd.extend(extra_args)

    run_tool(cmd)


def find_lib_deps(
    components_map, elf_config, link_args=None, ignore_components=None
):
    ignore_components = ignore_components or []
    link_args = link_args or {}
    result = [
        components_map[d["id"]]["lib"]
        for d in elf_config.get("dependencies", [])
        if components_map.get(d["id"], {})
        and not d["id"].startswith(tuple(ignore_components))
    ]

    implicit_lib_deps = link_args.get("__LIB_DEPS", [])
    for component in components_map.values():
        component_config = component["config"]
        if (
            component_config["type"] not in ("STATIC_LIBRARY", "OBJECT_LIBRARY")
            or component_config["name"] in ignore_components
        ):
            continue
        if (
            component_config["nameOnDisk"] in implicit_lib_deps
            and component["lib"] not in result
        ):
            result.append(component["lib"])

    return result


def build_bootloader(sdk_config, bootloader_offset):
    bootloader_src_dir = os.path.join(
        FRAMEWORK_DIR, "components", "bootloader", "subproject"
    )

    cmake_extra_args = [
        "-DIDF_TARGET=" + idf_variant,
        "-DPYTHON_DEPS_CHECKED=1",
        "-DPYTHON=" + get_python_exe(),
        "-DIDF_PATH=" + FRAMEWORK_DIR,
        "-DIDF_TARGET=" + idf_variant,
        "-DSDKCONFIG=" + SDKCONFIG_PATH,
        "-DPROJECT_SOURCE_DIR=" + PROJECT_DIR,
        "-DEXTRA_COMPONENT_DIRS="
        + os.path.join(FRAMEWORK_DIR, "components", "bootloader"),
    ]

    if env.get("PIO_ESP32_SECURE_BOOT_SIGNING_KEY", ""):
        key_path = env["PIO_ESP32_SECURE_BOOT_SIGNING_KEY"]
        if not os.path.isabs(key_path):
            key_path = os.path.join(PROJECT_DIR, key_path)
        cmake_extra_args.append("-DSECURE_BOOT_SIGNING_KEY=" + key_path)

    code_model = get_cmake_code_model(
        bootloader_src_dir,
        os.path.join(BUILD_DIR, "bootloader"),
        cmake_extra_args,
    )

    if not code_model:
        sys.stderr.write("Error: Couldn't find code model for bootloader\n")
        env.Exit(1)

    target_configs = load_target_configurations(
        code_model,
        os.path.join(BUILD_DIR, "bootloader", ".cmake", "api", "v1", "reply"),
    )

    elf_config = get_project_elf(target_configs)
    if not elf_config:
        sys.stderr.write(
            "Error: Couldn't load the main firmware target of the project\n"
        )
        env.Exit(1)

    bootloader_env = env.Clone()
    components_map = get_components_map(
        target_configs, ["STATIC_LIBRARY", "OBJECT_LIBRARY"]
    )

    if IDF6_OR_NEWER:
        for ld_script in ("bootloader.memory.ld", "bootloader.sections.ld"):
            processed_ld_script = preprocess_linker_script(
                os.path.join(
                    bootloader_src_dir,
                    "main",
                    "ld",
                    idf_variant,
                    ld_script + ".in",
                ),
                os.path.join(BUILD_DIR, "bootloader", "ld", ld_script),
                extra_include_dirs=[
                    os.path.join(BUILD_DIR, "bootloader", "config"),
                    os.path.join(
                        FRAMEWORK_DIR, "components", "esp_system", "ld"
                    ),
                    os.path.join(
                        FRAMEWORK_DIR,
                        "components",
                        "bootloader",
                        "subproject",
                        "main",
                        "ld"
                    ),
                ],
            )

            # The linker script is generated before the final bootloader ELF
            env.Depends(
                os.path.join("$BUILD_DIR", "bootloader.elf"),
                processed_ld_script,
            )

    if env.get("PIO_ESP32_SECURE_BOOT_ENABLED"):
        if not env.get(
            "PIO_ESP32_SECURE_BOOT_BUILD_SIGNED_BINARIES", False
        ) and sdk_config.get("SECURE_BOOT_V2_ENABLED"):
            # When CONFIG_SECURE_BOOT_BUILD_SIGNED_BINARIES is disabled,
            # the bootloader will use the --pad-to-size option in elf2image
            # command of esptool for sector padding, with a size of
            # 4 KB per sector.
            bootloader_env.Append(
                ELF2BINFLAGS=["--pad-to-size", "4KB"]
            )

    # Note: By default the size of bootloader is limited to 0x2000 bytes,
    # in debug mode the footprint size can be easily grow beyond this limit
    build_components(
        bootloader_env,
        components_map,
        bootloader_src_dir,
        "bootloader",
        debug_allowed=sdk_config.get(
            "BOOTLOADER_COMPILER_OPTIMIZATION_DEBUG", False
        ),
    )
    link_args = extract_link_args(elf_config)
    extra_flags = filter_args(link_args["LINKFLAGS"], ["-T", "-u"])
    link_args["LINKFLAGS"] = sorted(
        list(set(link_args["LINKFLAGS"]) - set(extra_flags))
    )

    bootloader_env.MergeFlags(link_args)
    bootloader_env.Append(LINKFLAGS=extra_flags)
    bootloader_libs = find_lib_deps(components_map, elf_config, link_args)

    bootloader_env.Prepend(__RPATH="-Wl,--start-group ")
    bootloader_env.Append(
        CPPDEFINES=["__BOOTLOADER_BUILD"], _LIBDIRFLAGS=" -Wl,--end-group"
    )

    bootloader_image_name = "bootloader"
    bootloader_binary = bootloader_env.ElfToBin(
        os.path.join("$BUILD_DIR", bootloader_image_name),
        bootloader_env.Program(
            os.path.join("$BUILD_DIR", "bootloader.elf"), bootloader_libs
        ),
    )

    if env.get("PIO_ESP32_SIGNATURE_REQUIRED", False) or env.get(
        "PIO_ESP32_SECURE_BOOT_BUILD_SIGNED_BINARIES", False
    ):
        bootloader_image_name = "bootloader-signed"
        bootloader_binary = env.SignBin(
            os.path.join("$BUILD_DIR", bootloader_image_name), bootloader_binary
        )

    if env.get("PIO_ESP32_ENCRYPTION_REQUIRED", False) and env.get(
        "PIO_ESP32_SECURE_FLASH_ENCRYPTION_ENABLED"
    ):
        bootloader_image_name = "bootloader-encrypted"
        bootloader_binary = env.Clone(
            FLASH_IMAGE_OFFSET=bootloader_offset
        ).EncryptBin(
            os.path.join("$BUILD_DIR", bootloader_image_name), bootloader_binary
        )

    env["ESP32_BOOTLOADER_IMAGE_NAME"] = bootloader_image_name
    return bootloader_binary[0]


def get_targets_by_type(target_configs, target_types, ignore_targets=None):
    ignore_targets = ignore_targets or []
    result = []
    for target_config in target_configs.values():
        if (
            target_config["type"] in target_types
            and target_config["name"] not in ignore_targets
        ):
            result.append(target_config)

    return result


def get_components_map(target_configs, target_types, ignore_components=None):
    result = {}
    for config in get_targets_by_type(
        target_configs, target_types, ignore_components
    ):
        if "nameOnDisk" not in config:
            config["nameOnDisk"] = "lib%s.a" % config["name"]
        result[config["id"]] = {"config": config}

    return result


def build_components(
    env, components_map, project_src_dir, prepend_dir=None, debug_allowed=True
):
    for k, v in components_map.items():
        components_map[k]["lib"] = build_library(
            env, v["config"], project_src_dir, prepend_dir, debug_allowed
        )


def get_project_elf(target_configs):
    exec_targets = get_targets_by_type(target_configs, ["EXECUTABLE"])
    if len(exec_targets) > 1:
        print(
            "Warning: Multiple elf targets found. The %s will be used!"
            % exec_targets[0]["name"]
        )

    return exec_targets[0]


def generate_default_component():
    # Force CMake generate build environments for all supported languages

    prj_cmake_tpl = """# Warning! Do not delete this auto-generated file.
file(GLOB component_sources *.c* *.S)
idf_component_register(SRCS ${component_sources})
"""
    dummy_component_path = os.path.join(
        FRAMEWORK_DIR, "components", "__pio_env"
    )
    if os.path.isdir(dummy_component_path):
        return

    os.makedirs(dummy_component_path)

    for ext in (".cpp", ".c", ".S"):
        dummy_file = os.path.join(dummy_component_path, "__dummy" + ext)
        if not os.path.isfile(dummy_file):
            open(dummy_file, "a").close()

    component_cmake = os.path.join(dummy_component_path, "CMakeLists.txt")
    if not os.path.isfile(component_cmake):
        with open(component_cmake, "w", encoding="utf8") as fp:
            fp.write(prj_cmake_tpl)


def find_default_component(target_configs):
    for config in target_configs:
        if "__pio_env" in config:
            return config
    sys.stderr.write(
        "Error! Failed to find the default IDF component with build information"
        " for generic files.\nCheck that the `EXTRA_COMPONENT_DIRS` option is "
        "not overridden in your CMakeLists.txt.\nSee an example with an extra "
        "component here:\n"
        "https://docs.platformio.org/en/latest/frameworks/espidf.html#esp-idf-components\n"
    )
    env.Exit(1)


def get_framework_version():
    def _extract_from_cmake_version_file():
        version_cmake_file = os.path.join(
            FRAMEWORK_DIR, "tools", "cmake", "version.cmake"
        )
        if not os.path.isfile(version_cmake_file):
            return

        with open(version_cmake_file, encoding="utf8") as fp:
            pattern = r"set\(IDF_VERSION_(MAJOR|MINOR|PATCH) (\d+)\)"
            matches = re.findall(pattern, fp.read())
            if len(matches) != 3:
                return
            # If found all three parts of the version
            return ".".join([match[1] for match in matches])

    pkg = platform.get_package("framework-espidf")
    version = get_original_version(str(pkg.metadata.version.truncate()))
    if not version:
        # Fallback value extracted directly from the cmake version file
        version = _extract_from_cmake_version_file()
        if not version:
            version = "0.0.0"

    return version


def create_version_file():
    version_file = os.path.join(FRAMEWORK_DIR, "version.txt")
    if not os.path.isfile(version_file):
        with open(version_file, "w", encoding="utf8") as fp:
            fp.write(get_framework_version())


def generate_empty_partition_image(binary_path, image_size):
    empty_partition = env.Command(
        binary_path,
        None,
        env.VerboseAction(
            '"$ESPIDF_PYTHONEXE" "%s" %s $TARGET'
            % (
                os.path.join(
                    FRAMEWORK_DIR,
                    "components",
                    "partition_table",
                    "gen_empty_partition.py",
                ),
                image_size,
            ),
            "Generating an empty partition $TARGET",
        ),
    )

    env.Depends("$BUILD_DIR/$PROGNAME$PROGSUFFIX", empty_partition)


def get_partition_info(pt_path, pt_offset, pt_params):
    if not os.path.isfile(pt_path):
        sys.stderr.write("Missing partition table file `%s`\n" % pt_path)
        env.Exit(1)

    cmd = [
        get_python_exe(),
        os.path.join(
            FRAMEWORK_DIR, "components", "partition_table", "parttool.py"
        ),
        "-q",
        "--partition-table-offset",
        hex(pt_offset),
        "--partition-table-file",
        pt_path,
        "get_partition_info",
        "--info",
        "size",
        "offset",
    ]

    if pt_params["name"] == "boot":
        cmd.append("--partition-boot-default")
    else:
        cmd.extend(
            [
                "--partition-type",
                pt_params["type"],
                "--partition-subtype",
                pt_params["subtype"],
            ]
        )

    result = exec_command(cmd)
    if result["returncode"] != 0:
        sys.stderr.write(
            "Couldn't extract information for %s/%s from the partition table\n"
            % (pt_params["type"], pt_params["subtype"])
        )
        sys.stderr.write(result["out"] + "\n")
        sys.stderr.write(result["err"] + "\n")
        env.Exit(1)

    size = offset = 0
    if result["out"].strip():
        size, offset = result["out"].strip().split(" ", 1)

    return {"size": size, "offset": offset}


def get_app_partition_offset(pt_table, pt_offset):
    # Get the default boot partition offset
    app_params = get_partition_info(pt_table, pt_offset, {"name": "boot"})
    return app_params.get("offset", "0x10000")


def preprocess_linker_script(
    source_script, target_script, extra_include_dirs=None
):
    cmd = [
        os.path.join(
            platform.get_package_dir("tool-cmake"),
            "bin",
            "cmake",
        ),
        "-DCC=%s"
        % os.path.join(
            TOOLCHAIN_DIR,
            "bin",
            "$CC",
        ),
        "-DSOURCE=$SOURCE",
        "-DTARGET=$TARGET",
    ]

    if IDF6_OR_NEWER:
        cmd.extend(
            [
                '"-DCFLAGS=%s"'
                % " ".join(
                    ('-I\\"%s\\"' % fs.to_unix_path(inc) for inc in extra_include_dirs)
                ),
                "-P",
                os.path.join(
                    FRAMEWORK_DIR,
                    "tools",
                    "cmake",
                    "linker_script_preprocessor.cmake",
                ),
            ]
        )
    else:
        cmd.extend(
            [
                "-DCONFIG_DIR=%s" % os.path.join(BUILD_DIR, "config"),
                "-DLD_DIR=%s"
                % os.path.join(FRAMEWORK_DIR, "components", "esp_system", "ld"),
                "-P",
                os.path.join(
                    "$BUILD_DIR",
                    "esp-idf",
                    "esp_system",
                    "ld",
                    "linker_script_generator.cmake",
                ),
            ]
        )

    return env.Command(
        target_script,
        source_script,
        env.VerboseAction(" ".join(cmd), "Preprocessing linker script $TARGET"),
    )


def generate_mbedtls_bundle(sdk_config):
    bundle_path = os.path.join("$BUILD_DIR", "x509_crt_bundle")
    if os.path.isfile(env.subst(bundle_path)):
        return

    default_crt_dir = os.path.join(
        FRAMEWORK_DIR, "components", "mbedtls", "esp_crt_bundle"
    )

    cmd = [get_python_exe(), os.path.join(default_crt_dir, "gen_crt_bundle.py")]

    crt_args = ["--input"]
    if sdk_config.get("MBEDTLS_CERTIFICATE_BUNDLE_DEFAULT_FULL", False):
        crt_args.append(os.path.join(default_crt_dir, "cacrt_all.pem"))
        crt_args.append(os.path.join(default_crt_dir, "cacrt_local.pem"))
    elif sdk_config.get("MBEDTLS_CERTIFICATE_BUNDLE_DEFAULT_CMN", False):
        crt_args.append(os.path.join(default_crt_dir, "cacrt_all.pem"))
        crt_args.append(os.path.join(default_crt_dir, "cacrt_local.pem"))
        cmd.extend(
            [
                "--filter",
                os.path.join(default_crt_dir, "cmn_crt_authorities.csv"),
            ]
        )

    if sdk_config.get("MBEDTLS_CUSTOM_CERTIFICATE_BUNDLE", False):
        cert_path = sdk_config.get("MBEDTLS_CUSTOM_CERTIFICATE_BUNDLE_PATH", "")
        if os.path.isfile(cert_path) or os.path.isdir(cert_path):
            crt_args.append(os.path.abspath(cert_path))
        else:
            print(
                "Warning! Couldn't find custom certificate bundle %s"
                % cert_path
            )

    crt_args.append("-q")

    # Use exec_command to change working directory
    exec_command(cmd + crt_args, cwd=BUILD_DIR)
    bundle_path = os.path.join("$BUILD_DIR", "x509_crt_bundle")
    env.Execute(
        env.VerboseAction(
            " ".join(
                [
                    os.path.join(
                        env.PioPlatform().get_package_dir("tool-cmake"),
                        "bin",
                        "cmake",
                    ),
                    "-DDATA_FILE=" + bundle_path,
                    "-DSOURCE_FILE=%s.S" % bundle_path,
                    "-DFILE_TYPE=BINARY",
                    "-P",
                    os.path.join(
                        FRAMEWORK_DIR,
                        "tools",
                        "cmake",
                        "scripts",
                        "data_file_embed_asm.cmake",
                    ),
                ]
            ),
            "Generating assembly for certificate bundle...",
        )
    )


def install_python_deps():
    def _get_installed_pip_packages(python_exe_path):
        result = {}
        packages = {}
        pip_output = subprocess.check_output(
            [
                python_exe_path,
                "-m",
                "pip",
                "list",
                "--format=json",
                "--disable-pip-version-check",
            ]
        )
        try:
            packages = json.loads(pip_output)
        except:
            print(
                "Warning! Couldn't extract the list of installed Python packages."
            )
            return {}
        for p in packages:
            result[p["name"]] = pepver_to_semver(p["version"])

        return result

    skip_python_packages = os.path.join(FRAMEWORK_DIR, ".pio_skip_pypackages")
    if os.path.isfile(skip_python_packages):
        return

    deps = {
        # https://github.com/platformio/platformio-core/issues/4614
        "urllib3": "<2",
        # https://github.com/platformio/platform-espressif32/issues/635
        "cryptography": "~=46.0.0",
        "pyparsing": ">=3.1.0,<4",
        "idf-component-manager": "~=3.1" if IDF6_OR_NEWER else "~=2.5",
        "esp-idf-kconfig": "~=3.13.0",
        "pydantic": "~=2.14.0",
    }

    if sys_platform.system() == "Darwin" and "arm" in sys_platform.machine().lower():
        deps["chardet"] = ">=3.0.2,<4"

    python_exe_path = get_python_exe()
    installed_packages = _get_installed_pip_packages(python_exe_path)
    packages_to_install = []
    for package, spec in deps.items():
        if package not in installed_packages:
            packages_to_install.append(package)
        elif spec:
            version_spec = semantic_version.Spec(spec)
            if not version_spec.match(installed_packages[package]):
                packages_to_install.append(package)

    if packages_to_install:
        env.Execute(
            env.VerboseAction(
                (
                    '"%s" -m pip install -U ' % python_exe_path
                    + " ".join(
                        ['"%s%s"' % (p, deps[p]) for p in packages_to_install]
                    )
                ),
                "Installing ESP-IDF's Python dependencies",
            )
        )

    if IS_WINDOWS and "windows-curses" not in installed_packages:
        env.Execute(
            env.VerboseAction(
                '"%s" -m pip install windows-curses' % python_exe_path,
                "Installing windows-curses package",
            )
        )


def get_idf_venv_dir():
    # The name of the IDF venv contains the IDF version to avoid possible
    # conflicts and unnecessary reinstallation of Python dependencies in cases
    # when Arduino as an IDF component requires a different version of the IDF
    # package and hence a different set of Python deps or their versions
    idf_version = get_framework_version()
    return os.path.join(
        env.subst("$PROJECT_CORE_DIR"), "penv", ".espidf-" + idf_version
    )


def ensure_python_venv_available():

    def _get_idf_venv_python_version():
        try:
            version = subprocess.check_output(
                [
                    get_python_exe(),
                    "-c",
                    "import sys;print('{0}.{1}.{2}-{3}.{4}'.format(*list(sys.version_info)))",
                ],
                text=True,
            )
            return version.strip()
        except subprocess.CalledProcessError as e:
            print("Failed to extract Python version from IDF virtual env!")
            return None

    def _is_venv_outdated(venv_data_file):
        try:
            with open(venv_data_file, "r", encoding="utf8") as fp:
                venv_data = json.load(fp)
                if venv_data.get("version", "") != IDF_ENV_VERSION:
                    print("Warning! IDF virtual environment version changed!")
                    return True
                if (
                    venv_data.get("python_version", "")
                    != _get_idf_venv_python_version()
                ):
                    print(
                        "Warning! Python version in the IDF virtual environment"
                        " differs from the current Python!"
                    )
                    return True
                return False
        except:
            return True

    def _create_venv(venv_dir):
        pip_path = os.path.join(
            venv_dir,
            "Scripts" if IS_WINDOWS else "bin",
            "pip" + (".exe" if IS_WINDOWS else ""),
        )

        if os.path.isdir(venv_dir):
            try:
                print("Removing an oudated IDF virtual environment")
                shutil.rmtree(venv_dir)
            except OSError:
                print(
                    "Error: Cannot remove an outdated IDF virtual environment. "
                    "Please remove the `%s` folder manually!" % venv_dir
                )
                env.Exit(1)

        # Use the built-in PlatformIO Python to create a standalone Python
        # virtual environment
        env.Execute(
            env.VerboseAction(
                '"$PYTHONEXE" -m venv --clear "%s"' % venv_dir,
                "Creating a new virtual environment for IDF Python dependencies",
            )
        )

        assert os.path.isfile(
            pip_path
        ), "Error: Failed to create a proper virtual environment. Missing the `pip` binary!"

    venv_dir = get_idf_venv_dir()
    venv_data_file = os.path.join(venv_dir, "pio-idf-venv.json")
    if not os.path.isfile(venv_data_file) or _is_venv_outdated(venv_data_file):
        _create_venv(venv_dir)

        install_python_deps()
        with open(venv_data_file, "w", encoding="utf8") as fp:
            venv_info = {
                "version": IDF_ENV_VERSION,
                "python_version": _get_idf_venv_python_version(),
            }
            json.dump(venv_info, fp, indent=2)


def get_python_exe():
    python_exe_path = os.path.join(
        get_idf_venv_dir(),
        "Scripts" if IS_WINDOWS else "bin",
        "python" + (".exe" if IS_WINDOWS else ""),
    )

    assert os.path.isfile(python_exe_path), (
        "Error: Missing Python executable file `%s`" % python_exe_path
    )

    return python_exe_path


def disable_after_reset_hook(source, target, env):
    upload_flags = env["UPLOADERFLAGS"]
    upload_protocol = env.subst("$UPLOAD_PROTOCOL")
    if upload_protocol == "esptool":
        try:
            reset_after_index = upload_flags.index("--after")
            modified_upload_flags = upload_flags.copy()
            modified_upload_flags[reset_after_index + 1] = "no_reset"
            env.Replace(UPLOADERFLAGS=modified_upload_flags)
            print(
                "Warning! The target won't be reset after uploading the "
                "binary in the Secure Boot mode!"
            )
        except ValueError:
            print(
                "Warning! Failed patch the reset method in the upload "
                "command!"
            )


def secure_boot_sanity_checks(sdk_config):
    if sdk_config.get("SECURE_SIGNED_APPS", False):
        if sdk_config.get("SECURE_BOOT_V1_ENABLED", False):
            sys.stderr.write("Error: Secure Boot v1 is not supported\n")
            env.Exit(1)

        if sdk_config.get("SECURE_SIGNED_APPS_ECDSA_SCHEME", False):
            sys.stderr.write("Error: ECDSA scheme is not supported!\n")
            env.Exit(1)

        if (
            sdk_config.get("IDF_TARGET", "") == "esp32"
            and sdk_config.get("ESP32_REV_MIN_FULL", 0) < 300
        ):
            sys.stderr.write(
                "ESP32 chip revision >3.0 is required for Secure Boot v2!\n"
            )
            env.Exit(1)


def generate_partition_table(partition_table_offset):
    fwpartitions_dir = os.path.join(
        FRAMEWORK_DIR, "components", "partition_table"
    )
    partitions_csv = board.get("build.partitions", "partitions_singleapp.csv")

    env.Replace(
        PARTITIONS_TABLE_CSV=os.path.abspath(
            os.path.join(fwpartitions_dir, partitions_csv)
            if os.path.isfile(os.path.join(fwpartitions_dir, partitions_csv))
            else partitions_csv
        )
    )

    partition_table = env.Command(
        os.path.join("$BUILD_DIR", "partitions.bin"),
        "$PARTITIONS_TABLE_CSV",
        env.VerboseAction(
            '"$ESPIDF_PYTHONEXE" "%s" -q --offset "%s" %s --flash-size "%s" $SOURCE $TARGET'
            % (
                os.path.join(
                    FRAMEWORK_DIR,
                    "components",
                    "partition_table",
                    "gen_esp32part.py",
                ),
                partition_table_offset,
                (
                    "--secure v2"
                    if env.get("PIO_ESP32_SECURE_BOOT_ENABLED")
                    else ""
                ),
                board.get("upload.flash_size", "4MB"),
            ),
            "Generating partitions $TARGET",
        ),
    )

    if env.get("PIO_ESP32_SIGNATURE_REQUIRED", False) or env.get(
        "PIO_ESP32_SECURE_BOOT_BUILD_SIGNED_BINARIES", False
    ):
        partition_table = env.SignBin(
            os.path.join("$BUILD_DIR", "partitions-signed.bin"), partition_table
        )

    if env.get("PIO_ESP32_ENCRYPTION_REQUIRED", False):
        partition_table = env.Clone(
            FLASH_IMAGE_OFFSET=partition_table_offset
        ).EncryptBin(
            os.path.join("$BUILD_DIR", "partitions-encrypted.bin"),
            partition_table,
        )

    return partition_table


def build_tfpsacrypto(
    default_env,
    framework_components_map,
    tfpsacrypto_config,
    project_src_dir
):
    lib_deps = find_lib_deps(framework_components_map, tfpsacrypto_config)

    extra_obj_files = []
    for lib_dep in lib_deps:
        extra_obj_files.extend(lib_dep[0].sources)

    return build_library(
        default_env,
        tfpsacrypto_config,
        PROJECT_DIR,
        extra_obj_files=extra_obj_files,
    )

def parse_embedded_files_metadata(
    framework_components_map,
    ninja_buildfile,
    ignore_components=None
):
    ignore_components = set(ignore_components or [])
    asm_source_paths = []

    for component in framework_components_map.values():
        config = component.get("config", {})
        commands = config.get("backtraceGraph", {}).get("commands", [])

        if "target_add_binary_data" not in commands or config.get("name") in ignore_components:
            continue

        for src_file in config.get("sources", []):
            if src_file.get("isGenerated") and src_file.get("path", "").endswith(".S"):
                asm_source_paths.append(src_file["path"])

    if not asm_source_paths:
        return []

    file_metadata = []
    pattern = re.compile(r'-D\s+([A-Z_]+)=(.*?)(?=\s+-[a-zA-Z]|$)')

    try:
        with open(ninja_buildfile, "r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                if "data_file_embed_asm.cmake" not in line or "FILE_TYPE" not in line:
                    continue
                if not any(f in line for f in asm_source_paths):
                    continue

                matches = pattern.findall(line)
                flags = {k: v.strip('"\'') for k, v in matches}

                if "DATA_FILE" not in flags or "FILE_TYPE" not in flags:
                    continue

                raw_path = flags["DATA_FILE"].replace("$ ", " ").replace("$:", ":")
                file_metadata.append({
                    "path": os.path.normpath(raw_path),
                    "type": flags["FILE_TYPE"]
                })

    except OSError as e:
        print(f"Warning: Failed to parse Ninja build file: {e}")

    return file_metadata

def register_embedded_file_targets(framework_components_map, ninja_buildfile):
    cache_file = os.path.join(BUILD_DIR, "embedded_files.json")

    embedded_file_specs = None
    cache_valid = os.path.isfile(cache_file) and os.path.isfile(ninja_buildfile)

    if cache_valid and os.path.getmtime(cache_file) > os.path.getmtime(ninja_buildfile):
        try:
            with open(cache_file, "r", encoding="utf-8", errors="replace") as fp:
                embedded_file_specs = json.load(fp)
        except (OSError, json.JSONDecodeError):
            pass

    if embedded_file_specs is None:
        embedded_file_specs = parse_embedded_files_metadata(
            framework_components_map, ninja_buildfile, ignore_components=["__idf_mbedtls"]
        )
        try:
            with open(cache_file, "w", encoding="utf-8") as fp:
                json.dump(embedded_file_specs, fp, indent=2, ensure_ascii=False)
        except OSError as e:
            print(f"Warning: Could not save embedded files cache: {e}")

    for spec in (embedded_file_specs or []):
        env.Requires(
            os.path.join(BUILD_DIR, "${PROGNAME}.elf"),
            env.FileToAsm(spec["path"], FILE_TYPE=spec["type"])
        )

#
# Add extra builders and variables for signing and encrypting binaries
#


env.Append(
    BUILDERS=dict(
        SignBin=Builder(
            action=env.VerboseAction(
                " ".join(
                    [
                        os.path.join(
                            platform.get_package_dir("tool-esptool") or "",
                            "espsecure",
                        ),
                        "sign-data",
                        "--version",
                        "$PIO_ESP32_SECURE_BOOT_VERSION",
                        "--keyfile",
                        "$PIO_ESP32_SECURE_BOOT_SIGNING_KEY",
                        "-o",
                        "$TARGET",
                        "$SOURCE",
                    ]
                ),
                "Generating signed image $TARGET from $SOURCE",
            ),
            suffix=".bin",
        ),
        EncryptBin=Builder(
            action=env.VerboseAction(
                " ".join(
                    [
                        os.path.join(
                            platform.get_package_dir("tool-esptool") or "",
                            "espsecure",
                        ),
                        "encrypt_flash_data",
                        "--aes_xts" if idf_variant != "esp32" else "",
                        "--keyfile",
                        board.get("build.encryption_key", ""),
                        "--address",
                        "$FLASH_IMAGE_OFFSET",
                        "--output",
                        "$TARGET",
                        "$SOURCE",
                    ]
                ),
                "Generating encrypted image $TARGET from $SOURCE",
            ),
            suffix=".bin",
        ),
    ),
    PIO_ESP32_SINGLE_BOOTLOADER_TARGET=(
        "bootloader" in COMMAND_LINE_TARGETS
        or any(
            t.startswith("__") and t.endswith("-bootloader")
            for t in COMMAND_LINE_TARGETS
        )
    ),
    PIO_ESP32_SINGLE_APP_TARGET=(
        "app" in COMMAND_LINE_TARGETS
        or any(
            t.startswith("__") and t.endswith("-app")
            for t in COMMAND_LINE_TARGETS
        )
    ),
    PIO_ESP32_SIGNATURE_REQUIRED="sign" in COMMAND_LINE_TARGETS
    or any(t.startswith("__") and "signed" in t for t in COMMAND_LINE_TARGETS),
    PIO_ESP32_ENCRYPTION_REQUIRED="encrypt" in COMMAND_LINE_TARGETS
    or any(
        t.startswith("__") and "encrypted" in t for t in COMMAND_LINE_TARGETS
    ),
)

#
# Ensure Python environment contains everything required for IDF
#

ensure_python_venv_available()

env.Append(ESPIDF_PYTHONEXE=get_python_exe())

# ESP-IDF package doesn't contain .git folder, instead package version is
# specified in a special file "version.h" in the root folder of the package

create_version_file()

# Generate a default component with dummy C/C++/ASM source files in the
# framework folder. This component is used to force the IDF build system
# generate build information for generic C/C++/ASM sources regardless of
# whether such files are used in project

generate_default_component()

#
# Generate final linker script
#

if not board.get("build.ldscript", ""):
    initial_ld_script = board.get(
        "build.esp-idf.ldscript",
        os.path.join(
            FRAMEWORK_DIR,
            "components",
            "esp_system",
            "ld",
            idf_variant,
            "memory.ld.in",
        ),
    )

    final_ld_script = os.path.join("$BUILD_DIR", "memory.ld")
    final_ld_script = preprocess_linker_script(
        initial_ld_script,
        os.path.join("$BUILD_DIR", "memory.ld"),
        [
            os.path.join(BUILD_DIR, "config"),
            os.path.join(FRAMEWORK_DIR, "components", "esp_system", "ld"),
        ],
    )

    env.Depends("$BUILD_DIR/$PROGNAME$PROGSUFFIX", final_ld_script)
    env.Replace(LDSCRIPT_PATH="memory.ld")


#
# Current build script limitations
#

if any(" " in p for p in (FRAMEWORK_DIR, BUILD_DIR)):
    sys.stderr.write(
        "Error: Detected a whitespace character in project paths.\n"
    )
    env.Exit(1)

if not os.path.isdir(PROJECT_SRC_DIR):
    sys.stderr.write(
        "Error: Missing the `%s` folder with project sources.\n"
        % os.path.basename(PROJECT_SRC_DIR)
    )
    env.Exit(1)

if env.subst("$SRC_FILTER"):
    print(
        (
            "Warning: the 'src_filter' option cannot be used with ESP-IDF. "
            "Select source files to build in the project CMakeLists.txt file.\n"
        )
    )

#
# Extracting build information from CMake
#

# By default 'main' folder is used to store source files. In case when a user
# has default 'src' folder we need to add this as an extra component.
# If there is no 'main' folder CMake won't generate dependencies properly
extra_components = []
if PROJECT_SRC_DIR != os.path.join(PROJECT_DIR, "main"):
    extra_components.append(PROJECT_SRC_DIR)
if "arduino" in env.subst("$PIOFRAMEWORK"):
    extra_components.append(ARDUINO_FRAMEWORK_DIR)
    # Add path to internal Arduino libraries so that the LDF
    # will be able to find them
    env.Append(
        LIBSOURCE_DIRS=[os.path.join(ARDUINO_FRAMEWORK_DIR, "libraries")]
    )

print("Reading CMake configuration...")
project_codemodel = get_cmake_code_model(
    PROJECT_DIR,
    BUILD_DIR,
    [
        "-DIDF_TARGET=" + idf_variant,
        "-DPYTHON_DEPS_CHECKED=1",
        "-DEXTRA_COMPONENT_DIRS:PATH=" + ";".join(extra_components),
        "-DPYTHON=" + get_python_exe(),
        "-DSDKCONFIG=" + SDKCONFIG_PATH,
    ]
    + click.parser.split_arg_string(board.get("build.cmake_extra_args", "")),
)

# At this point the sdkconfig file should be generated by CMake
assert os.path.isfile(SDKCONFIG_PATH), (
    "Missing auto-generated SDK configuration file `%s`" % SDKCONFIG_PATH
)

if not project_codemodel:
    sys.stderr.write("Error: Couldn't find code model generated by CMake\n")
    env.Exit(1)

#
# Global SDK configuration
#

sdk_config = get_sdk_configuration()

#
# Secure Boot and Flash Encryption
#

if sdk_config.get("SECURE_BOOT"):
    env["PIO_ESP32_SECURE_BOOT_ENABLED"] = True

    env["PIO_ESP32_SECURE_BOOT_VERSION"] = (
        "2" if sdk_config.get("SECURE_BOOT_V2_ENABLED", False) else "1"
    )

    if sdk_config.get("SECURE_BOOT_BUILD_SIGNED_BINARIES"):
        env["PIO_ESP32_SECURE_BOOT_BUILD_SIGNED_BINARIES"] = True

    if "PIO_ESP32_SECURE_BOOT_SIGNING_KEY" not in env:
        env["PIO_ESP32_SECURE_BOOT_SIGNING_KEY"] = board.get(
            "build.secure_boot_signing_key",
            sdk_config.get("SECURE_BOOT_SIGNING_KEY", ""),
        )

    secure_boot_sanity_checks(sdk_config)

if env.get("PIO_ESP32_SIGNATURE_REQUIRED", False) or env.get(
    "PIO_ESP32_SECURE_BOOT_BUILD_SIGNED_BINARIES", False
):
    signing_key = env.get("PIO_ESP32_SECURE_BOOT_SIGNING_KEY", "")
    if not signing_key:
        print("\nWarning: The signing key is not set!\n")
    elif not os.path.isfile(signing_key):
        print("\nWarning: The signing key `%s` doesn't exist!\n" % signing_key)

if sdk_config.get("SECURE_FLASH_ENC_ENABLED", False):
    env["PIO_ESP32_SECURE_FLASH_ENCRYPTION_ENABLED"] = True

if env.get("PIO_ESP32_ENCRYPTION_REQUIRED", False) and not env.get(
    "PIO_ESP32_SECURE_FLASH_ENCRYPTION_ENABLED", False
):
    sys.stderr.write(
        "\nError: Flash Encryption is not enabled in project configuration!\n"
    )
    env.Exit(1)

encryption_key = board.get("build.encryption_key", "")
if env.get(
    "PIO_ESP32_SECURE_FLASH_ENCRYPTION_ENABLED", False
) and not os.path.isfile(encryption_key):
    if not encryption_key:
        print("\nWarning: The Flash Encryption key is not set!\n")
    elif not os.path.isfile(signing_key):
        print(
            "\nWarning: The Flash Encryption key `%s` doesn't exist!\n"
            % signing_key
        )

#
# Initial targets loading
#

target_configs = load_target_configurations(
    project_codemodel, os.path.join(BUILD_DIR, CMAKE_API_REPLY_PATH)
)

project_target_name = "__idf_%s" % os.path.basename(PROJECT_SRC_DIR)
if project_target_name not in target_configs:
    sys.stderr.write("Error: Couldn't find the main target of the project!\n")
    env.Exit(1)

if project_target_name != "__idf_main" and "__idf_main" in target_configs:
    sys.stderr.write(
        (
            "Warning! Detected two different targets with project sources. \n"
            "Please use either %s or specify 'main' folder in the 'src_dir' "
            "option in your platformio.ini' file.\n" % project_target_name
        )
    )
    env.Exit(1)

project_ld_scipt = generate_project_ld_script(
    sdk_config, [project_target_name, "__pio_env"]
)
env.Depends("$BUILD_DIR/$PROGNAME$PROGSUFFIX", project_ld_scipt)

elf_config = get_project_elf(target_configs)
default_config_name = find_default_component(target_configs)
framework_components_map = get_components_map(
    target_configs,
    ["STATIC_LIBRARY", "OBJECT_LIBRARY"],
    # The `tfpsacrypto` component is built later manually
    [project_target_name, "tfpsacrypto"],
)

build_components(env, framework_components_map, PROJECT_DIR)

# A special case for the `tfpsacrypto` lib that has implicit dependencies
# that merged at interim step

tfpsacrypto_config = target_configs.get("tfpsacrypto", {})
if tfpsacrypto_config:
    tfpsacrypto_lib = build_tfpsacrypto(
        env, framework_components_map, tfpsacrypto_config, PROJECT_SRC_DIR
    )
    env.Depends(project_ld_scipt, tfpsacrypto_lib)

if not elf_config:
    sys.stderr.write(
        "Error: Couldn't load the main firmware target of the project\n"
    )
    env.Exit(1)

for component_config in framework_components_map.values():
    env.Depends(project_ld_scipt, component_config["lib"])

project_config = target_configs.get(project_target_name, {})
default_config = target_configs.get(default_config_name, {})
project_defines = get_app_defines(project_config)
project_flags = get_app_flags(env, project_config, default_config)
link_args = extract_link_args(elf_config)
app_includes = get_app_includes(elf_config)

#
# Compile bootloader
#

bootloader_offset = board.get(
    "upload.bootloader_offset",
    sdk_config.get(
        "BOOTLOADER_OFFSET_IN_FLASH",
        BOOTLOADER_OFFSETS.get("mcu", "0x1000"),
    ),
)

bootloader = build_bootloader(sdk_config, bootloader_offset)
env.Depends("$BUILD_DIR/$PROGNAME$PROGSUFFIX", bootloader)

#
# Process embedded files from components
#

if not env.GetProjectOption(
    "board_build.embed_txtfiles", env.GetProjectOption("board_build.embed_files", "")
) or env.GetProjectOption("board_build.force_embedded_files", "no") == "yes":
    register_embedded_file_targets(
        framework_components_map, os.path.join(BUILD_DIR, "build.ninja")
    )


#
# Target: ESP-IDF specific targets
#

env.AddPlatformTarget(
    "menuconfig",
    None,
    [env.VerboseAction(RunMenuconfig, "Running menuconfig...")],
    "Run Menuconfig",
)

#
# Process main parts of the framework
#

libs = find_lib_deps(
    framework_components_map, elf_config, link_args, [project_target_name]
)

# Extra flags which need to be explicitly specified in LINKFLAGS section
# because SCons cannot merge them correctly
extra_flags = filter_args(
    link_args["LINKFLAGS"],
    [
        "-T",
        "-u",
        "-Wl,--start-group",
        "-Wl,--end-group",
        "-Wl,--whole-archive",
        "-Wl,--no-whole-archive",
    ],
)
link_args["LINKFLAGS"] = sorted(
    list(set(link_args["LINKFLAGS"]) - set(extra_flags))
)

# remove the main linker script flags '-T memory.ld'
try:
    ld_index = extra_flags.index("memory.ld")
    extra_flags.pop(ld_index)
    extra_flags.pop(ld_index - 1)
except:
    print(
        "Warning! Couldn't find the main linker script in the CMake code model."
    )

#
# Process project sources
#


# Remove project source files from following build stages as they're
# built as part of the framework
def _skip_prj_source_files(node):
    if node.srcnode().get_path().lower().startswith(PROJECT_SRC_DIR.lower()):
        return None
    return node


env.AddBuildMiddleware(_skip_prj_source_files)

#
# Generate partition table
#

partition_table_offset = sdk_config.get("PARTITION_TABLE_OFFSET", 0x8000)
partition_table = generate_partition_table(partition_table_offset)
env.Depends("$BUILD_DIR/$PROGNAME$PROGSUFFIX", partition_table)

#
# Main environment configuration
#

project_flags.update(link_args)
env.MergeFlags(project_flags)
env.Prepend(
    CPPPATH=app_includes["plain_includes"],
    CPPDEFINES=project_defines,
    LINKFLAGS=extra_flags,
    LIBS=libs + ([tfpsacrypto_lib] if tfpsacrypto_config else []),
)

# In Secure Boot the bootloader image is only uploaded if
# a corresponding option is enabled
if (
    not env.get("PIO_ESP32_SECURE_BOOT_ENABLED")
    or sdk_config.get("SECURE_BOOT_FLASH_BOOTLOADER_DEFAULT", False)
    or env.get("PIO_ESP32_SINGLE_APP_TARGET", False)
):
    env.Append(
        FLASH_EXTRA_IMAGES=[
            (
                bootloader_offset,
                bootloader.get_abspath(),
            ),
        ],
    )
elif (
    env.get("PIO_ESP32_SECURE_BOOT_ENABLED", False)
    and not sdk_config.get("SECURE_BOOT_FLASH_BOOTLOADER_DEFAULT", False)
    and not env.get("PIO_ESP32_SINGLE_BOOTLOADER_TARGET", False)
):
    print(
        "Warning! The bootloader image is not uploaded by default "
        "in Secure Boot mode"
    )

if env.get("PIO_ESP32_SINGLE_BOOTLOADER_TARGET", False) or env.get(
    "PIO_ESP32_SINGLE_APP_TARGET", False
):
    # Extra images are not added if a special target
    # (bootloader or app) is selected
    env.Replace(FLASH_EXTRA_IMAGES=[])
else:
    env.Append(
        FLASH_EXTRA_IMAGES=[
            (
                board.get(
                    "upload.partition_table_offset", hex(partition_table_offset)
                ),
                partition_table[0].get_abspath(),
            ),
        ],
    )

#
# Propagate Arduino defines to the main build environment
#

if "arduino" in env.subst("$PIOFRAMEWORK"):
    arduino_config_name = list(
        filter(
            lambda config_name: config_name.startswith(
                "__idf_framework-arduinoespressif32"
            ),
            target_configs,
        )
    )[0]
    env.AppendUnique(
        CPPDEFINES=extract_defines(
            target_configs.get(arduino_config_name, {}).get(
                "compileGroups", []
            )[0]
        )
    )

# A pre-script can register external sources with BuildSources before the
# project sources are compiled below.
has_external_sources = bool(env.get("PIOBUILDFILES"))
build_project_src = "__test" not in COMMAND_LINE_TARGETS or env.GetProjectOption(
    "test_build_project_src"
)
if build_project_src or has_external_sources:
    project_lib_includes = get_project_lib_includes(env)
    if has_external_sources:
        env["ESP32_EXTERNAL_SOURCE_LIB_INCLUDES"] = project_lib_includes

if build_project_src:
    project_env = env.Clone()
    if project_target_name != "__idf_main":
        # Manually add dependencies to CPPPATH since CMake doesn't generate
        # this info if the folder with sources is not named 'main'
        # https://docs.espressif.com/projects/esp-idf/en/latest/api-guides/build-system.html#rename-main
        project_env.AppendUnique(CPPPATH=app_includes["plain_includes"])

    # The CMake project does not know about PlatformIO's library dependencies.
    project_env.AppendUnique(
        CPPPATH=["$PROJECT_INCLUDE_DIR", "$PROJECT_SRC_DIR", "$PROJECT_DIR"]
        + project_lib_includes
    )

    project_env.ProcessFlags(env.get("SRC_BUILD_FLAGS"))
    env.Append(
        PIOBUILDFILES=compile_source_files(
            target_configs.get(project_target_name),
            project_env,
            project_env.subst("$PROJECT_DIR"),
        )
    )

#
# Generate mbedtls bundle
#

if sdk_config.get("MBEDTLS_CERTIFICATE_BUNDLE", False):
    generate_mbedtls_bundle(sdk_config)

#
# Check if flash size is set correctly in the IDF configuration file
#

board_flash_size = board.get("upload.flash_size", "4MB")
idf_flash_size = sdk_config.get("ESPTOOLPY_FLASHSIZE", "4MB")
if board_flash_size != idf_flash_size:
    print(
        "Warning! Flash memory size mismatch detected. Expected %s, found %s!"
        % (board_flash_size, idf_flash_size)
    )
    print(
        "Please select a proper value in your `sdkconfig.defaults` "
        "or via the `menuconfig` target!"
    )

#
# To embed firmware checksum a special argument for esptool.py is required
#

extra_elf2bin_flags = ["--elf-sha256-offset", "0xb0"]
# https://github.com/espressif/esp-idf/blob/master/components/esptool_py/project_include.cmake#L58
# For chips that support configurable MMU page size feature
# If page size is configured to values other than the default "64KB"
# in menuconfig
mmu_page_size = "64KB"
if sdk_config.get("SOC_MMU_PAGE_SIZE_CONFIGURABLE", False):
    if board_flash_size == "2MB":
        mmu_page_size = "32KB"
    elif board_flash_size == "1MB":
        mmu_page_size = "16KB"

if mmu_page_size != "64KB":
    extra_elf2bin_flags.extend([" --flash-mmu-page-size", mmu_page_size])

if env.get("PIO_ESP32_SECURE_BOOT_ENABLED", False) and sdk_config.get(
    "SECURE_SIGNED_APPS_RSA_SCHEME",
    sdk_config.get("SECURE_SIGNED_APPS_ECDSA_V2_SCHEME", False),
):
    extra_elf2bin_flags.append("--secure-pad-v2")

env.Append(ELF2BINFLAGS=extra_elf2bin_flags)

#
# Compile ULP sources in 'ulp' folder
#

ulp_dir = os.path.join(PROJECT_DIR, "ulp")
if os.path.isdir(ulp_dir) and os.listdir(ulp_dir) and mcu != "esp32c3":
    env.SConscript(
        "ulp.py", exports="env sdk_config project_config idf_variant"
    )

#
# Process OTA partition and image
#

ota_partition_params = get_partition_info(
    env.subst("$PARTITIONS_TABLE_CSV"),
    partition_table_offset,
    {"name": "ota", "type": "data", "subtype": "ota"},
)

if ota_partition_params["size"] and ota_partition_params["offset"]:
    # Generate an empty image if OTA is enabled in partition table
    ota_partition_image = os.path.join("$BUILD_DIR", "ota_data_initial.bin")
    generate_empty_partition_image(
        ota_partition_image, ota_partition_params["size"]
    )

    env.Append(
        FLASH_EXTRA_IMAGES=[
            (
                board.get(
                    "upload.ota_partition_offset",
                    ota_partition_params["offset"],
                ),
                ota_partition_image,
            )
        ]
    )

#
# Configure application partition offset
#

app_offset = get_app_partition_offset(
    env.subst("$PARTITIONS_TABLE_CSV"), partition_table_offset
)

# Use the bootloader offset if bootloader is the target
if env.get("PIO_ESP32_SINGLE_BOOTLOADER_TARGET", False):
    app_offset = bootloader_offset

env.Replace(ESP32_APP_OFFSET=app_offset)


# Propagate application offset to debug configurations
env["INTEGRATION_EXTRA_DATA"].update(
    {"application_offset": env.subst("$ESP32_APP_OFFSET")}
)

#
# Extra actions required for Secure Features
#

# The upload command is patched if Secure Boot or Flash Encryption are enabled
if env.get("PIO_ESP32_SECURE_BOOT_ENABLED", False) or env.get(
    "PIO_ESP32_SECURE_FLASH_ENCRYPTION_ENABLED", False
):
    env.AddPreAction("upload", disable_after_reset_hook)
    for target_name in ("app", "bootloader"):
        for action_name in ("", "-signed", "-encrypted", "-signed-encrypted"):
            env.AddPreAction(
                "upload%s-%s" % (action_name, target_name),
                disable_after_reset_hook,
            )
