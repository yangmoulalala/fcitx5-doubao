# Pure IPC protocol + Unix domain socket transport (reusable by addon, voice-daemon, and tests)
add_library(doubao_ipc STATIC
    ipc_protocol.cpp
    unix_socket_utils.cpp
)
target_include_directories(doubao_ipc PUBLIC
    "${CMAKE_CURRENT_SOURCE_DIR}"
)
target_link_libraries(doubao_ipc PUBLIC
    nlohmann_json::nlohmann_json
)
set_target_properties(doubao_ipc PROPERTIES
    POSITION_INDEPENDENT_CODE ON
    CXX_VISIBILITY_PRESET hidden
    VISIBILITY_INLINES_HIDDEN ON
)

# EventLoop-integrated IPC client & local voice server (uses Fcitx5::Utils)
add_library(doubao_fcitx_ipc STATIC
    ipc_client.cpp
    voice_server.cpp
)
target_include_directories(doubao_fcitx_ipc PUBLIC
    "${CMAKE_CURRENT_SOURCE_DIR}"
)
target_link_libraries(doubao_fcitx_ipc PUBLIC
    doubao_ipc
    Fcitx5::Utils
)
set_target_properties(doubao_fcitx_ipc PROPERTIES
    POSITION_INDEPENDENT_CODE ON
    CXX_VISIBILITY_PRESET hidden
    VISIBILITY_INLINES_HIDDEN ON
)

# Fcitx5 5.1.25 InputMethodEngineV2 shared library addon (libdoubao.so)
find_package(Fcitx5ModuleClipboard QUIET)
add_library(doubao MODULE
    doubao_engine.cpp
)
target_link_libraries(doubao PRIVATE
    doubao_fcitx_ipc
    Fcitx5::Core
)
if(TARGET Fcitx5::Module::Clipboard)
    target_link_libraries(doubao PRIVATE Fcitx5::Module::Clipboard)
elseif(EXISTS "/usr/include/Fcitx5/Module/fcitx-module/clipboard/clipboard_public.h")
    target_include_directories(doubao PRIVATE "/usr/include/Fcitx5/Module")
endif()
target_link_options(doubao PRIVATE
    -Wl,--no-undefined
    -Wl,--as-needed
)
set_target_properties(doubao PROPERTIES
    PREFIX "lib"
    CXX_VISIBILITY_PRESET hidden
    VISIBILITY_INLINES_HIDDEN ON
)

# Generate both system-install and rootless user-space addon .conf templates.
set(DOUBAO_ADDON_LIBRARY "libdoubao")
configure_file(
    "${CMAKE_CURRENT_SOURCE_DIR}/doubao.conf.in"
    "${CMAKE_CURRENT_BINARY_DIR}/doubao.conf"
    @ONLY
)

set(DOUBAO_ADDON_LIBRARY "$ENV{HOME}/.local/lib/fcitx5/libdoubao")
configure_file(
    "${CMAKE_CURRENT_SOURCE_DIR}/doubao.conf.in"
    "${CMAKE_CURRENT_BINARY_DIR}/doubao-userspace.conf"
    @ONLY
)

install(TARGETS doubao
    DESTINATION "${CMAKE_INSTALL_LIBDIR}/fcitx5"
)
install(FILES "${CMAKE_CURRENT_BINARY_DIR}/doubao.conf"
    DESTINATION "${CMAKE_INSTALL_DATADIR}/fcitx5/addon"
)
install(FILES "${CMAKE_CURRENT_SOURCE_DIR}/doubao-im.conf"
    DESTINATION "${CMAKE_INSTALL_DATADIR}/fcitx5/inputmethod"
    RENAME "doubao.conf"
)
