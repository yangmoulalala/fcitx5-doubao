cmake_minimum_required(VERSION 3.16)
file(READ "${CMAKE_CURRENT_SOURCE_DIR}/VERSION" DOUBAO_PROJECT_VERSION)
string(STRIP "${DOUBAO_PROJECT_VERSION}" DOUBAO_PROJECT_VERSION)
project(fcitx5-doubao VERSION "${DOUBAO_PROJECT_VERSION}" LANGUAGES C CXX)

include(GNUInstallDirs)

# Fcitx5 5.1.25 system headers require C++20 (<span>, <ranges>, <source_location>).
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

add_compile_options(-Wall -Wextra -Wpedantic)

find_package(Fcitx5Core 5.1 REQUIRED)
find_package(nlohmann_json REQUIRED)
find_package(PkgConfig REQUIRED)
pkg_check_modules(UDEV REQUIRED IMPORTED_TARGET libudev)

option(BUILD_TESTING "Build IPC test harness" ON)

add_subdirectory(src/fcitx5-addon)
add_subdirectory(src/voice-daemon)

# Inno Setup 6.7.0 x86 E8/E9 call filter shared library used by extract_doubao_installer.py
add_library(callfilter SHARED scripts/callfilter.c)
set_target_properties(callfilter PROPERTIES
    PREFIX ""
    OUTPUT_NAME "callfilter"
    LIBRARY_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}"
)

# Windows Wine bridge executable (compiled with MinGW-w64 x86_64 when available)
find_program(MINGW_GCC x86_64-w64-mingw32-gcc)
if(MINGW_GCC AND EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/src/wine-bridge/doubao_wine_bridge.c")
    set(WINE_BRIDGE_OUT "${CMAKE_BINARY_DIR}/doubao-wine-bridge.exe")
    add_custom_command(
        OUTPUT "${WINE_BRIDGE_OUT}"
        COMMAND "${MINGW_GCC}" -O2 -Wall -Wextra
                "${CMAKE_CURRENT_SOURCE_DIR}/src/wine-bridge/doubao_wine_bridge.c"
                -o "${WINE_BRIDGE_OUT}" -lole32 -luuid
        DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/src/wine-bridge/doubao_wine_bridge.c"
        COMMENT "Building doubao-wine-bridge.exe (MinGW-w64 x86_64)"
        VERBATIM
    )
    add_custom_target(doubao_wine_bridge ALL DEPENDS "${WINE_BRIDGE_OUT}")
endif()

if(BUILD_TESTING)
    enable_testing()
    find_package(Python3 COMPONENTS Interpreter REQUIRED)
    add_executable(doubao_ipc_harness
        tests/ipc_addon_harness.cpp
    )
    target_link_libraries(doubao_ipc_harness PRIVATE
        doubao_fcitx_ipc
    )
    add_test(
        NAME doubao_ipc_end_to_end
        COMMAND "${Python3_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/mock_backend.py"
                --harness "$<TARGET_FILE:doubao_ipc_harness>"
    )
endif()
