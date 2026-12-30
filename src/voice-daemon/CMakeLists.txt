add_executable(doubao-voice-daemon
    evdev_monitor.cpp
    ipc_sender.cpp
    main.cpp
)
target_link_libraries(doubao-voice-daemon PRIVATE
    doubao_ipc
    PkgConfig::UDEV
)
install(TARGETS doubao-voice-daemon
    DESTINATION "${CMAKE_INSTALL_BINDIR}"
)
